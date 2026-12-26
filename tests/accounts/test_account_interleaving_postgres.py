import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from threading import Event

import httpx
import pytest
from sqlalchemy import text

from services.accounts import credentials
from tests.support.accounts import (
    NEW_PASSWORD, PASSWORD, RESET, UNREGISTERED_PHONE, VERIFIED_PHONE, allow_resend, assert_reset_reapply,
    authorization, binding, change_phone_payload, execute_isolated_sql, login, mark_verified, request_reset_code,
    send_registration_sms, verify_reset_code,
)
from tests.support.postgres import POSTGRES_MARKS
from tests.support.sms import CODE


pytestmark = POSTGRES_MARKS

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


@contextmanager
def _pause_next_login_password(monkeypatch):
    verified, finish = Event(), Event()
    verify_password = credentials.verify_password

    def pause_after_verification(plain_password, password_hash):
        matches = verify_password(plain_password, password_hash)
        if not verified.is_set():
            verified.set()
            assert finish.wait(15), "Timed out waiting to finish the paused login"
        return matches

    monkeypatch.setattr(credentials, "verify_password", pause_after_verification)
    try:
        yield verified
    finally:
        finish.set()


def test_login_releases_database_connection_for_password_verification(account_database, monkeypatch):
    client, _, _, sessions = account_database

    async def idle_transactions():
        async with sessions() as db:
            return await db.scalar(text("""
                SELECT count(*) FROM pg_stat_activity
                WHERE datname = current_database() AND state = 'idle in transaction'
            """))

    payload = {"telNum": VERIFIED_PHONE, "password": PASSWORD}
    with ThreadPoolExecutor(max_workers=1) as pool, _pause_next_login_password(monkeypatch) as verified:
        pending = pool.submit(client.post, LOGIN, json=payload)
        assert verified.wait(10)
        assert asyncio.run(idle_transactions()) == 0

    assert pending.result().status_code == 200


def test_login_rejects_password_changed_during_verification(account_database, monkeypatch):
    client, _, _, _ = account_database
    original = login(client, VERIFIED_PHONE)
    headers = authorization(original)
    payload = {"telNum": VERIFIED_PHONE, "password": PASSWORD}
    with ThreadPoolExecutor(max_workers=1) as pool, _pause_next_login_password(monkeypatch) as verified:
        pending = pool.submit(client.post, LOGIN, json=payload)
        assert verified.wait(10)
        changed = client.put("/api/users/updatePassword", headers=headers, json={
            "oldPassword": PASSWORD,
            "password": NEW_PASSWORD,
        })
        assert changed.status_code == 200

    rejected = pending.result()
    assert rejected.status_code == 400
    assert rejected.json()["data"] == {"error_code": "INVALID_REQUEST", "field": "password"}
    assert client.get(PROFILE, headers=headers).status_code == 401
    assert login(client, VERIFIED_PHONE, NEW_PASSWORD)["userInfo"] == original["userInfo"]


def test_logout_revokes_a_login_already_verifying_the_password(account_database, monkeypatch):
    client, _, _, _ = account_database
    original = login(client, VERIFIED_PHONE)
    headers = authorization(original)
    payload = {"telNum": VERIFIED_PHONE, "password": PASSWORD}
    with ThreadPoolExecutor(max_workers=1) as pool, _pause_next_login_password(monkeypatch) as verified:
        pending = pool.submit(client.post, LOGIN, json=payload)
        assert verified.wait(10)
        assert client.post("/api/users/logout", headers=headers).status_code == 200

    rejected = pending.result()
    assert rejected.status_code == 401
    assert rejected.json()["data"] == {"error_code": "AUTH_REQUIRED"}
    assert client.get(PROFILE, headers=headers).status_code == 401
    assert login(client, VERIFIED_PHONE)["userInfo"] == original["userInfo"]


def test_login_rejects_account_removed_during_password_verification(account_database, monkeypatch):
    client, _, _, sessions = account_database
    payload = {"telNum": VERIFIED_PHONE, "password": PASSWORD}
    with ThreadPoolExecutor(max_workers=1) as pool, _pause_next_login_password(monkeypatch) as verified:
        pending = pool.submit(client.post, LOGIN, json=payload)
        assert verified.wait(10)
        execute_isolated_sql(sessions, "DELETE FROM user_info WHERE phone = :phone", phone=VERIFIED_PHONE)

    rejected = pending.result()
    assert rejected.status_code == 400
    assert rejected.json()["data"] == {"error_code": "INVALID_REQUEST", "field": "telNum"}


def test_password_reset_commits_before_an_authenticated_phone_change(account_database):
    client, _, _, sessions = account_database
    mark_verified(sessions, VERIFIED_PHONE)
    original = login(client, VERIFIED_PHONE)
    headers = authorization(original)
    user_id = original["userInfo"]["id"]

    async def read_account():
        async with sessions() as db:
            result = await db.execute(text("""
                SELECT phone, phone_binding_version, phone_verified_at, token_version FROM user_info WHERE id = :id
            """), {"id": user_id})
            return tuple(result.one())

    before = asyncio.run(read_account())
    after_reset = (*before[:3], before[3] + 1)
    reset_token = verify_reset_code(client, request_reset_code(client, VERIFIED_PHONE))
    allow_resend(sessions)
    change_payload = change_phone_payload(client, headers, UNREGISTERED_PHONE)

    with ThreadPoolExecutor(max_workers=1) as pool, _pause_next_verification(client) as verification_started:
        changing = pool.submit(client.put, CHANGE_PHONE, headers=headers, json=change_payload)
        assert verification_started.wait(10)
        resetting = client.put(RESET, json={
            "telNum": VERIFIED_PHONE, "reset_token": reset_token, "password": NEW_PASSWORD,
        })
        assert resetting.status_code == 200
        assert asyncio.run(read_account()) == after_reset

    rejected = changing.result()
    assert rejected.status_code == 401
    assert rejected.json()["data"] == {"error_code": "AUTH_REQUIRED"}
    assert asyncio.run(read_account()) == after_reset
    assert client.get(PROFILE, headers=headers).status_code == 401
    assert client.post(LOGIN, json={"telNum": VERIFIED_PHONE, "password": PASSWORD}).status_code == 400
    renewed = login(client, VERIFIED_PHONE, NEW_PASSWORD)
    assert renewed["userInfo"] == original["userInfo"]

    allow_resend(sessions)
    current_headers = authorization(renewed)
    fresh = change_phone_payload(client, current_headers, UNREGISTERED_PHONE, NEW_PASSWORD)
    assert client.put(CHANGE_PHONE, headers=current_headers, json=fresh).status_code == 200
    assert login(client, UNREGISTERED_PHONE, NEW_PASSWORD)["userInfo"]["id"] == user_id


@pytest.mark.parametrize("old_credential", ["code", "grant"])
def test_phone_change_commits_before_old_reset_credentials_can_be_used(account_database, old_credential):
    client, _, _, sessions = account_database
    mark_verified(sessions, VERIFIED_PHONE)
    original = login(client, VERIFIED_PHONE)
    headers = authorization(original)
    code = request_reset_code(client, VERIFIED_PHONE)
    reset_token = verify_reset_code(client, code) if old_credential == "grant" else None
    allow_resend(sessions)
    change_payload = change_phone_payload(client, headers, UNREGISTERED_PHONE)
    assert client.put(CHANGE_PHONE, headers=headers, json=change_payload).status_code == 200

    if reset_token is None:
        assert_reset_reapply(client.post(f"{RESET}/verify", json=code))
    else:
        assert_reset_reapply(client.put(RESET, json={
            "telNum": VERIFIED_PHONE, "reset_token": reset_token, "password": NEW_PASSWORD,
        }))
    assert client.post(LOGIN, json={"telNum": VERIFIED_PHONE, "password": PASSWORD}).status_code == 400
    assert login(client, UNREGISTERED_PHONE)["userInfo"]["id"] == original["userInfo"]["id"]

    allow_resend(sessions)
    current_token = verify_reset_code(client, request_reset_code(client, UNREGISTERED_PHONE))
    assert client.put(RESET, json={
        "telNum": UNREGISTERED_PHONE, "reset_token": current_token, "password": NEW_PASSWORD,
    }).status_code == 200
    assert login(client, UNREGISTERED_PHONE, NEW_PASSWORD)["userInfo"]["id"] == original["userInfo"]["id"]


def _registration_payload(client, name):
    return {
        "name": name, "telNum": UNREGISTERED_PHONE, "password": PASSWORD,
        "request_id": send_registration_sms(client, UNREGISTERED_PHONE), "code": CODE,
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
    original = login(client, VERIFIED_PHONE)
    headers = authorization(original)
    original_id = original["userInfo"]["id"]
    before = binding(sessions, original_id)
    registration = _registration_payload(client, "跨入口注册候选")
    allow_resend(sessions)
    change = change_phone_payload(client, headers, UNREGISTERED_PHONE)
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

    rejected = pending.result()
    assert rejected.status_code == 409
    assert rejected.json()["data"] == {"error_code": "reapply"}
    target_owner = login(client, UNREGISTERED_PHONE)["userInfo"]
    if winner == "register":
        assert target_owner == accepted.json()["data"]["userInfo"]
        assert binding(sessions, original_id) == before
    else:
        assert target_owner == accepted.json()["data"]
        assert target_owner["id"] == original_id
    _assert_phone_owner(sessions, target_owner, registration["name"])


def test_registrations_with_distinct_sms_requests_cannot_both_claim_the_same_number(account_database):
    client, _, _, sessions = account_database
    first = _registration_payload(client, "先核验的注册候选")
    # Let both requests consume distinct SMS results before racing the unique constraint.
    with ThreadPoolExecutor(max_workers=2) as pool, client.portal.wrap_async_context_manager(
        _hold_registration_writes(sessions),
    ) as holder_pid:
        first_write = pool.submit(client.post, REGISTER, json=first)
        asyncio.run(_wait_for_registration_writes(sessions, holder_pid, 1))
        allow_resend(sessions)
        second = _registration_payload(client, "后核验的注册候选")
        assert second["request_id"] != first["request_id"]
        second_write = pool.submit(client.post, REGISTER, json=second)
        asyncio.run(_wait_for_registration_writes(sessions, holder_pid, 2))

    accepted, rejected = sorted((first_write.result(), second_write.result()), key=lambda reply: reply.status_code)
    assert (accepted.status_code, rejected.status_code) == (200, 409)
    assert rejected.json()["data"] == {"error_code": "reapply"}
    owner = login(client, UNREGISTERED_PHONE)["userInfo"]
    assert owner == accepted.json()["data"]["userInfo"]
    [loser] = {first["name"], second["name"]} - {owner["username"]}
    _assert_phone_owner(sessions, owner, loser)
