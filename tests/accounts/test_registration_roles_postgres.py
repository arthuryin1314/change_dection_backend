import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from ipaddress import ip_address
import time
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.support.accounts import (
    LEGACY_PASSWORD, PASSWORD, allow_resend, authorization, execute_isolated_sql, login, register,
    send_registration_sms,
)
from tests.support.sms import CODE
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


@pytest.fixture
def registration_env(account_database):
    client, model_id, version_id, _ = account_database
    return client, model_id, version_id


def test_legacy_registration_without_sms_cannot_create_an_account(registration_env):
    client, _, _ = registration_env
    phone = "13900000081"
    payload = {"name": "旧版注册", "telNum": phone, "password": PASSWORD}
    for fields in ({}, {"request_id": uuid4().hex}, {"code": CODE}):
        registration = client.post("/api/users/register", json={**payload, **fields})
        assert registration.status_code == 422
        assert registration.json()["data"]["field"] == ("code" if "request_id" in fields else "request_id")
    login = client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD})
    assert login.status_code == 400


def test_registration_sms_returns_only_public_details_and_honors_source_cooldown(registration_env):
    client, _, _ = registration_env
    phone = "13900000081"
    sent = client.post("/api/users/register/sms", json={"telNum": phone})
    assert sent.status_code == 200, sent.text
    details = sent.json()["data"]
    assert details == {
        "request_id": details["request_id"], "masked_phone": "139****0081",
        "sign": "隔离签名", "retry_after": details["retry_after"],
    }
    assert len(details["request_id"]) == 32
    assert 0 < details["retry_after"] <= 60
    assert phone not in sent.text

    blocked = client.post("/api/users/register/sms", json={"telNum": "13900000082"}, headers={
        "X-Forwarded-For": "203.0.113.1",
    })
    assert blocked.status_code == 429
    assert blocked.json()["data"]["error_code"] == "wait"
    assert 0 < blocked.json()["data"]["retry_after"] <= details["retry_after"]
    assert len(client.app.state.pnvs.calls) == 1


@pytest.mark.parametrize("account_database", ["orm", "migration"], indirect=True)
def test_registration_requires_the_correct_code_and_logs_in_with_a_verified_phone(registration_env):
    client, _, _ = registration_env
    phone = "13900000081"
    payload = {
        "name": "短信注册", "telNum": phone, "password": PASSWORD,
        "request_id": send_registration_sms(client, phone),
    }
    rejected = client.post("/api/users/register", json={**payload, "code": "999999"})
    assert rejected.status_code == 400
    assert rejected.json()["data"] == {"error_code": "incorrect_code"}
    login = client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD})
    assert login.status_code == 400

    registered = client.post("/api/users/register", json={**payload, "code": CODE})
    assert registered.status_code == 200, registered.text
    assert registered.json()["data"]["userInfo"]["phone_verified"] is True


def test_registration_validates_name_phone_and_role_before_using_the_code(registration_env):
    client, _, _ = registration_env
    phone = "13900000081"
    invalid_phone = client.post("/api/users/register/sms", json={"telNum": "1390000008１"})
    assert invalid_phone.status_code == 422
    payload = {
        "name": "合法注册", "telNum": phone, "password": PASSWORD, "code": CODE,
        "request_id": send_registration_sms(client, phone),
    }
    for invalid in ({"name": " "}, {"name": "字" * 51}, {"telNum": "1390000008１"}, {"is_admin": "true"}):
        denied = client.post("/api/users/register", json={**payload, **invalid})
        assert denied.status_code == 422
        assert denied.json()["data"]["field"] == next(iter(invalid))
    assert [action for action, _ in client.app.state.pnvs.calls] == ["SendSmsVerifyCode"]
    assert client.post("/api/users/register", json=payload).status_code == 200


def test_registration_rejects_cross_number_cross_purpose_and_expired_codes(account_database):
    from services.sms.verification import SmsContext, SmsPurpose

    client, _, _, sessions = account_database
    phone, other = "13900000081", "13900000082"
    request_id = send_registration_sms(client, phone)
    payload = {"name": "手机号核验", "password": PASSWORD, "code": CODE}

    original = login(client, "13900000071")
    binding = SmsContext(SmsPurpose.BIND_PHONE, other, account_id=original["userInfo"]["id"], binding_version=1)
    alternate = client.portal.call(partial(
        client.app.state.sms_verification.send, binding, source=ip_address("192.0.2.11"),
    ))
    for challenge in (alternate.request_id, request_id):
        rejected = client.post("/api/users/register", json={**payload, "telNum": other, "request_id": challenge})
        assert rejected.status_code == 400
        assert rejected.json()["data"] == {"error_code": "reapply"}
    execute_isolated_sql(sessions, """
        UPDATE sms_verifications SET expires_at = clock_timestamp() - interval '1 second'
        WHERE request_id = :request_id
    """, request_id=request_id)
    expired = client.post("/api/users/register", json={**payload, "telNum": phone, "request_id": request_id})
    assert expired.status_code == 400
    assert expired.json()["data"] == {"error_code": "reapply"}
    assert [action for action, _ in client.app.state.pnvs.calls] == ["SendSmsVerifyCode", "SendSmsVerifyCode"]
    for target in (phone, other):
        assert client.post("/api/users/login", json={"telNum": target, "password": PASSWORD}).status_code == 400


def test_same_number_concurrent_registration_and_replay_keep_the_original_role(registration_env):
    client, model_id, version_id = registration_env
    phone = "13900000081"
    payload = {
        "name": "并发注册", "telNum": phone, "password": PASSWORD, "code": CODE,
        "request_id": send_registration_sms(client, phone),
    }
    start = Barrier(2, timeout=10)

    def submit():
        start.wait()
        return client.post("/api/users/register", json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        completed = [pool.submit(submit), pool.submit(submit)]
        registered, rejected = sorted((task.result() for task in completed), key=lambda response: response.status_code)
    assert (registered.status_code, rejected.status_code) == (200, 400)
    assert rejected.json()["data"] == {"error_code": "reapply"}

    replay = client.post("/api/users/register", json={**payload, "name": "试图覆盖", "is_admin": True})
    assert replay.status_code == 400
    assert replay.json()["data"] == {"error_code": "reapply"}
    session = registered.json()["data"]
    assert session["userInfo"]["is_admin"] is False
    assert login(client, phone)["userInfo"] == session["userInfo"]
    diagnostics = f"/api/models/{model_id}/versions/{version_id}/diagnostics"
    assert client.get(diagnostics, headers=authorization(session)).status_code == 403


def test_registration_conflicts_preserve_existing_owners(registration_env):
    client, _, _ = registration_env
    occupied, new_phone = "13900000071", "13900000081"
    original = login(client, occupied)
    blocked = client.post("/api/users/register/sms", json={"telNum": occupied})
    assert blocked.status_code == 409
    assert blocked.json()["message"] == "该手机号已注册，请直接登录或换用其他手机号"
    assert not client.app.state.pnvs.calls

    payload = {
        "name": original["userInfo"]["username"], "telNum": new_phone, "password": PASSWORD,
        "is_admin": True, "request_id": send_registration_sms(client, new_phone), "code": CODE,
    }
    conflict = client.post("/api/users/register", json=payload)
    assert conflict.status_code == 409
    assert conflict.json()["data"] == {"error_code": "reapply"}
    assert client.post("/api/users/login", json={"telNum": new_phone, "password": PASSWORD}).status_code == 400
    assert client.get("/api/users/info", headers=authorization(original)).json()["data"] == original["userInfo"]
    replay = client.post("/api/users/register", json={**payload, "name": "改用新用户名"})
    assert replay.status_code == 400
    assert replay.json()["data"] == {"error_code": "reapply"}


def test_consumption_survives_a_deferred_registration_rollback(account_database, monkeypatch, capsys, caplog):
    monkeypatch.setenv("DEBUG", "true")
    client, _, _, sessions = account_database
    phone = "13900000081"
    original = login(client, "13900000071")
    payload = {
        "name": "注册回滚", "telNum": phone, "password": PASSWORD, "code": CODE,
        "request_id": send_registration_sms(client, phone),
    }
    execute_isolated_sql(sessions, """
        CREATE FUNCTION reject_test_registration() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '模拟注册提交失败'; END;
        $$ LANGUAGE plpgsql
    """)
    execute_isolated_sql(sessions, """
        CREATE CONSTRAINT TRIGGER reject_test_registration AFTER INSERT ON user_info
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_test_registration()
    """)

    rejected = client.post("/api/users/register", json=payload)
    assert rejected.status_code == 500
    assert rejected.json()["data"]["error_code"] == "reapply"
    assert rejected.json()["data"]["trace_id"]
    assert rejected.json()["data"]["reason_code"] == "REGISTER_INTERNAL_ERROR"
    assert rejected.json()["message"] == (
        "系统故障，暂时无法确认注册结果。请先用注册手机号和密码尝试登录，并联系开发人员核实"
    )
    assert client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD}).status_code == 400
    assert client.get("/api/users/info", headers=authorization(original)).json()["data"] == original["userInfo"]
    logs = capsys.readouterr().out + caplog.text
    assert PASSWORD not in logs + rejected.text
    assert CODE not in logs + rejected.text

    execute_isolated_sql(sessions, "DROP TRIGGER reject_test_registration ON user_info")
    replay = client.post("/api/users/register", json=payload)
    assert replay.status_code == 400
    assert replay.json()["data"] == {"error_code": "reapply"}
    allow_resend(sessions)
    new_request = send_registration_sms(client, phone)
    assert new_request != payload["request_id"]
    assert client.post("/api/users/register", json={**payload, "request_id": new_request}).status_code == 200


@pytest.mark.parametrize("account_database", ["sms_unconfigured"], indirect=True)
def test_missing_sms_configuration_keeps_password_login_available(registration_env):
    client, _, _ = registration_env
    existing = login(client, "13900000071")
    assert existing["userInfo"]["phone_verified"] is False
    phone = "13900000081"
    unavailable = client.post("/api/users/register/sms", json={"telNum": phone})
    assert unavailable.status_code == 503
    assert unavailable.json()["data"] == {"error_code": "unavailable"}
    denied = client.post("/api/users/register", json={
        "name": "无短信配置", "telNum": phone, "password": PASSWORD, "code": CODE, "request_id": uuid4().hex,
    })
    assert denied.status_code == 503
    assert denied.json()["data"] == {"error_code": "unavailable"}
    assert not client.app.state.pnvs.calls


@pytest.mark.parametrize("stage", ["send", "verify"])
def test_pnvs_failure_recovers_without_exposing_password_or_code(registration_env, stage, caplog):
    client, _, _ = registration_env
    phone = "13900000081"
    pnvs = client.app.state.pnvs

    async def provider_failure(_request):
        return httpx.Response(503, json={"detail": f"{PASSWORD} {CODE}"})

    if stage == "send":
        pnvs.send_replies.put_nowait(provider_failure)
        unavailable = client.post("/api/users/register/sms", json={"telNum": phone})
        assert 0 < unavailable.json()["data"]["retry_after"] <= 60
    else:
        request_id = send_registration_sms(client, phone)
        pnvs.verify_replies.put_nowait(provider_failure)
        payload = {
            "name": "短信异常恢复", "telNum": phone, "password": PASSWORD, "code": CODE, "request_id": request_id,
        }
        unavailable = client.post("/api/users/register", json=payload)
        assert client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD}).status_code == 400
        assert client.post("/api/users/register", json=payload).status_code == 200
    assert unavailable.status_code == 503
    assert unavailable.json()["data"]["error_code"] == "unavailable"
    assert PASSWORD not in unavailable.text + caplog.text
    assert CODE not in unavailable.text + caplog.text


@pytest.mark.parametrize("role,expected_status", [
    ({"is_admin": True}, 200), ({"is_admin": False}, 403), ({}, 403),
], ids=["admin", "user", "default"])
def test_original_registration_sessions_have_the_selected_permissions(registration_env, role, expected_status):
    client, model_id, version_id = registration_env
    diagnostics = f"/api/models/{model_id}/versions/{version_id}/diagnostics"
    session = register(client, "13900000081", **role)
    access = client.get(diagnostics, headers=authorization(session))
    assert access.status_code == expected_status, access.text
    if expected_status == 200:
        assert access.json()["data"]["version_id"] == version_id
    assert session["userInfo"]["is_admin"] is (expected_status == 200)
    assert session["userInfo"]["phone_verified"] is True


@pytest.mark.parametrize("candidate,expected", [
    ("abcd1", 422), ("a" * 20 + "1", 422), ("abcdef", 422), ("123456", 422), ("Abcde１", 422),
    ("abcde1", 200), ("A" * 19 + "1", 200), (" Ab1! ", 200),
], ids=["too-short", "too-long", "letters-only", "digits-only", "unicode-digit", "min", "max", "spaces"])
def test_registration_and_password_change_enforce_the_same_rules(registration_env, candidate, expected):
    client, _, _ = registration_env
    phone = "13900000071"
    headers = authorization(login(client, phone))
    new_phone = "13900000090"
    registered = client.post("/api/users/register", json={
        "name": "注册用户", "telNum": new_phone, "password": candidate,
        "request_id": send_registration_sms(client, new_phone), "code": CODE,
    })
    changed = client.put("/api/users/updatePassword", headers=headers, json={
        "oldPassword": PASSWORD, "password": candidate,
    })
    assert (registered.status_code, changed.status_code) == (expected, expected)
    if expected == 200:
        login(client, new_phone, candidate)
        login(client, phone, candidate)


def test_new_password_is_verified_past_bcrypt_byte_limit(registration_env):
    client, _, _ = registration_env
    phone = "13900000090"
    prefix = "A1" + "🔑" * 17
    password = prefix + "🔑"
    different_password = prefix + "🔒"
    register(client, phone, password=password)
    login(client, phone, password)
    incorrect = client.post("/api/users/login", json={"telNum": phone, "password": different_password})
    assert incorrect.status_code == 400


@pytest.mark.parametrize("password, expected", [
    ("abcde", 422), (" abc! ", 200), (" abcdefghijklmnopq! ", 200), ("abcdefghijklmnopqrstu", 422),
], ids=["too-short", "min", "max", "too-long"])
def test_existing_password_login_uses_the_new_length_range(account_database, password, expected):
    from utils.security.passwords import get_password_hash

    client, _, _, sessions = account_database
    phone = "13900000071"
    execute_isolated_sql(sessions, "UPDATE user_info SET password = :password WHERE phone = :phone",
                         password=get_password_hash(password), phone=phone)
    response = client.post("/api/users/login", json={"telNum": phone, "password": password})
    assert response.status_code == expected
    if expected == 422:
        assert response.json()["data"] == {"error_code": "INVALID_FIELD", "field": "password"}
        assert password not in response.text


def test_login_rejects_a_phone_number_with_non_ascii_digits(registration_env):
    client, _, _ = registration_env
    response = client.post("/api/users/login", json={"telNum": "1390000007１", "password": PASSWORD})
    assert response.status_code == 422
    assert response.json()["data"] == {"error_code": "INVALID_FIELD", "field": "telNum"}


def test_password_validation_does_not_log_submitted_values(registration_env, monkeypatch, capsys):
    monkeypatch.setenv("DEBUG", "true")
    client, _, _ = registration_env
    session = login(client, "13900000071")
    result = client.put("/api/users/updatePassword", headers=authorization(session), json={
        "oldPassword": PASSWORD, "password": PASSWORD,
    })
    assert result.status_code == 422
    password_was_logged = PASSWORD in capsys.readouterr().out
    assert not password_was_logged


@pytest.mark.parametrize("phone, original_password", [
    ("13900000071", PASSWORD),
    ("13900000072", LEGACY_PASSWORD),
], ids=["user", "legacy-admin"])
def test_password_change_preserves_failures_and_revokes_both_sessions(registration_env, phone, original_password):
    client, _, _ = registration_env
    first_session = login(client, phone, original_password)
    first_headers = authorization(first_session)
    # The JWT's time claims have whole-second precision.
    time.sleep(1)
    second_headers = authorization(login(client, phone, original_password))
    distinct_sessions = first_headers != second_headers
    assert distinct_sessions
    for headers in (first_headers, second_headers):
        profile = client.get("/api/users/info", headers=headers)
        assert profile.status_code == 200
        assert profile.json()["data"] == first_session["userInfo"]

    new_password = " Change1! "
    path = "/api/users/updatePassword"
    rejected = [
        ({"password": new_password}, 422),
        ({"oldPassword": "Wrong1!", "password": new_password}, 400),
        ({"oldPassword": original_password, "password": "abcd1"}, 422),
    ]
    if original_password == LEGACY_PASSWORD:
        trimmed = client.post("/api/users/login", json={"telNum": phone, "password": original_password.strip()})
        assert trimmed.status_code == 400
        rejected.append(({"oldPassword": original_password.strip(), "password": new_password}, 400))
    else:
        rejected.append(({"oldPassword": original_password, "password": original_password}, 422))

    for payload, expected in rejected:
        result = client.put(path, headers=first_headers, json=payload)
        assert result.status_code == expected
        for headers in (first_headers, second_headers):
            assert client.get("/api/users/info", headers=headers).status_code == 200
        login(client, phone, original_password)

    result = client.put(path, headers=first_headers, json={"oldPassword": original_password, "password": new_password})
    assert result.status_code == 200
    for headers in (first_headers, second_headers):
        assert client.get("/api/users/info", headers=headers).status_code == 401
    old_login = client.post("/api/users/login", json={"telNum": phone, "password": original_password})
    assert old_login.status_code == 400
    trimmed_login = client.post("/api/users/login", json={"telNum": phone, "password": new_password.strip()})
    assert trimmed_login.status_code == 400
    new_session = authorization(login(client, phone, new_password))
    assert client.get("/api/users/info", headers=new_session).status_code == 200


def test_user_management_lists_only_the_requested_roles_for_admins(registration_env):
    client, _, _ = registration_env
    user = login(client, "13900000071")
    admin = login(client, "13900000072", LEGACY_PASSWORD)
    user_row = {"id": user["userInfo"]["id"], "username": "既有普通用户", "is_admin": False}
    admin_row = {"id": admin["userInfo"]["id"], "username": "既有管理员", "is_admin": True}
    path = "/api/users/manage"

    for params, expected in (
        ({"role": "user"}, [user_row]),
        ({"role": "admin"}, [admin_row]),
        ({"role": "all"}, [user_row, admin_row]),
        ({}, [user_row, admin_row]),
    ):
        response = client.get(path, params=params, headers=authorization(admin))
        assert response.status_code == 200, response.text
        assert response.json()["data"] == expected

    denied = client.get(path, headers=authorization(user))
    assert denied.status_code == 403, denied.text
    invalid = client.get(path, params={"role": "other"}, headers=authorization(admin))
    assert invalid.status_code == 422, invalid.text


def test_promoting_an_existing_user_grants_admin_access_to_the_same_login_session(registration_env):
    client, model_id, version_id = registration_env
    user = login(client, "13900000071")
    admin = login(client, "13900000072", LEGACY_PASSWORD)
    user_headers = authorization(user)
    admin_headers = authorization(admin)
    original_profile = user["userInfo"]
    user_id = original_profile["id"]
    diagnostics = f"/api/models/{model_id}/versions/{version_id}/diagnostics"
    promote = f"/api/users/{user_id}/promote"
    owned_images = client.get("/api/images", headers=user_headers)
    owned_history = client.get("/api/identification-results/history", headers=user_headers)
    assert owned_images.status_code == 200, owned_images.text
    assert owned_history.status_code == 200, owned_history.text
    assert [item["image_name"] for item in owned_images.json()["data"]["items"]] == ["升级前已有影像"]
    assert [item["result_id"] for item in owned_history.json()["data"]["items"]] == ["7" * 32]

    before = client.get(diagnostics, headers=user_headers)
    assert before.status_code == 403, before.text
    forbidden = client.post(promote, headers=user_headers)
    assert forbidden.status_code == 403, forbidden.text
    unchanged = client.get("/api/users/info", headers=user_headers)
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["data"] == original_profile
    assert original_profile["is_admin"] is False

    promoted = client.post(promote, headers=admin_headers)
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["data"] is None
    after = client.get(diagnostics, headers=user_headers)
    assert after.status_code == 200, after.text
    assert after.json()["data"]["version_id"] == version_id
    refreshed = client.get("/api/users/info", headers=user_headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"] == {**original_profile, "is_admin": True}

    for path, original in (
        ("/api/images", owned_images),
        ("/api/identification-results/history", owned_history),
    ):
        response = client.get(path, headers=user_headers)
        assert response.status_code == 200, response.text
        assert response.json()["data"] == original.json()["data"]

    retried = client.post(promote, headers=admin_headers)
    assert retried.status_code == 200, retried.text
    for role, expected_ids in (
        ("user", []),
        ("admin", [user_id, admin["userInfo"]["id"]]),
        ("all", [user_id, admin["userInfo"]["id"]]),
    ):
        response = client.get("/api/users/manage", params={"role": role}, headers=admin_headers)
        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()["data"]] == expected_ids

    missing = client.post("/api/users/123456/promote", headers=admin_headers)
    assert missing.status_code == 404, missing.text


@pytest.mark.parametrize("is_admin, expected_status", [(False, 403), (True, 200)])
def test_registered_role_survives_profile_refresh_and_relogin(registration_env, is_admin, expected_status):
    client, model_id, version_id = registration_env
    phone = "13900000081"
    registered = register(client, phone, is_admin=is_admin)
    assert registered["userInfo"]["is_admin"] is is_admin
    assert registered["userInfo"]["phone_verified"] is True
    refreshed = client.get("/api/users/info", headers=authorization(registered))
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"] == registered["userInfo"]

    logged_out = client.post("/api/users/logout", headers=authorization(registered))
    assert logged_out.status_code == 200, logged_out.text
    login = client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD})
    assert login.status_code == 200, login.text
    session = login.json()["data"]
    assert session["userInfo"] == registered["userInfo"]
    headers = authorization(session)
    refreshed = client.get("/api/users/info", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"] == registered["userInfo"]
    access = client.get(f"/api/models/{model_id}/versions/{version_id}/diagnostics", headers=headers)
    assert access.status_code == expected_status, access.text


@pytest.mark.parametrize("is_admin, expected_status", [(False, 403), (True, 200)])
def test_profile_save_only_accepts_username_and_preserves_model_management_permissions(
    registration_env, is_admin, expected_status,
):
    client, model_id, _ = registration_env
    phone = "13900000081"
    session = register(client, phone, is_admin=is_admin)
    headers = authorization(session)
    model_path = f"/api/models/{model_id}"
    before = client.put(model_path, json={
        "model_name": "资料修改前", "description": None, "tags": [],
    }, headers=headers)
    assert before.status_code == expected_status, before.text

    path = "/api/users/updateInfo"
    for extra in (
        {"telNum": "13900000082"}, {"telNum": phone}, {"phone_verified": False}, {"is_admin": not is_admin},
    ):
        denied = client.put(path, json={"username": "越权提交的用户名", **extra}, headers=headers)
        assert denied.status_code == 422, denied.text
    conflict = client.put(path, json={"username": "既有普通用户"}, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["data"] == {"error_code": "DATA_CONFLICT", "field": "username"}
    unchanged = client.get("/api/users/info", headers=headers)
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["data"] == session["userInfo"]

    response = client.put(path, json={"username": "新用户名"}, headers=headers)
    assert response.status_code == 200, response.text
    expected_profile = {
        "id": session["userInfo"]["id"], "username": "新用户名", "telNum": phone,
        "phone_verified": True, "is_admin": is_admin,
    }
    assert response.json()["data"] == expected_profile
    refreshed = client.get("/api/users/info", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"] == expected_profile

    after = client.put(model_path, json={
        "model_name": "资料修改后", "description": None, "tags": [],
    }, headers=headers)
    assert after.status_code == expected_status, after.text


@pytest.mark.parametrize("account_database", ["orm", "migration"], indirect=True)
def test_phone_binding_distinguishes_returning_number_and_preserves_accounts(account_database):
    client, model_id, version_id, sessions = account_database
    phone_a, occupied, phone_b = "13900000071", "13900000072", "13900000073"
    ordinary = login(client, phone_a)
    admin = login(client, occupied, LEGACY_PASSWORD)
    user_id = ordinary["userInfo"]["id"]
    for session, is_admin, diagnostics_status in ((ordinary, False, 403), (admin, True, 200)):
        assert session["userInfo"]["is_admin"] is is_admin
        assert session["userInfo"]["phone_verified"] is False
        headers = authorization(session)
        profile = client.get("/api/users/info", headers=headers)
        assert profile.status_code == 200
        assert profile.json()["data"] == session["userInfo"]
        diagnostics = client.get(f"/api/models/{model_id}/versions/{version_id}/diagnostics", headers=headers)
        assert diagnostics.status_code == diagnostics_status

    first_headers = authorization(ordinary)
    images = client.get("/api/images", headers=first_headers)
    history = client.get("/api/identification-results/history", headers=first_headers)
    assert (images.status_code, history.status_code) == (200, 200)
    assert [item["image_name"] for item in images.json()["data"]["items"]] == ["升级前已有影像"]
    assert [item["result_id"] for item in history.json()["data"]["items"]] == ["7" * 32]

    verification_a = datetime(2026, 1, 1, tzinfo=timezone.utc)
    verification_b = datetime(2026, 2, 1, tzinfo=timezone.utc)

    async def edit_account(statement, **values):
        async with sessions.begin() as db:
            result = await db.execute(text(statement + " WHERE id = :user_id"), {"user_id": user_id, **values})
            if result.returns_rows:
                return tuple(result.one())

    binding_query = "SELECT phone, phone_binding_version, phone_verified_at FROM user_info"
    assert asyncio.run(edit_account(binding_query)) == (phone_a, 1, None)
    asyncio.run(edit_account("UPDATE user_info SET phone_verified_at = :verified", verified=verification_a))
    binding_a1 = asyncio.run(edit_account(binding_query))
    assert binding_a1 == (phone_a, 1, verification_a)

    # Only the test database provides binding transitions. The two session tokens are real and independent.
    time.sleep(1)
    verified = login(client, phone_a)
    second_headers = authorization(verified)
    independent_sessions = first_headers != second_headers
    assert independent_sessions
    assert verified["userInfo"]["phone_verified"] is True

    path = "/api/users/updateInfo"
    for extra in ({"telNum": phone_b}, {"phone_verified": False}, {"is_admin": True}):
        denied = client.put(path, headers=first_headers, json={"username": "越权修改", **extra})
        assert denied.status_code == 422
    saved = client.put(path, headers=first_headers, json={"username": "改名后的用户"})
    assert saved.status_code == 200
    expected = {**verified["userInfo"], "username": "改名后的用户"}
    assert saved.json()["data"] == expected
    assert client.get("/api/users/info", headers=second_headers).json()["data"] == expected
    assert login(client, phone_a)["userInfo"] == expected
    assert asyncio.run(edit_account(binding_query)) == binding_a1

    with pytest.raises(IntegrityError) as duplicate:
        asyncio.run(edit_account("UPDATE user_info SET phone = :phone", phone=occupied))
    assert duplicate.value.orig.sqlstate == "23505"
    assert asyncio.run(edit_account(binding_query)) == binding_a1

    asyncio.run(edit_account(
        "UPDATE user_info SET phone = :phone, phone_verified_at = :verified", phone=phone_b, verified=verification_b,
    ))
    binding_b2 = asyncio.run(edit_account(binding_query))
    assert binding_b2 == (phone_b, 2, verification_b)

    stale = client.put(path, headers=second_headers, json={"username": "旧表单", "telNum": phone_a})
    assert stale.status_code == 422
    expected = {**expected, "telNum": phone_b}
    assert client.get("/api/users/info", headers=second_headers).json()["data"] == expected
    assert login(client, phone_b)["userInfo"] == expected
    assert asyncio.run(edit_account(binding_query)) == binding_b2

    asyncio.run(edit_account("UPDATE user_info SET phone = :phone", phone=phone_a))
    binding_a3 = asyncio.run(edit_account(binding_query))
    assert binding_a3 == (phone_a, 3, None)
    expected = {**expected, "telNum": phone_a, "phone_verified": False}
    assert login(client, phone_a)["userInfo"] == expected
    assert client.get("/api/users/info", headers=second_headers).json()["data"] == expected
