from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from router.model.routes import router
from tests.support.model_package_fixtures import package_bytes, valid_manifest
from utils.security.get_user_by_token import get_current_user
from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, is_admin=True)

    async def database():
        async with AsyncSession() as session:
            yield session

    app.dependency_overrides[get_db] = database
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


@pytest.mark.parametrize("length", ["-1", "invalid"])
def test_model_upload_uses_the_same_public_message_for_invalid_content_lengths(client, length):
    response = client.post(
        "/api/models/upload", headers={"content-length": length}, files={"file": ("model.zip", b"")},
    )

    assert response.status_code == 400
    assert response.json()["message"] == "无法识别上传数据的大小，模型包未接收。请重新上传，若仍失败，请联系开发人员"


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


def test_model_upload_explains_invalid_manifest_path_without_exposing_its_value(client):
    package = package_bytes(valid_manifest(weights=["C:/secret/weights.pth"]))

    response = client.post("/api/models/upload", data={"model_id": "2"}, files={"file": ("model.zip", package)})

    assert response.status_code == 422
    assert response.json()["data"] == {"error_code": "MODEL_PACKAGE_INVALID", "field": "file"}
    assert response.json()["message"] == (
        "manifest.yml 中请使用相对于 ZIP 根目录的路径，用 / 分隔。路径不能含盘符、反斜杠、冒号、控制字符、空路径段或 .、.. 目录。"
    )
    assert "secret" not in response.text
