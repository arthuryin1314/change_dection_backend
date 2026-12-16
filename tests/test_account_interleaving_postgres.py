import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from threading import Event

import httpx
import pytest
from sqlalchemy import text

from tests import test_registration_roles_postgres as registration_tests
from tests.test_change_phone_postgres import _allow_resend, _binding, _change_phone_payload
from tests.test_password_reset_postgres import (
    NEW_PASSWORD, RESET, UNREGISTERED_PHONE, VERIFIED_PHONE, _assert_reapply, _mark_verified, _request_code,
    _verify_code,
)
from tests.test_registration_roles_postgres import (
    PASSWORD, _authorization, _login, _send_registration_sms,
)
from tests.test_sms_verification_postgres import CODE


account_database = registration_tests.account_database
pytestmark = registration_tests.pytestmark

CHANGE_PHONE = "/api/users/changePhone"
LOGIN = "/api/users/login"
PROFILE = "/api/users/info"
REGISTER = "/api/users/register"


@asynccontextmanager
async def _hold_registration_writes(sessions):
    async with sessions.begin() as db:
        await db.execute(text("LOCK TABLE user_info IN SHARE MODE"))
        yield await db.scalar(text("SELECT pg_backend_pid()"))


async def _wait_for_registration_writes(sessions, blocker_pid, count):
    async with sessions() as db, asyncio.timeout(10):
        while True:
            waiting = await db.scalar(text("""
                SELECT count(*) FROM pg_stat_activity
                WHERE datname = current_database() AND :blocker = ANY(pg_blocking_pids(pid))
            """), {"blocker": blocker_pid})
            if waiting == count:
                return
            await db.rollback()
            await asyncio.sleep(0.02)


@contextmanager
def _pause_next_verification(client):
    started, finish = Event(), Event()

    async def wait_at_pnvs(_request):
        started.set()
        assert await asyncio.to_thread(finish.wait, 15)
        return httpx.Response(200, json={"Success": True, "Code": "OK", "Model": {"VerifyResult": "PASS"}})

    client.app.state.pnvs.verify_replies.put_nowait(wait_at_pnvs)
    try:
        yield started
    finally:
        finish.set()


def test_password_reset_commits_before_an_authenticated_phone_change(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    original = _login(client, VERIFIED_PHONE)
    headers = _authorization(original)
    user_id = original["userInfo"]["id"]

    async def read_account():
        async with sessions() as db:
            result = await db.execute(text("""
                SELECT phone, phone_binding_version, phone_verified_at, token_version FROM user_info WHERE id = :id
            """), {"id": user_id})
            return tuple(result.one())

    before = asyncio.run(read_account())
    after_reset = (*before[:3], before[3] + 1)
    reset_token = _verify_code(client, _request_code(client, VERIFIED_PHONE))
    _allow_resend(sessions)
    change_payload = _change_phone_payload(client, headers, UNREGISTERED_PHONE)

    with ThreadPoolExecutor(max_workers=1) as pool, _pause_next_verification(client) as verification_started:
        changing = pool.submit(client.put, CHANGE_PHONE, headers=headers, json=change_payload)
        assert verification_started.wait(10)
        resetting = client.put(RESET, json={
            "telNum": VERIFIED_PHONE, "reset_token": reset_token, "password": NEW_PASSWORD,
        })
        assert resetting.status_code == 200
        assert asyncio.run(read_account()) == after_reset

    rejected = changing.result(timeout=10)
    assert rejected.status_code == 401
    assert rejected.json()["message"] == "token过期或无效"
    assert asyncio.run(read_account()) == after_reset
    assert client.get(PROFILE, headers=headers).status_code == 401
    assert client.post(LOGIN, json={"telNum": VERIFIED_PHONE, "password": PASSWORD}).status_code == 400
    renewed = _login(client, VERIFIED_PHONE, NEW_PASSWORD)
    assert renewed["userInfo"] == original["userInfo"]

    _allow_resend(sessions)
    current_headers = _authorization(renewed)
    fresh = _change_phone_payload(client, current_headers, UNREGISTERED_PHONE, NEW_PASSWORD)
    assert client.put(CHANGE_PHONE, headers=current_headers, json=fresh).status_code == 200
    assert _login(client, UNREGISTERED_PHONE, NEW_PASSWORD)["userInfo"]["id"] == user_id


@pytest.mark.parametrize("old_credential", ["code", "grant"])
def test_phone_change_commits_before_old_reset_credentials_can_be_used(account_database, old_credential):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    original = _login(client, VERIFIED_PHONE)
    headers = _authorization(original)
    code = _request_code(client, VERIFIED_PHONE)
    reset_token = _verify_code(client, code) if old_credential == "grant" else None
    _allow_resend(sessions)
    change_payload = _change_phone_payload(client, headers, UNREGISTERED_PHONE)
    assert client.put(CHANGE_PHONE, headers=headers, json=change_payload).status_code == 200

    if reset_token is None:
        _assert_reapply(client.post(f"{RESET}/verify", json=code))
    else:
        _assert_reapply(client.put(RESET, json={
            "telNum": VERIFIED_PHONE, "reset_token": reset_token, "password": NEW_PASSWORD,
        }))
    assert client.post(LOGIN, json={"telNum": VERIFIED_PHONE, "password": PASSWORD}).status_code == 400
    assert _login(client, UNREGISTERED_PHONE)["userInfo"]["id"] == original["userInfo"]["id"]

    _allow_resend(sessions)
    current_token = _verify_code(client, _request_code(client, UNREGISTERED_PHONE))
    assert client.put(RESET, json={
        "telNum": UNREGISTERED_PHONE, "reset_token": current_token, "password": NEW_PASSWORD,
    }).status_code == 200
    assert _login(client, UNREGISTERED_PHONE, NEW_PASSWORD)["userInfo"]["id"] == original["userInfo"]["id"]


def _registration_payload(client, name):
    return {
        "name": name, "telNum": UNREGISTERED_PHONE, "password": PASSWORD,
        "request_id": _send_registration_sms(client, UNREGISTERED_PHONE), "code": CODE,
    }


def _assert_phone_owner(sessions, profile, candidate_name):
    async def read_owners():
        async with sessions() as db:
            result = await db.execute(text("""
                SELECT id FROM user_info WHERE phone = :phone OR username = :candidate_name
            """), {"phone": UNREGISTERED_PHONE, "candidate_name": candidate_name})
            return result.scalars().all()

    assert asyncio.run(read_owners()) == [profile["id"]]


@pytest.mark.parametrize("winner", ["register", "change"])
def test_registration_and_phone_change_cannot_both_claim_the_same_number(account_database, winner):
    client, _, _, sessions = account_database
    original = _login(client, VERIFIED_PHONE)
    headers = _authorization(original)
    original_id = original["userInfo"]["id"]
    before = _binding(sessions, original_id)
    registration = _registration_payload(client, "跨入口注册候选")
    _allow_resend(sessions)
    change = _change_phone_payload(client, headers, UNREGISTERED_PHONE)
    submit_register = partial(client.post, REGISTER, json=registration)
    submit_change = partial(client.put, CHANGE_PHONE, headers=headers, json=change)
    submit_winner, submit_loser = (submit_register, submit_change) if winner == "register" else (
        submit_change, submit_register,
    )

    with ThreadPoolExecutor(max_workers=1) as pool, _pause_next_verification(client) as verification_started:
        pending = pool.submit(submit_loser)
        assert verification_started.wait(10)
        accepted = submit_winner()
        assert accepted.status_code == 200

    rejected = pending.result(timeout=10)
    assert rejected.status_code == 409
    assert rejected.json()["data"] == {"error_code": "reapply"}
    target_owner = _login(client, UNREGISTERED_PHONE)["userInfo"]
    if winner == "register":
        assert target_owner == accepted.json()["data"]["userInfo"]
        assert _binding(sessions, original_id) == before
    else:
        assert target_owner == accepted.json()["data"]
        assert target_owner["id"] == original_id
    _assert_phone_owner(sessions, target_owner, registration["name"])


def test_registrations_with_distinct_codes_cannot_both_claim_the_same_number(account_database):
    client, _, _, sessions = account_database
    first = _registration_payload(client, "先核验的注册候选")
    # Let both requests consume distinct SMS results before racing the unique constraint.
    with ThreadPoolExecutor(max_workers=2) as pool, client.portal.wrap_async_context_manager(
        _hold_registration_writes(sessions),
    ) as holder_pid:
        first_write = pool.submit(client.post, REGISTER, json=first)
        asyncio.run(_wait_for_registration_writes(sessions, holder_pid, 1))
        _allow_resend(sessions)
        second = _registration_payload(client, "后核验的注册候选")
        assert second["request_id"] != first["request_id"]
        second_write = pool.submit(client.post, REGISTER, json=second)
        asyncio.run(_wait_for_registration_writes(sessions, holder_pid, 2))

    accepted, rejected = sorted((first_write.result(), second_write.result()), key=lambda reply: reply.status_code)
    assert (accepted.status_code, rejected.status_code) == (200, 409)
    assert rejected.json()["data"] == {"error_code": "reapply"}
    owner = _login(client, UNREGISTERED_PHONE)["userInfo"]
    assert owner == accepted.json()["data"]["userInfo"]
    [loser] = {first["name"], second["name"]} - {owner["username"]}
    _assert_phone_owner(sessions, owner, loser)
