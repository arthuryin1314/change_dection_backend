from datetime import timedelta
from functools import partial

from fastapi.testclient import TestClient
import httpx
import pytest

from tests.support.accounts import (
    LEGACY_PASSWORD, NEW_PASSWORD, PASSWORD, RESET, allow_resend, assert_reset_reapply, authorization,
    change_phone_payload, login, register, request_reset_code, send_registration_sms, verify_reset_code,
)
from tests.support.postgres import POSTGRES_MARKS
from tests.support.sms import CODE
from utils.security import jwt_utils


pytestmark = POSTGRES_MARKS
PURPOSES = ("registration", "change_phone", "password_reset")


def test_expired_login_cannot_open_its_image_catalog(account_database, monkeypatch):
    client, _, _, _ = account_database
    issued_at = jwt_utils._utc_now()
    monkeypatch.setattr(jwt_utils, "_utc_now", lambda: issued_at)
    headers = authorization(login(client, "13900000071"))
    catalog = client.get("/api/images", headers=headers)
    assert catalog.status_code == 200
    assert [item["image_name"] for item in catalog.json()["data"]["items"]] == ["升级前已有影像"]

    _, _, expiry_hours = jwt_utils._get_jwt_settings()
    later = issued_at + timedelta(hours=expiry_hours, seconds=1)
    monkeypatch.setattr(jwt_utils, "_utc_now", lambda: later)
    expired = client.get("/api/images", headers=headers)
    assert expired.status_code == 401
    assert expired.json()["data"] == {"error_code": "AUTH_REQUIRED"}


@pytest.mark.parametrize("account_database", ["orm", "migration"], indirect=True)
@pytest.mark.parametrize("legacy_phone, legacy_password, is_admin", [
    ("13900000071", PASSWORD, False),
    ("13900000072", LEGACY_PASSWORD, True),
], ids=["ordinary", "admin"])
def test_registered_role_and_profile_survive_phone_change_and_password_reset(
    account_database, legacy_phone, legacy_password, is_admin,
):
    client, model_id, version_id, sessions = account_database
    pnvs = client.app.state.pnvs
    diagnostics = f"/api/models/{model_id}/versions/{version_id}/diagnostics"
    expected_access = 200 if is_admin else 403
    legacy = login(client, legacy_phone, legacy_password)
    assert legacy["userInfo"]["is_admin"] is is_admin
    assert legacy["userInfo"]["phone_verified"] is False
    request_reset_code(client, legacy_phone)
    assert not pnvs.calls

    old_phone, new_phone = "13900000081", "13900000082"
    allow_resend(sessions)
    registered = register(client, old_phone, is_admin=is_admin)["userInfo"]
    logged_in = login(client, old_phone)
    assert logged_in["userInfo"] == registered
    assert registered["phone_verified"] is True
    assert registered["is_admin"] is is_admin
    headers = authorization(logged_in)
    assert client.get(diagnostics, headers=headers).status_code == expected_access

    sent_requests = len(pnvs.calls)
    profile = client.put("/api/users/updateInfo", headers=headers, json={"username": "组合验收用户"})
    expected = {**registered, "username": "组合验收用户"}
    assert profile.status_code == 200
    assert profile.json()["data"] == expected
    assert len(pnvs.calls) == sent_requests

    allow_resend(sessions)
    change_input = change_phone_payload(client, headers, new_phone)
    changed = client.put("/api/users/changePhone", headers=headers, json=change_input)
    assert changed.status_code == 200
    expected["telNum"] = new_phone
    assert changed.json()["data"] == expected
    assert client.post("/api/users/login", json={"telNum": old_phone, "password": PASSWORD}).status_code == 400
    before_reset = login(client, new_phone)
    assert before_reset["userInfo"] == expected

    allow_resend(sessions)
    token = verify_reset_code(client, request_reset_code(client, new_phone))
    reset = client.put(RESET, json={"telNum": new_phone, "reset_token": token, "password": NEW_PASSWORD})
    assert reset.status_code == 200
    assert client.get("/api/users/info", headers=authorization(before_reset)).status_code == 401
    assert client.post("/api/users/login", json={"telNum": new_phone, "password": PASSWORD}).status_code == 400
    after_reset = login(client, new_phone, NEW_PASSWORD)
    assert after_reset["userInfo"] == expected
    assert client.get(diagnostics, headers=authorization(after_reset)).status_code == expected_access
    assert client.get("/api/users/info", headers=authorization(legacy)).json()["data"] == legacy["userInfo"]


def test_registration_change_phone_and_reset_sms_cannot_be_used_across_purposes(account_database):
    client, _, _, sessions = account_database
    pnvs = client.app.state.pnvs
    original = login(client, "13900000071")
    headers = authorization(original)
    target = "13900000081"
    registration = {
        "telNum": target, "name": "用途组合用户", "password": PASSWORD, "code": CODE,
        "request_id": send_registration_sms(client, target),
    }
    allow_resend(sessions)
    change = change_phone_payload(client, headers, target)

    assert_reset_reapply(client.post("/api/users/register", json={**registration, "request_id": change["request_id"]}))
    wrong_change = {**change, "request_id": registration["request_id"]}
    assert_reset_reapply(client.put("/api/users/changePhone", headers=headers, json=wrong_change))
    for source in (registration, change):
        assert_reset_reapply(client.post(f"{RESET}/verify", json={
            "telNum": target, "request_id": source["request_id"], "code": CODE,
        }))
    assert [action for action, _ in pnvs.calls] == ["SendSmsVerifyCode", "SendSmsVerifyCode"]
    assert client.get("/api/users/info", headers=headers).json()["data"] == original["userInfo"]

    registered = client.post("/api/users/register", json=registration)
    assert registered.status_code == 200
    allow_resend(sessions)
    recovery = request_reset_code(client, target)
    before = len(pnvs.calls)
    assert_reset_reapply(client.post("/api/users/register", json={**registration, "request_id": recovery["request_id"]}))
    assert len(pnvs.calls) == before

    # Free the target through the real change-phone path so the occupancy check cannot mask this rejection.
    allow_resend(sessions)
    registered_headers = authorization(registered.json()["data"])
    move = change_phone_payload(client, registered_headers, "13900000082")
    assert client.put("/api/users/changePhone", headers=registered_headers, json=move).status_code == 200
    allow_resend(sessions)
    change = change_phone_payload(client, headers, target)
    before = len(pnvs.calls)
    assert_reset_reapply(client.put("/api/users/changePhone", headers=headers, json={
        **change, "request_id": recovery["request_id"],
    }))
    assert len(pnvs.calls) == before
    assert client.get("/api/users/info", headers=headers).json()["data"] == original["userInfo"]
    assert client.put("/api/users/changePhone", headers=headers, json=change).status_code == 200


def test_other_purpose_codes_fail_with_a_valid_request_id(account_database):
    client, _, _, sessions = account_database
    pnvs = client.app.state.pnvs
    registration_phone, change_phone, reset_phone = "13900000081", "13900000082", "13900000083"
    registration_code, change_code, reset_code = "187260", "391745", "854602"
    register(client, reset_phone)
    headers = authorization(login(client, "13900000071"))

    allow_resend(sessions)
    pnvs.code = registration_code
    registration = {
        "telNum": registration_phone, "name": "验证码组合用户", "password": PASSWORD,
        "request_id": send_registration_sms(client, registration_phone),
    }
    allow_resend(sessions)
    pnvs.code = change_code
    change = change_phone_payload(client, headers, change_phone)
    allow_resend(sessions)
    pnvs.code = reset_code
    recovery = request_reset_code(client, reset_phone)

    for submit, payload, expected_code in (
        (partial(client.post, "/api/users/register"), registration, registration_code),
        (partial(client.put, "/api/users/changePhone", headers=headers), change, change_code),
        (partial(client.post, f"{RESET}/verify"), recovery, reset_code),
    ):
        for other_code in (registration_code, change_code, reset_code):
            if other_code == expected_code:
                continue
            # A provider PASS for another purpose's digits does not match this request's stored code.
            pnvs.code = other_code
            before = len(pnvs.calls)
            rejected = submit(json={**payload, "code": other_code})
            assert rejected.status_code == 400
            assert rejected.json()["data"] == {"error_code": "incorrect_code"}
            (action, fields), = pnvs.calls[before:]
            assert action == "CheckSmsVerifyCode"
            assert fields["OutId"] == [payload["request_id"]]
            assert fields["VerifyCode"] == [other_code]

        pnvs.code = expected_code
        assert submit(json={**payload, "code": expected_code}).status_code == 200


def _exercise_sms_config(client, sessions, phone, new_phone, settings):
    calls = client.app.state.pnvs.calls
    start = len(calls)
    receipts = []

    def send(path, target, headers=None):
        allow_resend(sessions)
        response = client.post(path, headers=headers, json={"telNum": target})
        assert response.status_code == 200
        received = response.json()["data"]
        receipts.append((target, received))
        return {"telNum": target, "request_id": received["request_id"], "code": CODE}

    registration = send("/api/users/register/sms", phone)
    registered = client.post("/api/users/register", json={
        **registration, "name": f"测试配置{phone}", "password": PASSWORD,
    })
    assert registered.status_code == 200
    headers = authorization(registered.json()["data"])

    change = send("/api/users/changePhone/sms", new_phone, headers)
    updated = client.put("/api/users/changePhone", headers=headers, json={**change, "oldPassword": PASSWORD})
    assert updated.status_code == 200

    recovery = send(f"{RESET}/sms", new_phone)
    verify_reset_code(client, recovery)

    sms_calls = calls[start:]
    for purpose, (target, receipt), send_call, verify_call in zip(
        PURPOSES, receipts, sms_calls[::2], sms_calls[1::2], strict=True,
    ):
        scheme, sign, template = settings[purpose]
        assert receipt["sign"] == sign
        assert receipt["masked_phone"] == f"{target[:3]}****{target[-4:]}"
        send_action, send_fields = send_call
        verify_action, verify_fields = verify_call
        assert (send_action, verify_action) == ("SendSmsVerifyCode", "CheckSmsVerifyCode")
        for fields in (send_fields, verify_fields):
            assert fields["PhoneNumber"] == [target]
            assert fields["SchemeName"] == [scheme]
            assert fields["OutId"] == [receipt["request_id"]]
        assert send_fields["SignName"] == [sign]
        assert send_fields["TemplateCode"] == [template]


def test_reloaded_sms_configuration_keeps_send_verify_and_signature_paired(account_database, monkeypatch):
    client, _, _, sessions = account_database
    app = client.app
    pnvs = app.state.pnvs
    first_settings = {purpose: (purpose, "隔离签名", f"TEST_{purpose.upper()}") for purpose in PURPOSES}
    _exercise_sms_config(client, sessions, "13900000081", "13900000082", first_settings)

    allow_resend(sessions)
    pending_phone = "13900000083"
    pending = {
        "telNum": pending_phone, "name": "旧配置待注册", "password": PASSWORD, "code": CODE,
        "request_id": send_registration_sms(client, pending_phone),
    }
    before = len(pnvs.calls)
    with monkeypatch.context() as missing:
        missing.delenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
        with TestClient(app, client=("192.0.2.10", 50000)) as restarted:
            unavailable = restarted.post("/api/users/register/sms", json={"telNum": pending_phone})
            assert unavailable.status_code == 503
            assert unavailable.json()["data"] == {"error_code": "unavailable"}
            assert restarted.post("/api/users/register", json=pending).status_code == 503
            assert login(restarted, "13900000082")["userInfo"]["phone_verified"] is True
    assert len(pnvs.calls) == before

    second_settings = {
        purpose: (f"b_{purpose}", f"交付测试签名{i}", f"HANDOVER_{purpose.upper()}")
        for i, purpose in enumerate(PURPOSES, start=1)
    }
    for purpose, (scheme, sign, template) in second_settings.items():
        monkeypatch.setenv(f"SMS_{purpose.upper()}_SCHEME", scheme)
        monkeypatch.setenv(f"SMS_{purpose.upper()}_SIGN", sign)
        monkeypatch.setenv(f"SMS_{purpose.upper()}_TEMPLATE", template)

    with TestClient(app, client=("192.0.2.10", 50000)) as restarted:
        assert_reset_reapply(restarted.post("/api/users/register", json=pending))
        assert len(pnvs.calls) == before

        async def send_timeout(request):
            raise httpx.ReadTimeout("mock PNVS timeout", request=request)

        pnvs.send_replies.put_nowait(send_timeout)
        phone, new_phone = "13900000084", "13900000085"
        allow_resend(sessions)
        timeout = restarted.post("/api/users/register/sms", json={"telNum": phone})
        assert timeout.status_code == 503
        assert timeout.json()["data"]["error_code"] == "unavailable"
        assert 0 < timeout.json()["data"]["retry_after"] <= 60
        waiting = restarted.post("/api/users/register/sms", json={"telNum": phone})
        assert waiting.status_code == 429
        assert waiting.json()["data"]["error_code"] == "wait"

        _exercise_sms_config(restarted, sessions, phone, new_phone, second_settings)
        allow_resend(sessions)
        recovery = request_reset_code(restarted, new_phone)

        async def unverified(_request):
            return httpx.Response(200, json={"Success": True, "Code": "OK", "Model": {"VerifyResult": "UNKNOWN"}})

        pnvs.verify_replies.put_nowait(unverified)
        failure = restarted.post(f"{RESET}/verify", json=recovery)
        assert failure.status_code == 400
        assert failure.json()["data"] == {"error_code": "incorrect_code"}
        assert login(restarted, new_phone)["userInfo"]["phone_verified"] is True
        verify_reset_code(restarted, recovery)
