"""Shared account database fixture and account flow helpers."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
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
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema

from tests.support.sms import CODE, FakePnvs, configure_fake_pnvs


PASSWORD = "RoleTest123!"
LEGACY_PASSWORD = " Legacy-Password12! "
NEW_PASSWORD = "NewPassword123!"
VERIFIED_PHONE = "13900000071"
UNREGISTERED_PHONE = "13900000081"
RESET = "/api/users/resetPassword"
ACCOUNT_CLOSURE_PATH = "/api/users/deleteUser"


def account_closure_confirmation(client, *, headers=None):
    preview = client.get(ACCOUNT_CLOSURE_PATH, headers=headers)
    assert preview.status_code == 200, preview.text
    token = preview.json()["data"]["confirmation_token"]
    assert token, preview.text
    return {"confirmation_token": token}


def confirm_account_closure(client, *, headers=None, confirmation=None):
    if confirmation is None:
        confirmation = account_closure_confirmation(client, headers=headers)
    return client.request("DELETE", ACCOUNT_CLOSURE_PATH, headers=headers, json=confirmation)


@pytest.fixture
def account_database(isolated_postgres, request, monkeypatch):
    from config.db_config import get_db
    from models.Base import Base
    from models.administrative_divisions import AdministrativeDivision
    from models.classification_results import ClassificationResult
    from models.image_map_publications import ImageMapPublication
    from models.images import Image, ImageMetadataPreference, ImageUploadReceipt
    from models.notifications import NotificationOperation, NotificationReminderProgress, OperationNotification
    from models.sms_verification import PasswordResetAuthorization, SmsSendCooldown, SmsVerification
    from models.system_models import ModelBuildAttempt, ModelValidationOperation, SystemModel, SystemModelVersion
    from models.users import User
    from router.identification import results as identification_results
    from router.model import routes as model_routes
    from router.accounts import routes as accounts
    from router.image import routes as images
    from router.notifications import routes as notification_routes
    from services.image import map_publications
    from services.sms.verification import SmsVerificationService
    from utils.web.exception_handler import register_exception_handlers
    from utils.security.passwords import get_password_hash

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
            ModelValidationOperation.__table__,
            Image.__table__, ImageMetadataPreference.__table__, ImageUploadReceipt.__table__, ImageMapPublication.__table__,
            AdministrativeDivision.__table__,
            ClassificationResult.__table__,
            NotificationOperation.__table__, OperationNotification.__table__, NotificationReminderProgress.__table__,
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
            try:
                yield
            finally:
                await map_publications.stop()

    app = FastAPI(lifespan=lifespan)
    app.state.pnvs = pnvs
    app.include_router(accounts.router)
    app.include_router(model_routes.router)
    app.include_router(images.router)
    app.include_router(notification_routes.router)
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
    from utils.security.passwords import verify_password

    queries = {
        "账号": "SELECT id, username, phone, is_admin, password, token_version FROM user_info ORDER BY id",
        "影像": "SELECT id, user_id, image_name FROM images ORDER BY id",
        "历史": "SELECT id, user_id, source_image_id, status FROM classification_results ORDER BY id",
        "模型版本": "SELECT id, model_id, status FROM system_model_versions ORDER BY id",
    }
    migrations = Path(__file__).resolve().parents[2] / "migrations"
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


def send_registration_sms(client, phone):
    sent = client.post("/api/users/register/sms", json={"telNum": phone})
    assert sent.status_code == 200, sent.text
    return sent.json()["data"]["request_id"]


def execute_isolated_sql(sessions, statement, **values):
    async def execute():
        async with sessions.begin() as db:
            await db.execute(text(statement), values)

    asyncio.run(execute())


def register(client, phone, *, password=PASSWORD, **role):
    response = client.post("/api/users/register", json={
        "name": f"用户{phone}", "telNum": phone, "password": password, **role,
        "request_id": send_registration_sms(client, phone), "code": CODE,
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]


def authorization(session):
    return {"Authorization": f"Bearer {session['token']}"}


def login(client, phone, password=PASSWORD):
    response = client.post("/api/users/login", json={"telNum": phone, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def change_phone_payload(client, headers, phone, password=PASSWORD):
    sent = client.post("/api/users/changePhone/sms", headers=headers, json={"telNum": phone})
    assert sent.status_code == 200, sent.text
    return {"telNum": phone, "oldPassword": password, "request_id": sent.json()["data"]["request_id"], "code": CODE}


def binding(sessions, user_id):
    async def read():
        async with sessions() as db:
            result = await db.execute(text("""
                SELECT phone, phone_binding_version, phone_verified_at FROM user_info WHERE id = :user_id
            """), {"user_id": user_id})
            return tuple(result.one())

    return asyncio.run(read())


def allow_resend(sessions):
    execute_isolated_sql(sessions, "UPDATE sms_send_cooldowns SET retry_at = clock_timestamp()")


def mark_verified(sessions, phone):
    execute_isolated_sql(sessions, "UPDATE user_info SET phone_verified_at = now() WHERE phone = :phone",
                          phone=phone)


def request_reset_code(client, phone):
    sent = client.post(f"{RESET}/sms", json={"telNum": phone})
    assert sent.status_code == 200, sent.text
    return {"telNum": phone, "request_id": sent.json()["data"]["request_id"], "code": CODE}


def verify_reset_code(client, code_input):
    verified = client.post(f"{RESET}/verify", json=code_input)
    assert verified.status_code == 200
    grant = verified.json()["data"]
    assert set(grant) == {"reset_token", "expires_in"}
    assert grant["expires_in"] == 300
    return grant["reset_token"]


def assert_reset_reapply(response):
    assert response.status_code == 400, response.text
    assert response.json()["data"] == {"error_code": "reapply"}
