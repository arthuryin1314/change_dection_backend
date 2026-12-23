from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config.db_config import get_db
from utils.security.get_user_by_token import get_current_user


pytestmark = pytest.mark.http


@pytest.mark.parametrize("business", ["identification-results", "change-results"])
@pytest.mark.parametrize("action", ["delete-preview", "delete-confirm"])
def test_history_deletion_wrong_method_allows_post(business, action):
    from main import app

    response = TestClient(app).put(f"/api/{business}/history/{action}")

    assert response.status_code == 405
    assert response.headers["allow"] == "POST"


def test_unified_history_validates_mode_before_pagination(monkeypatch):
    from main import app

    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: object())
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: SimpleNamespace(id=7))

    response = TestClient(app).get(
        "/api/change-results/history/unified",
        params={"mode": "invalid", "page": 0, "page_size": 101},
    )

    assert response.status_code == 422
    assert response.json()["data"] == {"error_code": "INVALID_FIELD", "field": "mode"}
    assert response.json()["message"] == "请选择支持的选项"
