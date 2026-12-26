from threading import enumerate as active_threads

import pytest
from fastapi.testclient import TestClient

from tests.support.accounts import LEGACY_PASSWORD, authorization, login


def test_login_entry_serves_only_the_existing_login_endpoint(monkeypatch):
    from login_app import app

    monkeypatch.setenv("LOGIN_PASSWORD_THREADS", "1")
    monkeypatch.setenv("LOGIN_DB_PREWARM", "0")

    with TestClient(app) as client:
        origin = "http://localhost:5173"
        invalid = client.post(
            "/api/users/login", headers={"Origin": origin}, json={"telNum": "0", "password": "example"},
        )
        assert invalid.status_code == 422
        assert invalid.json()["data"]["field"] == "telNum"
        assert invalid.headers["access-control-allow-origin"] == origin
        for path in ("/api/users/register", "/api/users/logout", "/api/images", "/docs", "/openapi.json"):
            assert client.post(path).status_code == 404
        assert client.get("/api/users/login").status_code == 405


def test_login_entry_refuses_a_nonpositive_password_thread_count(monkeypatch):
    from login_app import app

    monkeypatch.setenv("LOGIN_PASSWORD_THREADS", "0")
    monkeypatch.setenv("LOGIN_DB_PREWARM", "0")
    with pytest.raises(ValueError, match="LOGIN_PASSWORD_THREADS"):
        with TestClient(app):
            pytest.fail("Login started with no verification capacity")


def test_login_entry_refuses_to_prewarm_beyond_the_persistent_database_pool(monkeypatch):
    from config.db_config import async_engine
    from login_app import app

    pool_capacity = async_engine.sync_engine.pool.size()
    monkeypatch.setenv("LOGIN_DB_PREWARM", str(pool_capacity + 1))
    with pytest.raises(ValueError, match="LOGIN_DB_PREWARM.*DB_POOL_SIZE"):
        with TestClient(app):
            pytest.fail("Login started with a prewarm larger than its persistent pool")


@pytest.mark.parametrize("requested_prewarm", [0, 2])
@pytest.mark.postgres
def test_login_entry_accepts_a_legacy_account_and_releases_its_resources(
    account_database, monkeypatch, requested_prewarm,
):
    from config.db_config import async_engine, get_db
    from login_app import app

    web_client, _, _, _ = account_database
    monkeypatch.setitem(app.dependency_overrides, get_db, web_client.app.dependency_overrides[get_db])
    prewarm = min(requested_prewarm, async_engine.sync_engine.pool.size())
    monkeypatch.setenv("LOGIN_PASSWORD_THREADS", "2")
    monkeypatch.setenv("LOGIN_DB_PREWARM", str(prewarm))
    legacy_phone = "13900000072"

    with TestClient(app) as login_client:
        assert async_engine.sync_engine.pool.checkedin() == prewarm
        password_threads = [thread for thread in active_threads() if thread.name.startswith("login-password_")]
        assert len(password_threads) == 2
        wrong = login_client.post("/api/users/login", json={"telNum": legacy_phone, "password": LEGACY_PASSWORD.strip()})
        assert wrong.status_code == 400
        assert wrong.json()["data"]["field"] == "password"
        session = login(login_client, legacy_phone, LEGACY_PASSWORD)
        assert session["userInfo"]["telNum"] == legacy_phone
        assert session["userInfo"]["is_admin"] is True
        headers = authorization(session)
        assert web_client.get("/api/users/info", headers=headers).json()["data"] == session["userInfo"]
        assert web_client.post("/api/users/logout", headers=headers).status_code == 200
        assert web_client.get("/api/users/info", headers=headers).status_code == 401

    assert async_engine.sync_engine.pool.checkedin() == 0
    assert all(not thread.is_alive() for thread in password_threads)
