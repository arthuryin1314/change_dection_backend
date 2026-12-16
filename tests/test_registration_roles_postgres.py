import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import partial
from ipaddress import ip_address
import os
from pathlib import Path
import time
from threading import Barrier
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from passlib.hash import bcrypt
import psycopg2
from psycopg2 import sql
from psycopg2.extras import NamedTupleCursor
import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema

from tests.test_sms_verification_postgres import CODE, FakePnvs, configure_fake_pnvs


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL",
)

PASSWORD = "RoleTest123!"
LEGACY_PASSWORD = " Legacy-account-Password123! "


@pytest.fixture
def registration_env(account_database):
    client, model_id, version_id, _ = account_database
    return client, model_id, version_id


@pytest.fixture
def account_database(request, monkeypatch):
    from config.db_config import get_db
    from models.Base import Base
    from models.classification_results import ClassificationResult
    from models.images import BoundaryFile, Image
    from models.ml_models import MLModel
    from models.sms_verification import PasswordResetAuthorization, SmsSendCooldown, SmsVerification
    from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion
    from models.users import User
    from router import identification_results, ml_models, users
    from router.image import images
    from services.sms_verification import SmsVerificationService
    from utils.exception_handler import register_exception_handlers
    from utils.security import get_password_hash

    database_mode = getattr(request, "param", "orm")
    use_migration = database_mode == "migration"
    schema = "registration_roles_" + uuid4().hex
    engine = create_async_engine(
        os.environ["DATABASE_URL"], poolclass=NullPool,
        connect_args={"server_settings": {"search_path": f"{schema}, public"}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    configure_fake_pnvs(monkeypatch)
    if database_mode == "sms_unconfigured":
        monkeypatch.delenv("SMS_VERIFICATION_HMAC_KEY")
    pnvs = FakePnvs()

    async def prepare_database():
        tables = [
            SystemModel.__table__, SystemModelVersion.__table__, ModelBuildAttempt.__table__,
            Image.__table__, BoundaryFile.__table__, MLModel.__table__, ClassificationResult.__table__,
        ]
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            if use_migration:
                # Account schema before migration 016, including its existing uniqueness guarantees.
                await connection.execute(text("""
                    CREATE TABLE user_info (
                        id SERIAL PRIMARY KEY,
                        username VARCHAR(50) NOT NULL UNIQUE,
                        phone VARCHAR(20) NOT NULL UNIQUE,
                        password VARCHAR(255) NOT NULL,
                        token_version INTEGER NOT NULL DEFAULT 0,
                        is_admin BOOLEAN NOT NULL DEFAULT false,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                """))
            else:
                tables.insert(0, User.__table__)
                tables.extend([
                    SmsSendCooldown.__table__, SmsVerification.__table__, PasswordResetAuthorization.__table__,
                ])
            await connection.run_sync(
                Base.metadata.create_all, tables=tables, checkfirst=False,
            )
        async with sessions.begin() as db:
            user_id = await db.scalar(insert(User.__table__).values(
                username="既有普通用户", phone="13900000071", password=get_password_hash(PASSWORD),
            ).returning(User.id))
            await db.execute(insert(User.__table__).values(
                username="既有管理员", phone="13900000072", password=bcrypt.hash(LEGACY_PASSWORD), is_admin=True,
            ).returning(User.id))
            model = SystemModel(model_name="注册权限测试模型", model_type="land-cover")
            db.add(model)
            await db.flush()
            version = SystemModelVersion(
                model_id=model.id, version="v1", status="BUILD_FAILED", framework="PyTorch",
                input_description="RGB", code_config_sha256="a" * 64, weight_sha256="b" * 64,
            )
            image = Image(user_id=user_id, image_name="升级前已有影像")
            db.add_all([version, image])
            await db.flush()
            now = datetime.now(timezone.utc)
            db.add(ClassificationResult(
                id="7" * 32, user_id=user_id, source_image_id=image.id, status="SUCCEEDED",
                identity_sha256="a" * 64, image_content_sha256="b" * 64, weight_content_sha256="c" * 64,
                inference_parameters={}, classification_scheme_version="1", pipeline_version="1",
                grid_policy_version="1", lease_owner="test", started_at=now, heartbeat_at=now, completed_at=now,
            ))
            return model.id, version.id

    async def database():
        async with sessions() as db:
            yield db

    async def cleanup_database():
        try:
            async with engine.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        finally:
            await engine.dispose()

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(transport=httpx.MockTransport(pnvs)) as http:
            app.state.sms_verification = SmsVerificationService(sessions, http)
            yield

    app = FastAPI(lifespan=lifespan)
    app.state.pnvs = pnvs
    app.include_router(users.router)
    app.include_router(ml_models.router)
    app.include_router(images.router)
    app.include_router(identification_results.router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = database
    try:
        model_id, version_id = asyncio.run(prepare_database())
        if use_migration:
            _upgrade_accounts(schema)
        with TestClient(app, client=("192.0.2.10", 50000)) as client:
            yield client, model_id, version_id, sessions
    finally:
        asyncio.run(cleanup_database())


def _upgrade_accounts(schema):
    from utils.security import verify_password

    queries = {
        "账号": "SELECT id, username, phone, is_admin, password, token_version FROM user_info ORDER BY id",
        "影像": "SELECT id, user_id, image_name FROM images ORDER BY id",
        "历史": "SELECT id, user_id, source_image_id, status FROM classification_results ORDER BY id",
        "模型版本": "SELECT id, model_id, status FROM system_model_versions ORDER BY id",
    }
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    connection = psycopg2.connect(os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1))
    connection.autocommit = True
    try:
        with connection.cursor(cursor_factory=NamedTupleCursor) as cursor:
            cursor.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            before = {}
            for label, query in queries.items():
                cursor.execute(query)
                before[label] = cursor.fetchall()
            password_hashes = {account.phone: account.password for account in before["账号"]}
            for phone, password in (("13900000071", PASSWORD), ("13900000072", LEGACY_PASSWORD)):
                password_works = verify_password(password, password_hashes[phone])
                assert password_works

            for migration in (
                "016_phone_verification.sql", "017_sms_verification.sql", "018_password_reset_authorizations.sql",
            ):
                cursor.execute((migrations / migration).read_text(encoding="utf-8"))

            for label, query in queries.items():
                cursor.execute(query)
                data_preserved = cursor.fetchall() == before[label]
                assert data_preserved, f"升级保留检查失败：{label}"
    finally:
        connection.close()


def test_legacy_registration_without_sms_cannot_create_an_account(registration_env):
    client, _, _ = registration_env
    phone = "13900000081"
    payload = {"name": "旧版注册", "telNum": phone, "password": PASSWORD}
    for fields in ({}, {"request_id": uuid4().hex}, {"code": CODE}):
        registration = client.post("/api/users/register", json={**payload, **fields})
        assert registration.status_code == 422
        assert registration.json()["data"] is None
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
        "request_id": _send_registration_sms(client, phone),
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
        "request_id": _send_registration_sms(client, phone),
    }
    for invalid in ({"name": " "}, {"name": "字" * 51}, {"telNum": "1390000008１"}, {"is_admin": "true"}):
        denied = client.post("/api/users/register", json={**payload, **invalid})
        assert denied.status_code == 422
        assert denied.json()["data"] is None
    assert [action for action, _ in client.app.state.pnvs.calls] == ["SendSmsVerifyCode"]
    assert client.post("/api/users/register", json=payload).status_code == 200


def _send_registration_sms(client, phone):
    sent = client.post("/api/users/register/sms", json={"telNum": phone})
    assert sent.status_code == 200, sent.text
    return sent.json()["data"]["request_id"]


def _execute_isolated_sql(sessions, statement, **values):
    async def execute():
        async with sessions.begin() as db:
            await db.execute(text(statement), values)

    asyncio.run(execute())


def test_registration_rejects_cross_number_cross_purpose_and_expired_codes(account_database):
    from services.sms_verification import SmsContext, SmsPurpose

    client, _, _, sessions = account_database
    phone, other = "13900000081", "13900000082"
    request_id = _send_registration_sms(client, phone)
    payload = {"name": "手机号核验", "password": PASSWORD, "code": CODE}

    original = _login(client, "13900000071")
    binding = SmsContext(SmsPurpose.BIND_PHONE, other, account_id=original["userInfo"]["id"], binding_version=1)
    alternate = client.portal.call(partial(
        client.app.state.sms_verification.send, binding, source=ip_address("192.0.2.11"),
    ))
    for challenge in (alternate.request_id, request_id):
        rejected = client.post("/api/users/register", json={**payload, "telNum": other, "request_id": challenge})
        assert rejected.status_code == 400
        assert rejected.json()["data"] == {"error_code": "reapply"}
    _execute_isolated_sql(sessions, """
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
        "request_id": _send_registration_sms(client, phone),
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
    assert _login(client, phone)["userInfo"] == session["userInfo"]
    diagnostics = f"/api/models/{model_id}/versions/{version_id}/diagnostics"
    assert client.get(diagnostics, headers=_authorization(session)).status_code == 403


def test_registration_conflicts_preserve_existing_owners(registration_env):
    client, _, _ = registration_env
    occupied, new_phone = "13900000071", "13900000081"
    original = _login(client, occupied)
    blocked = client.post("/api/users/register/sms", json={"telNum": occupied})
    assert blocked.status_code == 409
    assert "手机号已被注册" in blocked.json()["message"]
    assert not client.app.state.pnvs.calls

    payload = {
        "name": original["userInfo"]["username"], "telNum": new_phone, "password": PASSWORD,
        "is_admin": True, "request_id": _send_registration_sms(client, new_phone), "code": CODE,
    }
    conflict = client.post("/api/users/register", json=payload)
    assert conflict.status_code == 409
    assert conflict.json()["data"] == {"error_code": "reapply"}
    assert client.post("/api/users/login", json={"telNum": new_phone, "password": PASSWORD}).status_code == 400
    assert client.get("/api/users/info", headers=_authorization(original)).json()["data"] == original["userInfo"]
    replay = client.post("/api/users/register", json={**payload, "name": "改用新用户名"})
    assert replay.status_code == 400
    assert replay.json()["data"] == {"error_code": "reapply"}


def test_consumption_survives_a_deferred_registration_rollback(account_database, monkeypatch, capsys, caplog):
    from utils import exception

    monkeypatch.setattr(exception, "DEBUG_MODE", True)
    client, _, _, sessions = account_database
    phone = "13900000081"
    original = _login(client, "13900000071")
    payload = {
        "name": "注册回滚", "telNum": phone, "password": PASSWORD, "code": CODE,
        "request_id": _send_registration_sms(client, phone),
    }
    _execute_isolated_sql(sessions, """
        CREATE FUNCTION reject_test_registration() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '模拟注册提交失败'; END;
        $$ LANGUAGE plpgsql
    """)
    _execute_isolated_sql(sessions, """
        CREATE CONSTRAINT TRIGGER reject_test_registration AFTER INSERT ON user_info
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_test_registration()
    """)

    rejected = client.post("/api/users/register", json=payload)
    assert rejected.status_code == 500
    assert rejected.json()["data"] == {"error_code": "reapply"}
    assert "重新获取" in rejected.json()["message"]
    assert client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD}).status_code == 400
    assert client.get("/api/users/info", headers=_authorization(original)).json()["data"] == original["userInfo"]
    logs = capsys.readouterr().out + caplog.text
    assert PASSWORD not in logs + rejected.text
    assert CODE not in logs + rejected.text

    _execute_isolated_sql(sessions, "DROP TRIGGER reject_test_registration ON user_info")
    replay = client.post("/api/users/register", json=payload)
    assert replay.status_code == 400
    assert replay.json()["data"] == {"error_code": "reapply"}
    _execute_isolated_sql(sessions, "UPDATE sms_send_cooldowns SET retry_at = clock_timestamp()")
    new_request = _send_registration_sms(client, phone)
    assert new_request != payload["request_id"]
    assert client.post("/api/users/register", json={**payload, "request_id": new_request}).status_code == 200


@pytest.mark.parametrize("account_database", ["sms_unconfigured"], indirect=True)
def test_missing_sms_configuration_keeps_password_login_available(registration_env):
    client, _, _ = registration_env
    existing = _login(client, "13900000071")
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
        request_id = _send_registration_sms(client, phone)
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
    session = _register(client, "13900000081", **role)
    access = client.get(diagnostics, headers=_authorization(session))
    assert access.status_code == expected_status, access.text
    if expected_status == 200:
        assert access.json()["data"]["version_id"] == version_id
    assert session["userInfo"]["is_admin"] is (expected_status == 200)
    assert session["userInfo"]["phone_verified"] is True


def _register(client, phone, *, password=PASSWORD, **role):
    response = client.post("/api/users/register", json={
        "name": f"用户{phone}", "telNum": phone, "password": password, **role,
        "request_id": _send_registration_sms(client, phone), "code": CODE,
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _authorization(session):
    return {"Authorization": f"Bearer {session['token']}"}


def _login(client, phone, password=PASSWORD):
    response = client.post("/api/users/login", json={"telNum": phone, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.parametrize("candidate,expected", [
    ("abcd1", 422), ("a" * 20 + "1", 422), ("abcdef", 422), ("123456", 422), ("Abcde１", 422),
    ("abcde1", 200), ("A" * 19 + "1", 200), (" Ab1! ", 200),
], ids=["too-short", "too-long", "letters-only", "digits-only", "unicode-digit", "min", "max", "spaces"])
def test_registration_and_password_change_enforce_the_same_rules(registration_env, candidate, expected):
    client, _, _ = registration_env
    phone = "13900000071"
    headers = _authorization(_login(client, phone))
    new_phone = "13900000090"
    registered = client.post("/api/users/register", json={
        "name": "注册用户", "telNum": new_phone, "password": candidate,
        "request_id": _send_registration_sms(client, new_phone), "code": CODE,
    })
    changed = client.put("/api/users/updatePassword", headers=headers, json={
        "oldPassword": PASSWORD, "password": candidate,
    })
    assert (registered.status_code, changed.status_code) == (expected, expected)
    if expected == 200:
        _login(client, new_phone, candidate)
        _login(client, phone, candidate)


def test_new_password_is_verified_past_bcrypt_byte_limit(registration_env):
    client, _, _ = registration_env
    phone = "13900000090"
    prefix = "A1" + "🔑" * 17
    password = prefix + "🔑"
    different_password = prefix + "🔒"
    _register(client, phone, password=password)
    _login(client, phone, password)
    incorrect = client.post("/api/users/login", json={"telNum": phone, "password": different_password})
    assert incorrect.status_code == 400


def test_password_validation_does_not_log_submitted_values(registration_env, monkeypatch, capsys):
    from utils import exception

    monkeypatch.setattr(exception, "DEBUG_MODE", True)
    client, _, _ = registration_env
    session = _login(client, "13900000071")
    result = client.put("/api/users/updatePassword", headers=_authorization(session), json={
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
    first_session = _login(client, phone, original_password)
    first_headers = _authorization(first_session)
    # The JWT's time claims have whole-second precision.
    time.sleep(1)
    second_headers = _authorization(_login(client, phone, original_password))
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
        _login(client, phone, original_password)

    result = client.put(path, headers=first_headers, json={"oldPassword": original_password, "password": new_password})
    assert result.status_code == 200
    for headers in (first_headers, second_headers):
        assert client.get("/api/users/info", headers=headers).status_code == 401
    old_login = client.post("/api/users/login", json={"telNum": phone, "password": original_password})
    assert old_login.status_code == 400
    trimmed_login = client.post("/api/users/login", json={"telNum": phone, "password": new_password.strip()})
    assert trimmed_login.status_code == 400
    new_session = _authorization(_login(client, phone, new_password))
    assert client.get("/api/users/info", headers=new_session).status_code == 200


def test_user_management_lists_only_the_requested_roles_for_admins(registration_env):
    client, _, _ = registration_env
    user = _login(client, "13900000071")
    admin = _login(client, "13900000072", LEGACY_PASSWORD)
    user_row = {"id": user["userInfo"]["id"], "username": "既有普通用户", "is_admin": False}
    admin_row = {"id": admin["userInfo"]["id"], "username": "既有管理员", "is_admin": True}
    path = "/api/users/manage"

    for params, expected in (
        ({"role": "user"}, [user_row]),
        ({"role": "admin"}, [admin_row]),
        ({"role": "all"}, [user_row, admin_row]),
        ({}, [user_row, admin_row]),
    ):
        response = client.get(path, params=params, headers=_authorization(admin))
        assert response.status_code == 200, response.text
        assert response.json()["data"] == expected

    denied = client.get(path, headers=_authorization(user))
    assert denied.status_code == 403, denied.text
    invalid = client.get(path, params={"role": "other"}, headers=_authorization(admin))
    assert invalid.status_code == 422, invalid.text


def test_promoting_an_existing_user_grants_admin_access_to_the_same_login_session(registration_env):
    client, model_id, version_id = registration_env
    user = _login(client, "13900000071")
    admin = _login(client, "13900000072", LEGACY_PASSWORD)
    user_headers = _authorization(user)
    admin_headers = _authorization(admin)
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
    registered = _register(client, phone, is_admin=is_admin)
    assert registered["userInfo"]["is_admin"] is is_admin
    assert registered["userInfo"]["phone_verified"] is True
    refreshed = client.get("/api/users/info", headers=_authorization(registered))
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"] == registered["userInfo"]

    logged_out = client.post("/api/users/logout", headers=_authorization(registered))
    assert logged_out.status_code == 200, logged_out.text
    login = client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD})
    assert login.status_code == 200, login.text
    session = login.json()["data"]
    assert session["userInfo"] == registered["userInfo"]
    headers = _authorization(session)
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
    session = _register(client, phone, is_admin=is_admin)
    headers = _authorization(session)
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
    ordinary = _login(client, phone_a)
    admin = _login(client, occupied, LEGACY_PASSWORD)
    user_id = ordinary["userInfo"]["id"]
    for session, is_admin, diagnostics_status in ((ordinary, False, 403), (admin, True, 200)):
        assert session["userInfo"]["is_admin"] is is_admin
        assert session["userInfo"]["phone_verified"] is False
        headers = _authorization(session)
        profile = client.get("/api/users/info", headers=headers)
        assert profile.status_code == 200
        assert profile.json()["data"] == session["userInfo"]
        diagnostics = client.get(f"/api/models/{model_id}/versions/{version_id}/diagnostics", headers=headers)
        assert diagnostics.status_code == diagnostics_status

    first_headers = _authorization(ordinary)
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
    verified = _login(client, phone_a)
    second_headers = _authorization(verified)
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
    assert _login(client, phone_a)["userInfo"] == expected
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
    assert _login(client, phone_b)["userInfo"] == expected
    assert asyncio.run(edit_account(binding_query)) == binding_b2

    asyncio.run(edit_account("UPDATE user_info SET phone = :phone", phone=phone_a))
    binding_a3 = asyncio.run(edit_account(binding_query))
    assert binding_a3 == (phone_a, 3, None)
    expected = {**expected, "telNum": phone_a, "phone_verified": False}
    assert _login(client, phone_a)["userInfo"] == expected
    assert client.get("/api/users/info", headers=second_headers).json()["data"] == expected
