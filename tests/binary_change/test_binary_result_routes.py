from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
import rasterio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader
from rasterio.transform import from_origin

from config.db_config import get_db
from crud.binary_change import tasks as task_crud
from router.binary_change.routes import router
from utils.security.get_user_by_token import get_current_user
from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http
TASK_ID = "1" * 32
RESULT_URL = f"/api/binary-change-tasks/{TASK_ID}/result"


@pytest.fixture
def binary_result(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(root))
    transform = from_origin(0, 200, 100, 100)
    profile = dict(driver="GTiff", width=3, height=2, crs="EPSG:6933", transform=transform, dtype="uint8")
    sources = []
    for index, name in enumerate(("before", "after"), 1):
        path = tmp_path / f"{name}.tif"
        with rasterio.open(path, "w", count=3, **profile) as dataset:
            dataset.write(np.arange(18, dtype="uint8").reshape(3, 2, 3))
        sources.append({
            "id": index, "name": name, "capture_date": None, "path": str(path),
            "sha256": sha256(path.read_bytes()).hexdigest(), "mask_sha256": None,
        })
    raster = root / "binary-change" / TASK_ID / "binary.tif"
    raster.parent.mkdir(parents=True)
    # Two changed cells, three unchanged, and one excluded NoData cell.
    with rasterio.open(raster, "w", count=1, nodata=255, **profile) as dataset:
        dataset.write(np.array([[1, 255, 0], [0, 1, 0]], dtype="uint8"), 1)
    row = SimpleNamespace(
        id=TASK_ID, inputs=sources, model={"id": 8, "name": "sample", "version_id": 9, "version": "1.0.0", "threshold": 0.5},
        # Legacy artifact metadata did not record changed_pixels.
        artifact={
            "width": 3, "height": 2, "crs": "EPSG:6933", "transform": list(transform)[:6],
            "nodata": 255, "valid_pixels": 5, "sha256": sha256(raster.read_bytes()).hexdigest(),
        },
    )
    job = SimpleNamespace(status="SUCCEEDED", failure=None, cleanup_pending=False, started_at=None, finished_at=None)
    monkeypatch.setattr(task_crud, "get_for_owner", AsyncMock(
        side_effect=lambda db, user_id, task_id: (row, job) if (user_id, task_id) == (7, TASK_ID) else None,
    ))
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: SimpleNamespace(rollback=AsyncMock())
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    return TestClient(app, raise_server_exceptions=False), row, job, raster


def test_binary_report_uses_each_requested_unit_and_defaults_to_hectares(binary_result):
    client, _, _, _ = binary_result
    expected = [
        ("?unit=m2", "20000 平方米", "50000 平方米"),
        ("?unit=km2", "0.02 平方公里", "0.05 平方公里"),
        ("?unit=ha", "2 公顷", "5 公顷"),
        ("", "2 公顷", "5 公顷"),
    ]
    for query, changed, valid in expected:
        response = client.get(f"{RESULT_URL}/report.pdf{query}")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["cache-control"] == "no-store"
        result = PdfReader(BytesIO(response.content)).pages[0].extract_text()
        assert changed in result and valid in result
        assert "40%" in result
    invalid = client.get(f"{RESULT_URL}/report.pdf?unit=acre")
    assert invalid.status_code == 422
    assert invalid.json()["code"] == 422


@pytest.mark.parametrize("index,period", [(0, "before"), (1, "after")])
def test_binary_report_names_missing_original_and_other_outputs_remain_available(binary_result, index, period):
    client, row, _, _ = binary_result
    original = Path(row.inputs[index]["path"])
    original.unlink()

    report = client.get(f"{RESULT_URL}/report.pdf")
    assert report.status_code == 409
    assert report.json()["data"]["missing_items"] == [{"period": period, "resource": "original"}]
    assert report.json()["data"]["error_code"] == "REPORT_ITEMS_MISSING"
    assert report.json()["data"]["status"] == "SUCCEEDED"
    assert str(original) not in report.text
    for suffix in ("", "/preview", "/raster", "/vector?format=gpkg"):
        response = client.get(f"{RESULT_URL}{suffix}")
        assert response.status_code == 200, response.text if response.is_error else None


def test_legacy_binary_report_without_mask_hash_works_when_no_sidecar_exists(binary_result):
    client, row, _, _ = binary_result
    for source in row.inputs:
        del source["mask_sha256"]
    assert client.get(f"{RESULT_URL}/report.pdf").status_code == 200


def test_binary_history_keeps_completed_task_even_when_its_raster_is_missing(binary_result, monkeypatch):
    client, row, job, raster = binary_result
    monkeypatch.setattr(task_crud, "list_succeeded", AsyncMock(return_value=([(row, job)], 1)))
    raster.unlink()

    history = client.get("/api/binary-change-tasks/history")
    assert history.status_code == 200
    assert history.json()["data"]["items"][0]["status"] == "SUCCEEDED"
    status = client.get(RESULT_URL.removesuffix("/result"))
    assert status.json()["data"]["status"] == "SUCCEEDED"
    detail = client.get(RESULT_URL)
    assert detail.status_code == 409
    assert detail.json()["message"] == "二值检测结果文件缺失或损坏。如需重新检测，请核对影像和模型后再提交"
    report = client.get(f"{RESULT_URL}/report.pdf")
    assert report.status_code == 409
    assert report.json()["data"]["missing_items"] == [{"resource": "raster"}]
    assert report.json()["data"]["status"] == "SUCCEEDED"
    for suffix in ("/preview", "/raster"):
        assert client.get(f"{RESULT_URL}{suffix}").status_code == 409
    vector = client.get(f"{RESULT_URL}/vector?format=gpkg")
    assert vector.status_code == 409
    assert vector.json()["data"]["error_code"] == "ARTIFACT_UNAVAILABLE"
    assert vector.json()["message"] == "找不到生成矢量文件所需的变化图。请重新进行变化检测后再导出。"


def test_binary_current_and_history_result_endpoints_check_owner_before_files(binary_result):
    client, _, _, _ = binary_result
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=8)
    for suffix in ("", "/preview", "/raster", "/vector?format=gpkg", "/report.pdf"):
        response = client.get(f"{RESULT_URL}{suffix}")
        assert response.status_code == 404
        assert response.json()["data"] == {"error_code": "NOT_FOUND"}
