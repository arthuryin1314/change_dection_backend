import asyncio
from datetime import datetime, timezone
import os
import time
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from passlib.hash import bcrypt
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL",
)

PASSWORD = "RoleTest123!"
LEGACY_PASSWORD = " Legacy-account-Password123! "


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
                User(username="既有管理员", phone="13900000072", password=bcrypt.hash(LEGACY_PASSWORD), is_admin=True),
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


def _login(client, phone, password=PASSWORD):
    response = client.post("/api/users/login", json={"telNum": phone, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_registration_and_password_change_enforce_the_same_rules(registration_env):
    client, _, _ = registration_env
    phone = "13900000071"
    headers = _authorization(_login(client, phone))
    current = PASSWORD
    for index, (candidate, expected) in enumerate((
        ("abcd1", 422), ("a" * 20 + "1", 422), ("abcdef", 422), ("123456", 422), ("Abcde１", 422),
        ("abcde1", 200), ("A" * 19 + "1", 200), (" Ab1! ", 200),
    )):
        new_phone = f"1390000009{index}"
        registered = client.post("/api/users/register", json={
            "name": f"注册用户{index}", "telNum": new_phone, "password": candidate,
        })
        changed = client.put("/api/users/updatePassword", headers=headers, json={
            "oldPassword": current, "password": candidate,
        })
        assert (registered.status_code, changed.status_code) == (expected, expected)
        if expected == 200:
            _login(client, new_phone, candidate)
            current = candidate
            headers = _authorization(_login(client, phone, current))


def test_new_password_is_verified_past_bcrypt_byte_limit(registration_env):
    client, _, _ = registration_env
    phone = "13900000090"
    prefix = "A1" + "🔑" * 17
    password = prefix + "🔑"
    different_password = prefix + "🔒"
    result = client.post("/api/users/register", json={
        "name": "注册用户", "telNum": phone, "password": password,
    })
    assert result.status_code == 200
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
    for phone, password, is_admin in (("13900000071", PASSWORD, False), ("13900000072", LEGACY_PASSWORD, True)):
        session = _login(client, phone, password)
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
