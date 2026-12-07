import asyncio
from datetime import datetime, timezone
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
    from models.classification_results import ClassificationResult
    from models.images import BoundaryFile, Image
    from models.ml_models import MLModel
    from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion
    from models.users import User
    from router import identification_results, ml_models, users
    from router.image import images
    from utils.exception_handler import register_exception_handlers
    from utils.security import get_password_hash

    schema = "registration_roles_" + uuid4().hex
    engine = create_async_engine(
        os.environ["DATABASE_URL"], poolclass=NullPool,
        connect_args={"server_settings": {"search_path": f"{schema}, public"}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def prepare_database():
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(
                Base.metadata.create_all,
                tables=[
                    User.__table__, SystemModel.__table__, SystemModelVersion.__table__, ModelBuildAttempt.__table__,
                    Image.__table__, BoundaryFile.__table__, MLModel.__table__, ClassificationResult.__table__,
                ],
                checkfirst=False,
            )
        async with sessions.begin() as db:
            password = get_password_hash(PASSWORD)
            user = User(username="既有普通用户", phone="13900000071", password=password)
            db.add_all([
                user,
                User(username="既有管理员", phone="13900000072", password=password, is_admin=True),
            ])
            model = SystemModel(model_name="注册权限测试模型", model_type="land-cover")
            db.add(model)
            await db.flush()
            version = SystemModelVersion(
                model_id=model.id, version="v1", status="BUILD_FAILED", framework="PyTorch",
                input_description="RGB", code_config_sha256="a" * 64, weight_sha256="b" * 64,
            )
            image = Image(user_id=user.id, image_name="升级前已有影像")
            db.add_all([version, image])
            await db.flush()
            now = datetime.now(timezone.utc)
            db.add(ClassificationResult(
                id="7" * 32, user_id=user.id, source_image_id=image.id, status="SUCCEEDED",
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

    app = FastAPI()
    app.include_router(users.router)
    app.include_router(ml_models.router)
    app.include_router(images.router)
    app.include_router(identification_results.router)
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


def _login(client, phone):
    response = client.post("/api/users/login", json={"telNum": phone, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_user_management_lists_only_the_requested_roles_for_admins(registration_env):
    client, _, _ = registration_env
    user = _login(client, "13900000071")
    admin = _login(client, "13900000072")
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
    admin = _login(client, "13900000072")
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
