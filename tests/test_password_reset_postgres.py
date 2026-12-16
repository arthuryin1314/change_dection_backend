import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha256
import os
from secrets import token_urlsafe
from threading import Barrier, Event
import time

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from tests import test_registration_roles_postgres as registration_tests
from tests.test_registration_roles_postgres import (
    LEGACY_PASSWORD, PASSWORD, _authorization, _execute_isolated_sql, _login, _send_registration_sms,
)
from tests.test_sms_verification_postgres import CODE


account_database = registration_tests.account_database
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL",
)

RESET = "/api/users/resetPassword"
VERIFIED_PHONE = "13900000071"
ADMIN_PHONE = "13900000072"
UNREGISTERED_PHONE = "13900000081"
NEW_PASSWORD = "NewPassword123!"


def _mark_verified(sessions, phone):
    _execute_isolated_sql(sessions, "UPDATE user_info SET phone_verified_at = now() WHERE phone = :phone",
                          phone=phone)


def _allow_resend(sessions):
    _execute_isolated_sql(sessions, "UPDATE sms_send_cooldowns SET retry_at = clock_timestamp()")


def _request_code(client, phone):
    sent = client.post(f"{RESET}/sms", json={"telNum": phone})
    assert sent.status_code == 200, sent.text
    return {"telNum": phone, "request_id": sent.json()["data"]["request_id"], "code": CODE}


def _verify_code(client, code_input):
    verified = client.post(f"{RESET}/verify", json=code_input)
    assert verified.status_code == 200
    grant = verified.json()["data"]
    assert set(grant) == {"reset_token", "expires_in"}
    assert grant["expires_in"] == 300
    return grant["reset_token"]


def _assert_reapply(response):
    assert response.status_code == 400, response.text
    assert response.json()["data"] == {"error_code": "reapply"}


def _compete(request, payloads):
    ready = Barrier(2, timeout=10)

    def submit(payload):
        ready.wait()
        return request(json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit, payload) for payload in payloads]
        return [future.result(timeout=15) for future in futures]


def test_reset_sms_hides_account_status_and_only_sends_to_verified_current_numbers(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    pnvs = client.app.state.pnvs
    public_messages = set()

    for phone in (VERIFIED_PHONE, ADMIN_PHONE, UNREGISTERED_PHONE):
        _allow_resend(sessions)
        sent = client.post(f"{RESET}/sms", json={"telNum": phone})
        assert sent.status_code == 200, sent.text
        receipt = sent.json()["data"]
        public_messages.add(sent.json()["message"])
        assert receipt == {
            "request_id": receipt["request_id"], "masked_phone": f"139****{phone[-4:]}",
            "sign": "隔离签名", "retry_after": receipt["retry_after"],
        }
        assert len(receipt["request_id"]) == 32
        assert 0 < receipt["retry_after"] <= 60

        blocked = client.post(f"{RESET}/sms", json={"telNum": phone})
        assert blocked.status_code == 429
        assert blocked.json()["data"]["error_code"] == "wait"
        assert 0 < blocked.json()["data"]["retry_after"] <= 60

    assert len(public_messages) == 1
    (action, fields), = pnvs.calls
    assert action == "SendSmsVerifyCode"
    assert fields["PhoneNumber"] == [VERIFIED_PHONE]
    assert fields["SchemeName"] == ["password_reset"]


def test_wrong_reset_codes_have_the_same_attempt_limit_for_all_account_states(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    observed = {}

    for phone in (VERIFIED_PHONE, ADMIN_PHONE, UNREGISTERED_PHONE):
        _allow_resend(sessions)
        sent = client.post(f"{RESET}/sms", json={"telNum": phone})
        assert sent.status_code == 200
        code_input = {"telNum": phone, "request_id": sent.json()["data"]["request_id"], "code": "999999"}
        errors = []
        for _ in range(6):
            result = client.post(f"{RESET}/verify", json=code_input)
            assert result.status_code == 400, result.text
            errors.append(result.json())
        observed[phone] = errors

    assert observed[VERIFIED_PHONE] == observed[ADMIN_PHONE] == observed[UNREGISTERED_PHONE]
    assert [error["data"]["error_code"] for error in observed[VERIFIED_PHONE]] == [
        *(["incorrect_code"] * 4), "reapply", "reapply",
    ]
    actions = [action for action, _ in client.app.state.pnvs.calls]
    assert actions == ["SendSmsVerifyCode", *(["CheckSmsVerifyCode"] * 5)]


@pytest.mark.parametrize("account_database", ["orm", "migration"], indirect=True)
def test_verified_code_grants_only_one_short_lived_reset_authorization(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    code_input = _request_code(client, VERIFIED_PHONE)
    _execute_isolated_sql(sessions, """
        UPDATE sms_verifications SET expires_at = clock_timestamp() + interval '10 seconds'
        WHERE request_id = :request_id
    """, request_id=code_input["request_id"])
    token = _verify_code(client, code_input)
    issued_distinct_token = bool(token) and token != code_input["request_id"]
    assert issued_distinct_token
    assert client.get("/api/users/info", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    duplicate = client.post(f"{RESET}/verify", json=code_input)
    assert duplicate.status_code == 400
    assert duplicate.json()["data"] == {"error_code": "reapply"}


@pytest.mark.parametrize("account_database", ["orm", "migration"], indirect=True)
@pytest.mark.parametrize("phone, current_password, is_admin", [
    (VERIFIED_PHONE, PASSWORD, False), (ADMIN_PHONE, LEGACY_PASSWORD, True),
], ids=["ordinary", "admin"])
def test_reset_uses_a_new_expiry_and_revokes_two_sessions_but_keeps_account_data(
    account_database, phone, current_password, is_admin,
):
    client, model_id, version_id, sessions = account_database
    _mark_verified(sessions, phone)
    first = _login(client, phone, current_password)
    time.sleep(1)
    second = _login(client, phone, current_password)
    headers = [_authorization(first), _authorization(second)]
    have_distinct_sessions = headers[0] != headers[1]
    assert have_distinct_sessions
    for auth in headers:
        assert client.get("/api/users/info", headers=auth).status_code == 200

    code_input = _request_code(client, phone)
    _execute_isolated_sql(sessions, """
        UPDATE sms_verifications SET expires_at = clock_timestamp() + interval '10 seconds'
        WHERE request_id = :request_id
    """, request_id=code_input["request_id"])
    token = _verify_code(client, code_input)
    _execute_isolated_sql(sessions, """
        UPDATE sms_verifications SET expires_at = clock_timestamp() - interval '1 second'
        WHERE request_id = :request_id
    """, request_id=code_input["request_id"])
    new_password = " changed123! "
    payload = {"telNum": phone, "reset_token": token, "password": new_password}
    changed = client.put(RESET, json=payload)
    assert changed.status_code == 200, changed.text
    assert changed.json()["data"] is None

    for auth in headers:
        assert client.get("/api/users/info", headers=auth).status_code == 401
    assert client.post("/api/users/login", json={"telNum": phone, "password": current_password}).status_code == 400
    assert client.post("/api/users/login", json={"telNum": phone, "password": new_password.strip()}).status_code == 400
    original_profile = first["userInfo"]
    new_session = _login(client, phone, new_password)
    assert new_session["userInfo"] == original_profile
    new_headers = _authorization(new_session)
    diagnostics = client.get(f"/api/models/{model_id}/versions/{version_id}/diagnostics", headers=new_headers)
    assert diagnostics.status_code == (200 if is_admin else 403)
    if not is_admin:
        images = client.get("/api/images", headers=new_headers)
        history = client.get("/api/identification-results/history", headers=new_headers)
        assert (images.status_code, history.status_code) == (200, 200)
        assert [image["image_name"] for image in images.json()["data"]["items"]] == ["升级前已有影像"]
        assert [item["result_id"] for item in history.json()["data"]["items"]] == ["7" * 32]

    replay = client.put(RESET, json={**payload, "password": "Another123!"})
    _assert_reapply(replay)


def test_reset_requires_a_current_grant_for_the_same_number_and_enforces_new_password_rules(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    _mark_verified(sessions, ADMIN_PHONE)
    token = _verify_code(client, _request_code(client, VERIFIED_PHONE))
    payload = {"telNum": VERIFIED_PHONE, "reset_token": token, "password": NEW_PASSWORD}
    for rejected in (
        {"telNum": VERIFIED_PHONE, "password": NEW_PASSWORD},
        {**payload, "reset_token": token_urlsafe(32)},
        {**payload, "telNum": ADMIN_PHONE},
    ):
        _assert_reapply(client.put(RESET, json=rejected))

    same = client.put(RESET, json={**payload, "password": PASSWORD})
    assert same.status_code == 400
    assert same.json()["data"] is None
    for invalid in ("Ab123", "ab" + "1" * 19, "NoNumbers", "12345678"):
        failed = client.put(RESET, json={**payload, "password": invalid})
        assert failed.status_code == 422
        assert failed.json()["data"] is None
    assert client.put(RESET, json={**payload, "password": "ABC12!"}).status_code == 200


def test_reset_rejects_expired_authorization_even_if_code_is_still_current(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    token = _verify_code(client, _request_code(client, VERIFIED_PHONE))
    _execute_isolated_sql(sessions, """
        UPDATE password_reset_authorizations SET expires_at = clock_timestamp() - interval '1 second'
    """)
    _assert_reapply(client.put(RESET, json={"telNum": VERIFIED_PHONE, "reset_token": token, "password": NEW_PASSWORD}))
    _login(client, VERIFIED_PHONE)


def test_reset_code_rejects_another_purpose_another_number_and_expiry(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    _mark_verified(sessions, ADMIN_PHONE)
    registration_id = _send_registration_sms(client, UNREGISTERED_PHONE)
    _allow_resend(sessions)
    code_input = _request_code(client, VERIFIED_PHONE)
    _assert_reapply(client.post(f"{RESET}/verify", json={**code_input, "request_id": registration_id}))
    _assert_reapply(client.post(f"{RESET}/verify", json={**code_input, "telNum": ADMIN_PHONE}))
    _execute_isolated_sql(sessions, """
        UPDATE sms_verifications SET expires_at = clock_timestamp() - interval '1 second'
        WHERE request_id = :request_id
    """, request_id=code_input["request_id"])
    _assert_reapply(client.post(f"{RESET}/verify", json=code_input))
    assert [action for action, _ in client.app.state.pnvs.calls] == ["SendSmsVerifyCode"] * 2


@pytest.mark.parametrize("old_credential", ["code", "grant"])
def test_reset_rejects_the_previous_sms_generation_after_resend(account_database, old_credential):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    old_code = _request_code(client, VERIFIED_PHONE)
    old_token = _verify_code(client, old_code) if old_credential == "grant" else None
    _allow_resend(sessions)
    client.app.state.pnvs.code = "709685"
    fresh = _request_code(client, VERIFIED_PHONE)
    assert fresh["request_id"] != old_code["request_id"]
    if old_token:
        _assert_reapply(client.put(RESET, json={
            "telNum": VERIFIED_PHONE, "reset_token": old_token, "password": NEW_PASSWORD,
        }))
    else:
        _assert_reapply(client.post(f"{RESET}/verify", json=old_code))
    assert _verify_code(client, {**fresh, "code": "709685"})


@pytest.mark.parametrize("old_credential", ["code", "grant"])
def test_reset_rejects_a_credential_after_rebinding_to_the_original_phone(account_database, old_credential):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    original_session = _login(client, VERIFIED_PHONE)
    headers = _authorization(original_session)
    original_code = _request_code(client, VERIFIED_PHONE)
    original_token = _verify_code(client, original_code) if old_credential == "grant" else None
    for phone in (UNREGISTERED_PHONE, VERIFIED_PHONE):
        _allow_resend(sessions)
        offer = client.post("/api/users/changePhone/sms", headers=headers, json={"telNum": phone})
        assert offer.status_code == 200, offer.text
        changed = client.put("/api/users/changePhone", headers=headers, json={
            "telNum": phone, "oldPassword": PASSWORD, "request_id": offer.json()["data"]["request_id"], "code": CODE,
        })
        assert changed.status_code == 200, changed.text

    async def read_original_generation():
        async with sessions() as db:
            result = await db.execute(text("""
                SELECT s.status, s.binding_version, s.expires_at > clock_timestamp(),
                       a.binding_version, a.expires_at > clock_timestamp(), u.phone_binding_version
                FROM sms_verifications s
                JOIN user_info u ON u.id = s.account_id
                LEFT JOIN password_reset_authorizations a ON a.request_id = s.request_id
                WHERE s.request_id = :request_id
            """), {"request_id": original_code["request_id"]})
            return tuple(result.one())

    generation = asyncio.run(read_original_generation())
    if original_token:
        assert generation == ("consumed", 1, True, 1, True, 3)
    else:
        assert generation == ("pending", 1, True, None, None, 3)

    pnvs_calls_before_replay = len(client.app.state.pnvs.calls)
    if original_token:
        _assert_reapply(client.put(RESET, json={
            "telNum": VERIFIED_PHONE, "reset_token": original_token, "password": NEW_PASSWORD,
        }))
    else:
        _assert_reapply(client.post(f"{RESET}/verify", json=original_code))
    assert len(client.app.state.pnvs.calls) == pnvs_calls_before_replay
    assert _login(client, VERIFIED_PHONE)["userInfo"] == original_session["userInfo"]


def test_one_sms_result_can_issue_only_one_grant_under_concurrent_requests(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    code_input = _request_code(client, VERIFIED_PHONE)
    winner, loser = sorted(_compete(lambda **kw: client.post(f"{RESET}/verify", **kw), [code_input, code_input]),
                           key=lambda reply: reply.status_code)
    assert winner.status_code == 200
    _assert_reapply(loser)
    assert [action for action, _ in client.app.state.pnvs.calls] == ["SendSmsVerifyCode", "CheckSmsVerifyCode"]


@pytest.mark.parametrize("fail_commit", [False, True], ids=["success", "rollback"])
def test_independent_connections_cannot_issue_two_grants_with_the_same_consumable_proof(account_database, fail_commit):
    from services.password_reset import issue_password_reset_authorization
    from services.sms_verification import SmsContext, SmsFailure, SmsPurpose, SmsVerificationError

    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    account_id = _login(client, VERIFIED_PHONE)["userInfo"]["id"]
    code_input = _request_code(client, VERIFIED_PHONE)
    request_id = code_input["request_id"]
    context = SmsContext(SmsPurpose.PASSWORD_RESET, VERIFIED_PHONE, account_id, 1)
    sms = client.app.state.sms_verification
    if fail_commit:
        _reject_commit(sessions, "password_reset_authorizations", "INSERT")

    async def compete_for_proof():
        proof = await sms.verify(context, request_id, CODE)

        async def issue():
            async with sessions() as db:
                return await issue_password_reset_authorization(db, sms, context, request_id, proof)

        results = await asyncio.gather(issue(), issue(), return_exceptions=True)
        if fail_commit:
            with pytest.raises(SmsVerificationError, match="reapply"):
                await issue()
        return results

    results = client.portal.call(compete_for_proof)
    [rejected] = [result for result in results if isinstance(result, SmsVerificationError)]
    assert rejected.reason == SmsFailure.REAPPLY
    if fail_commit:
        assert sum(isinstance(result, SQLAlchemyError) for result in results) == 1
    else:
        [token] = [result for result in results if isinstance(result, str)]
        saved = client.put(RESET, json={"telNum": VERIFIED_PHONE, "reset_token": token, "password": NEW_PASSWORD})
        assert saved.status_code == 200


@pytest.mark.parametrize("distinct_grants", [False, True])
def test_only_one_password_update_wins_under_concurrent_requests(account_database, distinct_grants):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    first = _verify_code(client, _request_code(client, VERIFIED_PHONE))
    second = first
    if distinct_grants:
        second = token_urlsafe(32)
        # Seed the two-grant state to verify account-wide revocation independently of resend supersession.
        _execute_isolated_sql(sessions, """
            INSERT INTO password_reset_authorizations (token_digest, account_id, binding_version, request_id, expires_at)
            SELECT :digest, account_id, binding_version, request_id, expires_at FROM password_reset_authorizations
        """, digest=sha256(second.encode()).hexdigest())
    passwords = (NEW_PASSWORD, "Another123!")
    results = _compete(lambda **kw: client.put(RESET, **kw), [
        {"telNum": VERIFIED_PHONE, "reset_token": token, "password": password}
        for token, password in zip((first, second), passwords, strict=True)
    ])
    assert sorted(reply.status_code for reply in results) == [200, 400]
    for reply, password in zip(results, passwords, strict=True):
        login = client.post("/api/users/login", json={"telNum": VERIFIED_PHONE, "password": password})
        assert login.status_code == reply.status_code
        if reply.status_code == 400:
            _assert_reapply(reply)


def test_in_flight_personal_password_change_cannot_overwrite_a_committed_reset(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    old = _login(client, VERIFIED_PHONE)
    headers = _authorization(old)
    account_id = old["userInfo"]["id"]
    token = _verify_code(client, _request_code(client, VERIFIED_PHONE))
    lock_owner_pid: Future[int] = Future()
    release_lock = Event()

    async def hold_account_lock():
        async with sessions.begin() as db:
            await db.execute(text("SELECT id FROM user_info WHERE id = :id FOR UPDATE"), {"id": account_id})
            lock_owner_pid.set_result((await db.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            assert await asyncio.to_thread(release_lock.wait, 20)

    async def wait_for_blocked_request(blocking_pid):
        async with sessions() as db, asyncio.timeout(10):
            while True:
                waiting_pid = await db.scalar(text("""
                    SELECT pid FROM pg_stat_activity
                    WHERE datname = current_database() AND :blocker = ANY(pg_blocking_pids(pid))
                """), {"blocker": blocking_pid})
                if waiting_pid is not None:
                    return waiting_pid
                await db.rollback()
                await asyncio.sleep(0.02)

    with ThreadPoolExecutor(max_workers=3) as pool:
        holding = pool.submit(asyncio.run, hold_account_lock())
        try:
            holder_pid = lock_owner_pid.result(timeout=10)
            resetting = pool.submit(client.put, RESET, json={
                "telNum": VERIFIED_PHONE, "reset_token": token, "password": NEW_PASSWORD,
            })
            reset_pid = asyncio.run(wait_for_blocked_request(holder_pid))
            changing = pool.submit(client.put, "/api/users/updatePassword", headers=headers, json={
                "oldPassword": PASSWORD, "password": "Personal123!",
            })
            asyncio.run(wait_for_blocked_request(reset_pid))
        finally:
            release_lock.set()
        holding.result(timeout=10)
        assert resetting.result(timeout=10).status_code == 200
        assert changing.result(timeout=10).status_code == 401

    _login(client, VERIFIED_PHONE, NEW_PASSWORD)
    failed = client.post("/api/users/login", json={"telNum": VERIFIED_PHONE, "password": "Personal123!"})
    assert failed.status_code == 400


def test_verification_rechecks_binding_before_consuming_the_sms_result(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    code_input = _request_code(client, VERIFIED_PHONE)
    verification_started, release_verification = Event(), Event()

    async def delayed_check(_request):
        verification_started.set()
        assert await asyncio.to_thread(release_verification.wait, 10)
        return httpx.Response(200, json={"Success": True, "Code": "OK", "Model": {"VerifyResult": "PASS"}})

    client.app.state.pnvs.verify_replies.put_nowait(delayed_check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, f"{RESET}/verify", json=code_input)
        try:
            assert verification_started.wait(10)
            _execute_isolated_sql(sessions, """
                UPDATE user_info SET phone = :new_phone, phone_verified_at = clock_timestamp() WHERE phone = :old_phone
            """, old_phone=VERIFIED_PHONE, new_phone=UNREGISTERED_PHONE)
        finally:
            release_verification.set()
        _assert_reapply(pending.result(timeout=10))

    async def sms_status():
        async with sessions() as db:
            return await db.scalar(text("SELECT status FROM sms_verifications WHERE request_id = :request_id"),
                                   {"request_id": code_input["request_id"]})

    assert asyncio.run(sms_status()) == "verified"
    _login(client, UNREGISTERED_PHONE)


def _reject_commit(sessions, table, event):
    _execute_isolated_sql(sessions, """
        CREATE FUNCTION reject_test_password_reset() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '模拟密码找回提交失败'; END;
        $$ LANGUAGE plpgsql
    """)
    _execute_isolated_sql(sessions, f"""
        CREATE CONSTRAINT TRIGGER reject_test_password_reset AFTER {event} ON {table}
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_test_password_reset()
    """)


def test_failed_grant_issuance_leaves_no_authorization_and_cannot_reuse_consumed_sms(
    account_database, caplog, capsys,
):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    old = _login(client, VERIFIED_PHONE)
    code_input = _request_code(client, VERIFIED_PHONE)
    _reject_commit(sessions, "password_reset_authorizations", "INSERT")

    failed = client.post(f"{RESET}/verify", json=code_input)
    assert failed.status_code == 500
    assert failed.json()["data"] == {"error_code": "reapply"}
    observed = failed.text + caplog.text + capsys.readouterr().out
    for secret in (PASSWORD, CODE, code_input["request_id"]):
        assert secret not in observed
    assert client.get("/api/users/info", headers=_authorization(old)).status_code == 200
    assert _login(client, VERIFIED_PHONE)["userInfo"] == old["userInfo"]

    async def grant_count():
        async with sessions() as db:
            return await db.scalar(text("SELECT count(*) FROM password_reset_authorizations"))

    assert asyncio.run(grant_count()) == 0
    _execute_isolated_sql(sessions, "DROP TRIGGER reject_test_password_reset ON password_reset_authorizations")
    _assert_reapply(client.post(f"{RESET}/verify", json=code_input))
    _allow_resend(sessions)
    assert _verify_code(client, _request_code(client, VERIFIED_PHONE))


def test_failed_password_save_leaves_old_session_and_grant_valid(account_database, caplog, capsys):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    old = _login(client, VERIFIED_PHONE)
    code_input = _request_code(client, VERIFIED_PHONE)
    token = _verify_code(client, code_input)
    payload = {"telNum": VERIFIED_PHONE, "reset_token": token, "password": NEW_PASSWORD}
    _reject_commit(sessions, "user_info", "UPDATE")

    failed = client.put(RESET, json=payload)
    assert failed.status_code == 500
    assert failed.json()["data"] is None
    assert client.get("/api/users/info", headers=_authorization(old)).status_code == 200
    assert _login(client, VERIFIED_PHONE)["userInfo"] == old["userInfo"]
    assert client.post("/api/users/login", json={"telNum": VERIFIED_PHONE, "password": NEW_PASSWORD}).status_code == 400
    observed = failed.text + caplog.text + capsys.readouterr().out
    for secret in (PASSWORD, NEW_PASSWORD, CODE, token):
        assert secret not in observed
    _assert_reapply(client.post(f"{RESET}/verify", json=code_input))

    _execute_isolated_sql(sessions, "DROP TRIGGER reject_test_password_reset ON user_info")
    assert client.put(RESET, json=payload).status_code == 200
    assert client.get("/api/users/info", headers=_authorization(old)).status_code == 401


@pytest.mark.parametrize("action", ["send", "verify"])
def test_reset_recovers_when_the_sms_provider_times_out(account_database, action):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    pnvs = client.app.state.pnvs

    async def timed_out(request):
        raise httpx.ReadTimeout("隔离测试超时", request=request)

    if action == "send":
        pnvs.send_replies.put_nowait(timed_out)
        unavailable = client.post(f"{RESET}/sms", json={"telNum": VERIFIED_PHONE})
        assert 0 < unavailable.json()["data"]["retry_after"] <= 60
        assert client.post(f"{RESET}/sms", json={"telNum": VERIFIED_PHONE}).status_code == 429
        _allow_resend(sessions)
        code_input = _request_code(client, VERIFIED_PHONE)
    else:
        code_input = _request_code(client, VERIFIED_PHONE)
        pnvs.verify_replies.put_nowait(timed_out)
        unavailable = client.post(f"{RESET}/verify", json=code_input)
    assert unavailable.status_code == 503
    assert unavailable.json()["data"]["error_code"] == "unavailable"
    _login(client, VERIFIED_PHONE)
    assert _verify_code(client, code_input)


@pytest.mark.parametrize("account_database", ["sms_unconfigured"], indirect=True)
def test_reset_without_sms_configuration_keeps_password_login_available(account_database):
    client, _, _, sessions = account_database
    _mark_verified(sessions, VERIFIED_PHONE)
    for phone in (VERIFIED_PHONE, ADMIN_PHONE, UNREGISTERED_PHONE):
        unavailable = client.post(f"{RESET}/sms", json={"telNum": phone})
        assert unavailable.status_code == 503
        assert unavailable.json()["data"] == {"error_code": "unavailable"}
    assert not client.app.state.pnvs.calls
    _login(client, VERIFIED_PHONE)
