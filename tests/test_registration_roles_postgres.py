import asyncio
import os
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL",
)

PASSWORD = "RoleTest123!"


@pytest.fixture
def registration_env():
    from config.db_config import get_db
    from models.Base import Base
    from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion
    from models.users import User
    from router import ml_models, users
    from utils.exception_handler import register_exception_handlers
    from utils.security import get_password_hash

    schema = "registration_roles_" + uuid4().hex
    engine = create_async_engine(
        os.environ["DATABASE_URL"], poolclass=NullPool,
        connect_args={"server_settings": {"search_path": schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def prepare_database():
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(Base.metadata.create_all, tables=[
                User.__table__, SystemModel.__table__, SystemModelVersion.__table__, ModelBuildAttempt.__table__,
            ])
        async with sessions.begin() as db:
            password = get_password_hash(PASSWORD)
            db.add_all([
                User(username="既有普通用户", phone="13900000071", password=password),
                User(username="既有管理员", phone="13900000072", password=password, is_admin=True),
            ])
            model = SystemModel(model_name="注册权限测试模型", model_type="land-cover")
            db.add(model)
            await db.flush()
            version = SystemModelVersion(
                model_id=model.id, version="v1", status="BUILD_FAILED", framework="PyTorch",
                input_description="RGB", code_config_sha256="a" * 64, weight_sha256="b" * 64,
            )
            db.add(version)
            await db.flush()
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

    app = FastAPI()
    app.include_router(users.router)
    app.include_router(ml_models.router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = database
    try:
        model_id, version_id = asyncio.run(prepare_database())
        with TestClient(app) as client:
            yield client, model_id, version_id
    finally:
        asyncio.run(cleanup_database())


def test_original_registration_sessions_have_the_selected_permissions(registration_env):
    client, model_id, version_id = registration_env
    diagnostics = f"/api/models/{model_id}/versions/{version_id}/diagnostics"
    for phone, role, expected_status in (
        ("13900000081", {"is_admin": True}, 200),
        ("13900000082", {"is_admin": False}, 403),
        ("13900000083", {}, 403),
    ):
        session = _register(client, phone, **role)
        access = client.get(diagnostics, headers=_authorization(session))
        assert access.status_code == expected_status, access.text
        if expected_status == 200:
            assert access.json()["data"]["version_id"] == version_id
        assert session["userInfo"]["is_admin"] is (expected_status == 200)


def _register(client, phone, **role):
    response = client.post("/api/users/register", json={
        "name": f"用户{phone}", "telNum": phone, "password": PASSWORD, **role,
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _authorization(session):
    return {"Authorization": f"Bearer {session['token']}"}


@pytest.mark.parametrize("is_admin, expected_status", [(False, 403), (True, 200)])
def test_registered_role_survives_profile_refresh_and_relogin(registration_env, is_admin, expected_status):
    client, model_id, version_id = registration_env
    phone = "13900000081"
    registered = _register(client, phone, is_admin=is_admin)
    refreshed = client.get("/api/users/info", headers=_authorization(registered))
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"]["is_admin"] is is_admin

    logged_out = client.post("/api/users/logout", headers=_authorization(registered))
    assert logged_out.status_code == 200, logged_out.text
    login = client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD})
    assert login.status_code == 200, login.text
    session = login.json()["data"]
    assert session["userInfo"]["is_admin"] is is_admin
    headers = _authorization(session)
    refreshed = client.get("/api/users/info", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"]["is_admin"] is is_admin
    access = client.get(f"/api/models/{model_id}/versions/{version_id}/diagnostics", headers=headers)
    assert access.status_code == expected_status, access.text


def test_existing_accounts_show_their_persisted_roles(registration_env):
    client, _, _ = registration_env
    for phone, is_admin in (("13900000071", False), ("13900000072", True)):
        login = client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD})
        assert login.status_code == 200, login.text
        session = login.json()["data"]
        assert session["userInfo"]["is_admin"] is is_admin
        profile = client.get("/api/users/info", headers=_authorization(session))
        assert profile.status_code == 200, profile.text
        assert profile.json()["data"]["is_admin"] is is_admin


@pytest.mark.parametrize("is_admin, expected_status", [(False, 403), (True, 200)])
def test_profile_updates_cannot_change_role_or_model_management_permissions(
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

    response = client.put("/api/users/updateInfo", json={
        "username": "新用户名", "telNum": phone, "is_admin": not is_admin,
    }, headers=headers)
    assert response.status_code == 200, response.text
    expected_profile = {
        "id": session["userInfo"]["id"], "username": "新用户名", "telNum": phone, "is_admin": is_admin,
    }
    assert response.json()["data"] == expected_profile
    refreshed = client.get("/api/users/info", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"] == expected_profile

    after = client.put(model_path, json={
        "model_name": "资料修改后", "description": None, "tags": [],
    }, headers=headers)
    assert after.status_code == expected_status, after.text
