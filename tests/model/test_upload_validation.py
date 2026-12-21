from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from config.db_config import get_db
from router.model.routes import router
from utils.security.get_user_by_token import get_current_user


pytestmark = pytest.mark.http


@pytest.mark.parametrize(("fields", "filename", "detail"), [
    ([("model_id", "2"), ("model_id", "3")], "bad.txt", "上传字段非法或重复"),
    ([("model_id", "bad")], "bad.txt", "请选择 ZIP 模型包"),
    ([("model_id", "2"), ("tags", "[]")], "bad.zip",
     "新模型需要合法的名称、描述和 JSON 标签数组；追加版本仅需 model_id"),
    ([("model_id", "2")], "bad.zip", "ZIP 中央目录不存在"),
])
def test_model_upload_reports_invalid_fields_before_reading_package(fields, filename, detail):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, is_admin=True)
    app.dependency_overrides[get_db] = lambda: None

    files = [*[(name, (None, value)) for name, value in fields], ("file", (filename, b"bad archive"))]
    with TestClient(app) as client:
        response = client.post("/api/models/upload", files=files)
    assert response.status_code == 422
    assert response.json()["detail"] == detail
