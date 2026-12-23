from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from config.db_config import get_db
from router.model.routes import router
from tests.support.model_package_fixtures import package_bytes
from utils.security.get_user_by_token import get_current_user
from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, is_admin=True)
    app.dependency_overrides[get_db] = lambda: None
    return TestClient(app)


@pytest.mark.parametrize(("fields", "filename", "field", "error_code"), [
    ([("model_id", "2"), ("model_id", "3")], "bad.txt", "model_id", "INVALID_FIELD"),
    ([("model_id", "bad")], "bad.txt", "file", "INVALID_FIELD"),
    ([("model_id", "2"), ("tags", "[]")], "bad.zip", "tags", "INVALID_FIELD"),
    ([("model_name", "a")], "bad.zip", "model_name", "INVALID_FIELD"),
    ([("model_name", "可用名称"), ("tags", "not JSON")], "bad.zip", "tags", "INVALID_FIELD"),
    ([("model_id", "2")], "bad.zip", "file", "MODEL_PACKAGE_INVALID"),
])
def test_model_upload_reports_invalid_fields_before_reading_package(client, fields, filename, field, error_code):
    files = [*[(name, (None, value)) for name, value in fields], ("file", (filename, b"bad archive"))]
    response = client.post("/api/models/upload", files=files)
    assert response.status_code == 422
    assert response.json()["data"] == {"error_code": error_code, "field": field}


def test_model_upload_request_limit_explains_how_to_resize_package(client):
    response = client.post(
        "/api/models/upload",
        headers={"content-length": "537919489"},
        files={"file": ("model.zip", b"")},
    )

    assert response.status_code == 413
    assert response.json()["data"]["error_code"] == "UPLOAD_TOO_LARGE"
    assert "513 MB" in response.json()["message"]
    assert "ZIP 缩小到 512 MB 以内" in response.json()["message"]


@pytest.mark.parametrize("missing", [
    ["environment.yml"], ["adapter.py", "config.json", "weights/model.pth"],
])
def test_model_upload_reports_the_actual_missing_files(client, missing):
    incomplete = BytesIO()
    with ZipFile(BytesIO(package_bytes())) as complete, ZipFile(incomplete, "w") as output:
        for name in complete.namelist():
            if name not in missing:
                output.writestr(name, complete.read(name))

    response = client.post(
        "/api/models/upload", data={"model_id": "2"}, files={"file": ("model.zip", incomplete.getvalue())},
    )

    assert response.status_code == 422
    assert response.json()["data"] == {
        "error_code": "MODEL_PACKAGE_MISSING_ITEMS", "field": "file", "missing_items": missing,
    }
    assert "补齐" in response.json()["message"]
