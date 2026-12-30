import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from starlette import formparsers

from config.db_config import get_db
from router.model import routes as model_routes
from utils.security.get_user_by_token import get_current_user


pytestmark = pytest.mark.http


@pytest.mark.parametrize("method,path", [
    ("post", "/api/models/upload"),
    ("put", "/api/models/1"),
    ("delete", "/api/models/1"),
    ("post", "/api/models/1/versions/2/production"),
    ("post", "/api/models/1/versions/2/offline"),
    ("post", "/api/models/1/versions/2/restore"),
])
def test_regular_user_cannot_mutate_catalog_even_with_invalid_payload(method, path):
    app = FastAPI()
    app.include_router(model_routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, is_admin=False)

    async def database():
        yield SimpleNamespace()

    app.dependency_overrides[get_db] = database
    with TestClient(app) as client:
        response = getattr(client, method)(path)
    assert response.status_code == 403


@pytest.mark.parametrize("method,path,status", [
    ("post", "/api/models/upload", 422),
])
def test_legacy_asset_mutations_are_disabled_for_admins_too(method, path, status):
    app = FastAPI()
    app.include_router(model_routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, is_admin=True)
    with TestClient(app) as client:
        response = getattr(client, method)(path)
    assert response.status_code == status


def test_model_upload_bounds_declared_and_streamed_multipart_body(monkeypatch):
    from router.model import upload as model_upload_request
    monkeypatch.setattr(model_upload_request, "UPLOAD_BODY_LIMIT", 100)
    app = FastAPI()
    app.include_router(model_routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, is_admin=True)
    with TestClient(app) as client:
        assert client.post("/api/models/upload", content=b"x" * 101).status_code == 413
        response = client.post("/api/models/upload", content=iter([b"x" * 60, b"x" * 60]), headers={"Content-Type": "multipart/form-data; boundary=x"})
        assert response.status_code == 413


def test_non_admin_upload_is_rejected_before_body_is_consumed():
    app = FastAPI()
    app.include_router(model_routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, is_admin=False)

    def body():
        raise AssertionError("unauthorized upload body must not be consumed")
        yield b"never"

    with TestClient(app) as client:
        response = client.post("/api/models/upload", content=body(), headers={"Content-Type": "multipart/form-data; boundary=x"})
    assert response.status_code == 403


def test_disconnect_during_model_upload_closes_partial_multipart_without_server_error(monkeypatch):
    original_spool = formparsers.SpooledTemporaryFile
    spooled = []

    def track_spool(*args, **kwargs):
        file = original_spool(*args, **kwargs)
        spooled.append(file)
        return file

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", track_spool)
    app = FastAPI()
    app.include_router(model_routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, is_admin=True)
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/api/models/upload", "query_string": b"",
        "headers": [(b"content-type", b"multipart/form-data; boundary=part")],
    }
    outgoing = []

    async def receive():
        if spooled:
            assert len(spooled) == 1 and not spooled[0].closed
            assert spooled[0].name is not None
            return {"type": "http.disconnect"}
        return {"type": "http.request", "more_body": True, "body": (
            b'--part\r\nContent-Disposition: form-data; name="file"; filename="model.zip"\r\n\r\n'
            + b"x" * (2 * 1024 * 1024)
        )}

    async def send(message):
        outgoing.append(message)

    asyncio.run(app(scope, receive, send))
    assert spooled[0].closed
    assert outgoing[0]["status"] == 499
    assert outgoing[1] == {"type": "http.response.body", "body": b""}
