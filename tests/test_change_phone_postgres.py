import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from ipaddress import ip_address
import os
from threading import Barrier, Event
import time

import httpx
import pytest
from sqlalchemy import text

from tests import test_registration_roles_postgres as registration_tests
from tests.test_registration_roles_postgres import (
    LEGACY_PASSWORD, PASSWORD, _authorization, _execute_isolated_sql, _login, _send_registration_sms,
)
from tests.test_sms_verification_postgres import CODE


account_database = registration_tests.account_database
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL",
)


def test_change_phone_sends_only_to_the_new_number(account_database):
    client, _, _, _ = account_database
    old_phone, occupied, new_phone = "13900000071", "13900000072", "13900000081"
    original = _login(client, old_phone)
    assert original["userInfo"]["phone_verified"] is False
    path = "/api/users/changePhone/sms"
    denied = client.post(path, headers={"Authorization": "Bearer invalid"}, json={"telNum": new_phone})
    assert denied.status_code == 401

    headers = _authorization(original)
    for phone in (old_phone, occupied):
        denied = client.post(path, headers=headers, json={"telNum": phone})
        assert denied.status_code == 409
    assert not client.app.state.pnvs.calls

    sent = client.post(path, headers=headers, json={"telNum": new_phone})
    assert sent.status_code == 200, sent.text
    data = sent.json()["data"]
    assert data == {
        "request_id": data["request_id"], "masked_phone": "139****0081",
        "sign": "隔离签名", "retry_after": data["retry_after"],
    }
    assert 0 < data["retry_after"] <= 60
    (action, fields), = client.app.state.pnvs.calls
    assert action == "SendSmsVerifyCode"
    assert fields["PhoneNumber"] == [new_phone]
    assert fields["SchemeName"] == ["change_phone"]


@pytest.mark.parametrize("account_database", ["orm", "migration"], indirect=True)
@pytest.mark.parametrize("old_phone, password, is_admin", [
    ("13900000071", PASSWORD, False), ("13900000072", LEGACY_PASSWORD, True),
])
def test_change_phone_keeps_account_data_and_role(account_database, old_phone, password, is_admin):
    client, model_id, version_id, sessions = account_database
    if is_admin:
        _execute_isolated_sql(sessions, "UPDATE user_info SET phone_verified_at = now() WHERE phone = :phone",
                              phone=old_phone)
    original = _login(client, old_phone, password)
    headers = _authorization(original)
    assert original["userInfo"]["phone_verified"] is is_admin

    new_phone = "13900000081"
    payload = _change_phone_payload(client, headers, new_phone, password)
    path = "/api/users/changePhone"
    wrong_password = client.put(path, headers=headers, json={**payload, "oldPassword": "Incorrect123!"})
    assert wrong_password.status_code == 400
    if is_admin:
        malformed_password = client.put(path, headers=headers, json={**payload, "oldPassword": "Invalid\0password"})
        assert malformed_password.status_code == 400
    assert [action for action, _ in client.app.state.pnvs.calls] == ["SendSmsVerifyCode"]
    wrong_code = client.put(path, headers=headers, json={**payload, "code": "999999"})
    assert wrong_code.status_code == 400
    assert wrong_code.json()["data"] == {"error_code": "incorrect_code"}
    assert client.get("/api/users/info", headers=headers).json()["data"] == original["userInfo"]

    changed = client.put(path, headers=headers, json=payload)
    assert changed.status_code == 200, changed.text
    expected = {**original["userInfo"], "telNum": new_phone, "phone_verified": True}
    assert changed.json()["data"] == expected
    assert client.post("/api/users/login", json={"telNum": old_phone, "password": password}).status_code == 400
    relogin = _login(client, new_phone, password)
    assert relogin["userInfo"] == expected
    new_headers = _authorization(relogin)
    diagnostics = client.get(f"/api/models/{model_id}/versions/{version_id}/diagnostics", headers=new_headers)
    assert diagnostics.status_code == (200 if is_admin else 403)
    if not is_admin:
        images = client.get("/api/images", headers=new_headers)
        history = client.get("/api/identification-results/history", headers=new_headers)
        assert (images.status_code, history.status_code) == (200, 200)
        assert [image["image_name"] for image in images.json()["data"]["items"]] == ["升级前已有影像"]
        assert [item["result_id"] for item in history.json()["data"]["items"]] == ["7" * 32]


def _change_phone_payload(client, headers, phone, password=PASSWORD):
    sent = client.post("/api/users/changePhone/sms", headers=headers, json={"telNum": phone})
    assert sent.status_code == 200, sent.text
    return {"telNum": phone, "oldPassword": password, "request_id": sent.json()["data"]["request_id"], "code": CODE}


def _binding(sessions, user_id):
    async def read():
        async with sessions() as db:
            result = await db.execute(text("""
                SELECT phone, phone_binding_version, phone_verified_at FROM user_info WHERE id = :user_id
            """), {"user_id": user_id})
            return tuple(result.one())

    return asyncio.run(read())


def _allow_resend(sessions):
    _execute_isolated_sql(sessions, "UPDATE sms_send_cooldowns SET retry_at = clock_timestamp()")


async def _sms_status(sessions, request_id):
    async with sessions() as db:
        return await db.scalar(text("SELECT status FROM sms_verifications WHERE request_id = :request_id"),
                               {"request_id": request_id})


def test_change_phone_rejects_wrong_purpose_account_and_target_and_expired_code(account_database):
    client, _, _, sessions = account_database
    original = _login(client, "13900000071")
    headers = _authorization(original)
    other = _login(client, "13900000072", LEGACY_PASSWORD)
    new_phone = "13900000081"
    registration_request = _send_registration_sms(client, new_phone)
    _allow_resend(sessions)
    payload = _change_phone_payload(client, headers, new_phone)
    path = "/api/users/changePhone"

    for auth, candidate in (
        (headers, {**payload, "request_id": registration_request}),
        (headers, {**payload, "telNum": "13900000082"}),
        (_authorization(other), {**payload, "oldPassword": LEGACY_PASSWORD}),
    ):
        rejected = client.put(path, headers=auth, json=candidate)
        assert rejected.status_code == 400
        assert rejected.json()["data"] == {"error_code": "reapply"}

    _execute_isolated_sql(sessions, """
        UPDATE sms_verifications SET expires_at = clock_timestamp() - interval '1 second'
        WHERE request_id = :request_id
    """, request_id=payload["request_id"])
    expired = client.put(path, headers=headers, json=payload)
    assert expired.status_code == 400
    assert expired.json()["data"] == {"error_code": "reapply"}
    assert [action for action, _ in client.app.state.pnvs.calls] == ["SendSmsVerifyCode", "SendSmsVerifyCode"]
    assert client.get("/api/users/info", headers=headers).json()["data"] == original["userInfo"]


@pytest.mark.parametrize("stage", ["send", "verify"])
def test_change_phone_recovers_after_the_sms_provider_is_unavailable(account_database, stage):
    client, _, _, sessions = account_database
    headers = _authorization(_login(client, "13900000071"))
    target = "13900000081"
    pnvs = client.app.state.pnvs

    async def provider_unavailable(_request):
        return httpx.Response(503)

    if stage == "send":
        pnvs.send_replies.put_nowait(provider_unavailable)
        path = "/api/users/changePhone/sms"
        unavailable = client.post(path, headers=headers, json={"telNum": target})
        assert 0 < unavailable.json()["data"]["retry_after"] <= 60
        blocked = client.post(path, headers=headers, json={"telNum": target})
        assert blocked.status_code == 429
        assert blocked.json()["data"]["error_code"] == "wait"
        _allow_resend(sessions)
        payload = _change_phone_payload(client, headers, target)
    else:
        payload = _change_phone_payload(client, headers, target)
        pnvs.verify_replies.put_nowait(provider_unavailable)
        unavailable = client.put("/api/users/changePhone", headers=headers, json=payload)
        assert client.get("/api/users/info", headers=headers).json()["data"]["telNum"] == "13900000071"

    assert unavailable.status_code == 503
    assert unavailable.json()["data"]["error_code"] == "unavailable"
    assert client.put("/api/users/changePhone", headers=headers, json=payload).status_code == 200


def test_change_phone_write_failure_rolls_back_and_requires_a_new_code(account_database, caplog, capsys):
    client, _, _, sessions = account_database
    old_phone, new_phone = "13900000071", "13900000081"
    original = _login(client, old_phone)
    headers = _authorization(original)
    user_id = original["userInfo"]["id"]
    _execute_isolated_sql(sessions, "UPDATE user_info SET phone_verified_at = now() WHERE id = :id", id=user_id)
    before = _binding(sessions, user_id)
    payload = _change_phone_payload(client, headers, new_phone)
    _execute_isolated_sql(sessions, """
        CREATE FUNCTION reject_test_change_phone() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '模拟换号提交失败'; END;
        $$ LANGUAGE plpgsql
    """)
    _execute_isolated_sql(sessions, """
        CREATE CONSTRAINT TRIGGER reject_test_change_phone AFTER UPDATE ON user_info
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_test_change_phone()
    """)

    path = "/api/users/changePhone"
    failed = client.put(path, headers=headers, json=payload)
    assert failed.status_code == 500
    assert failed.json()["data"] == {"error_code": "reapply"}
    assert _binding(sessions, user_id) == before
    assert asyncio.run(_sms_status(sessions, payload["request_id"])) == "consumed"
    assert _login(client, old_phone)["userInfo"] == {**original["userInfo"], "phone_verified": True}
    observed = failed.text + caplog.text + capsys.readouterr().out
    for sensitive in (PASSWORD, CODE, payload["request_id"], new_phone):
        assert sensitive not in observed

    _execute_isolated_sql(sessions, "DROP TRIGGER reject_test_change_phone ON user_info")
    replay = client.put(path, headers=headers, json=payload)
    assert replay.status_code == 400
    assert replay.json()["data"] == {"error_code": "reapply"}
    _allow_resend(sessions)
    fresh = _change_phone_payload(client, headers, new_phone)
    assert fresh["request_id"] != payload["request_id"]
    assert client.put(path, headers=headers, json=fresh).status_code == 200


@pytest.mark.parametrize("change", ["password_and_session", "password_only", "binding_only"])
def test_change_phone_rechecks_account_after_starting_verification(account_database, change):
    from utils.security import get_password_hash

    client, _, _, sessions = account_database
    original = _login(client, "13900000071")
    headers = _authorization(original)
    user_id = original["userInfo"]["id"]
    before = _binding(sessions, user_id)
    target = "13900000081"
    payload = _change_phone_payload(client, headers, target)
    verification_started = Event()
    finish_verification = Event()

    async def delayed_verification(_request):
        verification_started.set()
        assert await asyncio.to_thread(finish_verification.wait, 10)
        return httpx.Response(200, json={"Success": True, "Code": "OK", "Model": {"VerifyResult": "PASS"}})

    client.app.state.pnvs.verify_replies.put_nowait(delayed_verification)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.put, "/api/users/changePhone", headers=headers, json=payload)
        try:
            assert verification_started.wait(10)
            if change == "binding_only":
                _execute_isolated_sql(sessions, "UPDATE user_info SET phone = '13900000083' WHERE id = :id", id=user_id)
                before = _binding(sessions, user_id)
            else:
                new_hash = get_password_hash("NewPassword123!")
                _execute_isolated_sql(sessions, """
                    UPDATE user_info SET password = :password, token_version = token_version + :increment WHERE id = :id
                """, id=user_id, password=new_hash, increment=int(change == "password_and_session"))
        finally:
            finish_verification.set()
        response = pending.result(timeout=10)

    if change == "password_and_session":
        assert response.status_code == 401
        assert client.get("/api/users/info", headers=headers).status_code == 401
        assert _login(client, "13900000071", "NewPassword123!")["userInfo"] == original["userInfo"]
    else:
        assert response.status_code == 400
        assert response.json()["data"] == {"error_code": "reapply"}
    assert _binding(sessions, user_id) == before

    if change == "binding_only":
        assert asyncio.run(_sms_status(sessions, payload["request_id"])) == "verified"


def test_change_phone_two_requests_cannot_consume_one_sms_twice(account_database):
    client, _, _, sessions = account_database
    original = _login(client, "13900000071")
    headers = _authorization(original)
    time.sleep(1)
    other_headers = _authorization(_login(client, "13900000071"))
    assert other_headers != headers
    new_phone = "13900000081"
    payload = _change_phone_payload(client, headers, new_phone)
    start = Barrier(2, timeout=10)

    def submit(session_headers):
        start.wait()
        return client.put("/api/users/changePhone", headers=session_headers, json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(submit, auth) for auth in (headers, other_headers)]
        accepted, rejected = sorted((result.result(timeout=10) for result in requests), key=lambda item: item.status_code)
    assert accepted.status_code == 200
    assert rejected.status_code in (400, 409)
    assert _binding(sessions, original["userInfo"]["id"])[:2] == (new_phone, 2)
    assert [action for action, _ in client.app.state.pnvs.calls] == ["SendSmsVerifyCode", "CheckSmsVerifyCode"]


def test_change_phone_proof_can_only_be_consumed_once_across_connections(account_database):
    from services.sms_verification import SmsContext, SmsFailure, SmsPurpose, SmsVerificationError

    client, _, _, sessions = account_database
    account = _login(client, "13900000071")
    target = "13900000081"
    request_id = _change_phone_payload(client, _authorization(account), target)["request_id"]
    context = SmsContext(SmsPurpose.CHANGE_PHONE, target, account["userInfo"]["id"], binding_version=1)
    sms = client.app.state.sms_verification

    async def compete_for_proof():
        proof = await sms.verify(context, request_id, CODE)
        consume = partial(sms.consume, context, request_id, proof)
        return await asyncio.gather(consume(), consume(), return_exceptions=True)

    outcomes = client.portal.call(compete_for_proof)
    assert outcomes.count(None) == 1
    [denied] = [outcome for outcome in outcomes if isinstance(outcome, SmsVerificationError)]
    assert denied.reason is SmsFailure.REAPPLY
    assert asyncio.run(_sms_status(sessions, request_id)) == "consumed"


def test_change_phone_two_accounts_compete_for_the_same_number(account_database):
    client, _, _, sessions = account_database
    first = _login(client, "13900000071")
    second = _login(client, "13900000072", LEGACY_PASSWORD)
    first_id = first["userInfo"]["id"]
    first_headers, second_headers = _authorization(first), _authorization(second)
    target = "13900000081"
    path = "/api/users/changePhone"
    first_payload = _change_phone_payload(client, first_headers, target)
    lock_held = Event()
    release = Event()

    async def hold_first_account_lock():
        async with sessions.begin() as db:
            await db.execute(text("SELECT id FROM user_info WHERE id = :id FOR UPDATE"), {"id": first_id})
            lock_held.set()
            assert await asyncio.to_thread(release.wait, 15)

    async def wait_for_first_code_consumption():
        async with sessions() as db:
            async with asyncio.timeout(10):
                while await db.scalar(text("SELECT status FROM sms_verifications WHERE request_id = :request_id"),
                                      {"request_id": first_payload["request_id"]}) != "consumed":
                    await asyncio.sleep(0.02)

    with ThreadPoolExecutor(max_workers=2) as pool:
        lock_holder = pool.submit(asyncio.run, hold_first_account_lock())
        try:
            assert lock_held.wait(10)
            pending = pool.submit(client.put, path, headers=first_headers, json=first_payload)
            asyncio.run(wait_for_first_code_consumption())
            _allow_resend(sessions)
            second_payload = _change_phone_payload(client, second_headers, target, LEGACY_PASSWORD)
            second_result = client.put(path, headers=second_headers, json=second_payload)
        finally:
            release.set()
        lock_holder.result(timeout=10)
        first_result = pending.result(timeout=10)

    assert second_result.status_code == 200, second_result.text
    assert first_result.status_code == 409, first_result.text
    assert first_result.json()["data"] == {"error_code": "reapply"}
    assert _binding(sessions, first_id) == ("13900000071", 1, None)
    assert _login(client, target, LEGACY_PASSWORD)["userInfo"] == second_result.json()["data"]


@pytest.mark.parametrize("old_reset_credential", ["code", "proof", "authorization"])
def test_change_phone_returning_to_the_old_number_invalidates_its_original_credentials(
    account_database, old_reset_credential,
):
    from services.sms_verification import SmsContext, SmsPurpose, SmsVerificationError
    from utils.security import get_password_hash

    client, _, _, sessions = account_database
    old_phone, interim_phone, unused_target = "13900000071", "13900000081", "13900000082"
    original = _login(client, old_phone)
    user_id = original["userInfo"]["id"]
    headers = _authorization(original)
    _execute_isolated_sql(sessions, "UPDATE user_info SET phone_verified_at = now() WHERE id = :id", id=user_id)

    service = client.app.state.sms_verification
    original_reset = SmsContext(SmsPurpose.PASSWORD_RESET, old_phone, user_id, binding_version=1)
    receipt = client.portal.call(partial(service.send, original_reset, source=ip_address("192.0.2.11")))
    if old_reset_credential != "code":
        proof = client.portal.call(service.verify, original_reset, receipt.request_id, CODE)
        if old_reset_credential == "authorization":
            client.portal.call(service.consume, original_reset, receipt.request_id, proof)
    stale_change = _change_phone_payload(client, headers, unused_target)
    path = "/api/users/changePhone"
    for phone in (interim_phone, old_phone):
        _allow_resend(sessions)
        changed = client.put(path, headers=headers, json=_change_phone_payload(client, headers, phone))
        assert changed.status_code == 200, changed.text

    current_phone, version, verified_at = _binding(sessions, user_id)
    assert (current_phone, version) == (old_phone, 3)
    assert verified_at is not None
    calls_before_replay = len(client.app.state.pnvs.calls)
    replay = client.put(path, headers=headers, json=stale_change)
    assert replay.status_code == 400
    assert replay.json()["data"] == {"error_code": "reapply"}

    if old_reset_credential == "authorization":
        # Exercise the binding constraint of an isolated authorization sample before the reset route exists.
        async def submit_reset():
            async with sessions.begin() as db:
                result = await db.execute(text("""
                    UPDATE user_info SET password = :password
                    WHERE id = :account_id AND phone_binding_version = :binding_version
                    RETURNING id
                """), {
                    "account_id": original_reset.account_id, "binding_version": original_reset.binding_version,
                    "password": get_password_hash("ResetPassword123!"),
                })
                return result.scalar_one_or_none()

        assert asyncio.run(submit_reset()) is None
        assert _login(client, old_phone)["userInfo"] == {**original["userInfo"], "phone_verified": True}
    else:
        current_reset = SmsContext(SmsPurpose.PASSWORD_RESET, current_phone, user_id, binding_version=version)
        with pytest.raises(SmsVerificationError, match="reapply"):
            if old_reset_credential == "code":
                client.portal.call(service.verify, current_reset, receipt.request_id, CODE)
            else:
                client.portal.call(service.consume, current_reset, receipt.request_id, proof)
    assert len(client.app.state.pnvs.calls) == calls_before_replay
