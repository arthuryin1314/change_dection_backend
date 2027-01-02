import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import numpy as np
import pytest
import rasterio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader
from rasterio.transform import from_origin

from config.db_config import get_db
from crud.binary_change import repairs as repair_crud, tasks as task_crud
from models.binary_change_results import BinaryChangeResult
from models.inference_jobs import InferenceJob
from router.binary_change.routes import router
from services.binary_change import report as binary_report, tasks as task_service
from services.exports import legacy_pdf
from services.resource.heavy_tasks import heavy_tasks
from utils.security.get_user_by_token import get_current_user
from utils.report.thumbnail_cache import ThumbnailCache, cache_scope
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
    row = BinaryChangeResult(
        id=TASK_ID, user_id=7, inputs=sources,
        model={"id": 8, "name": "sample", "version_id": 9, "version": "1.0.0", "threshold": 0.5},
        succeeded_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
        # Legacy artifact metadata did not record changed_pixels.
        artifact={
            "width": 3, "height": 2, "crs": "EPSG:6933", "transform": list(transform)[:6],
            "nodata": 255, "valid_pixels": 5, "sha256": sha256(raster.read_bytes()).hexdigest(),
        },
    )
    job = InferenceJob(status="SUCCEEDED")
    monkeypatch.setattr(task_crud, "get_for_owner", AsyncMock(
        side_effect=lambda db, user_id, task_id: (row, job) if (user_id, task_id) == (7, TASK_ID) else None,
    ))
    monkeypatch.setattr(task_crud, "task_progress", AsyncMock(return_value=None))
    monkeypatch.setattr(binary_report.image_crud, "get_image_by_id", AsyncMock(return_value=None))
    monkeypatch.setattr(repair_crud, "latest_repair", AsyncMock(return_value=None))
    monkeypatch.setattr(task_service, "get_model_and_version", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(task_service, "get_version", AsyncMock(return_value=None))
    monkeypatch.setattr(legacy_pdf, "get_user_by_id", AsyncMock(
        side_effect=lambda db, user_id, *, lock: SimpleNamespace(id=user_id) if user_id == row.user_id and lock else None,
    ))
    monkeypatch.setattr(legacy_pdf, "history_exists", AsyncMock(
        side_effect=lambda db, user_id, source, result_id: (user_id, source, result_id) == (row.user_id, "binary_change", row.id)
        and row.succeeded_at is not None,
    ))
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: SimpleNamespace(
        rollback=AsyncMock(), execute=AsyncMock(), commit=AsyncMock(), close=AsyncMock(),
        scalar=AsyncMock(return_value=None),
    )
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


def test_binary_report_uses_catalog_at_acceptance_and_saved_detection_threshold(binary_result, monkeypatch):
    _, row, _, _ = binary_result
    image = SimpleNamespace(
        image_name="第一次导出前的名称", capture_date=date(2026, 7, 2), satellite="SAT-1",
        resolution=None, resolution_x=Decimal("0.7999999999998872"), resolution_y=Decimal("0.00004"),
    )
    monkeypatch.setattr(binary_report.image_crud, "get_image_by_id", AsyncMock(return_value=image))

    async def capture():
        captured = await binary_report.capture_report(SimpleNamespace(), 7, TASK_ID, "ha")
        image.image_name = "受理后修改的名称"
        image.capture_date = date(2026, 7, 3)
        return captured, await binary_report.report_context(SimpleNamespace(), 7, TASK_ID)

    captured, current = asyncio.run(capture())
    assert current.source_key == captured.source_key
    assert current.metadata["before"]["capture_date"] == "2026-07-03"
    binary_report.verify_captured_report(captured.snapshot)
    pdf = binary_report.render_captured_report(captured.snapshot, lambda *_: None)
    page = PdfReader(BytesIO(pdf)).pages[0].extract_text()
    assert "第一次导出前的名称" in page and "2026-07-02" in page
    assert "受理后修改的名称" not in page and "2026-07-03" not in page
    assert "0.8 × <0.0001 米/像素" in page
    assert f"阈值 {row.model['threshold']}" in page


def test_binary_report_reuses_prepared_sample_and_rejects_changed_raster(binary_result, tmp_path):
    _, row, _, raster = binary_result
    cache = ThumbnailCache(tmp_path / "shared-thumbnails", user_id=7)
    prepared_key = binary_report.prepare_binary_thumbnail(row, cache)
    thumbnail, = cache_scope(cache.root, 7, "binary", TASK_ID).glob("*.thumbnail")
    assert prepared_key == thumbnail.stem
    initial_mtime = thumbnail.stat().st_mtime_ns
    captured = asyncio.run(binary_report.capture_report(SimpleNamespace(), 7, TASK_ID, "ha"))
    content = binary_report.render_captured_report(captured.snapshot, lambda *_: None, thumbnail_cache=cache)
    assert "黑白变化图" in PdfReader(BytesIO(content)).pages[0].extract_text()
    assert thumbnail.stat().st_mtime_ns == initial_mtime

    with rasterio.open(raster, "r+") as result:
        pixels = result.read(1)
        pixels[0, 0] = 0
        result.write(pixels, 1)
    with pytest.raises(binary_report.BinaryTaskError) as exc:
        binary_report.render_captured_report(captured.snapshot, lambda *_: None, thumbnail_cache=cache)
    assert exc.value.data["raster_status"] == "corrupt"


def test_binary_repair_requires_a_valid_request_number(binary_result):
    client, _, _, _ = binary_result
    response = client.post(f"{RESULT_URL}/repairs", json={"request_id": "invalid"})
    assert response.status_code == 422, response.text


def test_binary_report_waits_without_holding_database_connection(binary_result):
    async def exercise():
        client, _, _, _ = binary_result
        db = SimpleNamespace(close=AsyncMock(), rollback=AsyncMock(), scalar=AsyncMock(return_value=None))
        client.app.dependency_overrides[get_db] = lambda: db
        task_id = uuid4()
        async with AsyncClient(transport=ASGITransport(app=client.app), base_url="http://test") as http:
            async with heavy_tasks.slot("cpu", 9):
                pending = asyncio.create_task(http.get(f"{RESULT_URL}/report.pdf", headers={"X-Heavy-Task-Id": str(task_id)}))
                async with asyncio.timeout(2):
                    while heavy_tasks.status(7, task_id) is None and not pending.done():
                        await asyncio.sleep(0)
                status = heavy_tasks.status(7, task_id)
                assert status is not None and status.state == "waiting" and status.reason == "cpu"
                db.close.assert_awaited_once()
                legacy_pdf.get_user_by_id.assert_awaited_once_with(db, 7, lock=True)
                task_crud.get_for_owner.assert_awaited_once_with(db, 7, TASK_ID)
                legacy_pdf.history_exists.assert_not_awaited()
            response = await asyncio.wait_for(pending, timeout=2)
            assert response.status_code == 200
            assert response.content.startswith(b"%PDF-")
            legacy_pdf.history_exists.assert_awaited_once_with(db, 7, "binary_change", TASK_ID)

    asyncio.run(exercise())


def test_closing_the_page_releases_a_report_that_is_still_queued(binary_result):
    async def exercise():
        client, _, _, _ = binary_result
        task_id = uuid4()
        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        outgoing = []
        path = f"{RESULT_URL}/report.pdf"
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
            "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(b"x-heavy-task-id", str(task_id).encode())],
        }

        async def send(message):
            outgoing.append(message)

        async with heavy_tasks.slot("cpu", 9):
            pending = asyncio.create_task(client.app(scope, incoming.get, send))
            async with asyncio.timeout(2):
                while heavy_tasks.status(7, task_id) is None and not pending.done():
                    await asyncio.sleep(0)
            assert heavy_tasks.status(7, task_id) is not None
            incoming.put_nowait({"type": "http.disconnect"})
            await asyncio.wait_for(pending, timeout=2)
            assert outgoing[0]["status"] == 400
            assert heavy_tasks.status(7, task_id) is None
            task_crud.get_for_owner.assert_awaited_once()
            assert task_crud.get_for_owner.await_args.args[1:] == (7, TASK_ID)
            legacy_pdf.history_exists.assert_not_awaited()

    asyncio.run(exercise())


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
    for suffix in ("", "/preview", "/raster"):
        response = client.get(f"{RESULT_URL}{suffix}")
        assert response.status_code == 200, response.text if response.is_error else None


def test_legacy_binary_report_without_mask_hash_works_when_no_sidecar_exists(binary_result):
    client, row, _, _ = binary_result
    for source in row.inputs:
        del source["mask_sha256"]
    assert client.get(f"{RESULT_URL}/report.pdf").status_code == 200


@pytest.mark.parametrize("raster_status", ["missing", "corrupt", "temporarily_unreadable", "pending_verification"])
def test_binary_history_returns_completed_task_and_unknown_stats_when_raster_is_unavailable(
    binary_result, monkeypatch, raster_status,
):
    client, row, job, raster = binary_result
    monkeypatch.setattr(task_crud, "list_succeeded", AsyncMock(return_value=([(row, job)], 1)))
    if raster_status == "missing":
        raster.unlink()
    elif raster_status == "corrupt":
        raster.write_bytes(b"damaged result")
    elif raster_status == "temporarily_unreadable":
        root = raster.parents[1]
        root.rename(root.with_name("unavailable"))
    else:
        row.artifact = None

    history = client.get("/api/binary-change-tasks/history")
    assert history.status_code == 200
    assert history.json()["data"]["items"][0]["status"] == "SUCCEEDED"
    status = client.get(RESULT_URL.removesuffix("/result"))
    assert status.json()["data"]["status"] == "SUCCEEDED"
    detail = client.get(RESULT_URL)
    assert detail.status_code == 200, detail.text
    saved = detail.json()["data"]
    assert saved["raster_status"] == raster_status
    assert saved["raster_message"]
    assert saved["task_id"] == TASK_ID
    assert saved["source"]["model"]["threshold"] == 0.5
    for field in ("changed_pixels", "changed_area_m2", "valid_area_m2", "change_ratio",
                  "preview_url", "raster_url", "report_url"):
        assert saved[field] is None
    report = client.get(f"{RESULT_URL}/report.pdf")
    assert report.status_code == 409
    assert report.json()["data"]["missing_items"] == [{"resource": "raster"}]
    assert report.json()["data"]["status"] == "SUCCEEDED"
    assert report.json()["data"]["error_code"] == "REPORT_ITEMS_MISSING"
    assert report.json()["data"]["raster_status"] == raster_status
    for suffix in ("/preview", "/raster"):
        response = client.get(f"{RESULT_URL}{suffix}")
        assert response.status_code == 409
        assert response.json()["data"]["error_code"] == "ARTIFACT_UNAVAILABLE"
        assert response.json()["data"]["raster_status"] == raster_status
        assert response.json()["message"] == saved["raster_message"]


@pytest.mark.parametrize("execution_status", ["QUEUED", "RUNNING", "FAILED"])
def test_saved_binary_result_remains_available_during_later_execution(binary_result, execution_status):
    client, row, job, raster = binary_result
    row.artifact["areas"] = {
        "changed_pixels": 2, "changed_area_m2": 20_000, "valid_area_m2": 50_000, "change_ratio": 0.4,
    }
    job.status = execution_status

    detail = client.get(RESULT_URL)
    assert detail.status_code == 200, detail.text
    saved = detail.json()["data"]
    assert saved["status"] == "SUCCEEDED"
    assert saved["finished_at"] == row.succeeded_at.isoformat()
    assert saved["failure"] is None
    assert saved["original_version_status"] == "MISSING"
    assert saved["changed_pixels"] == 2
    assert saved["change_ratio"] == 0.4
    assert saved["raster_status"] == "available"
    assert client.get(f"{RESULT_URL}/preview").headers["content-type"] == "image/png"
    assert client.get(f"{RESULT_URL}/raster").content == raster.read_bytes()


def test_binary_current_and_history_result_endpoints_check_owner_before_files(binary_result):
    client, _, _, _ = binary_result
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=8)
    for suffix in ("", "/preview", "/raster", "/report.pdf"):
        response = client.get(f"{RESULT_URL}{suffix}")
        assert response.status_code == 404
        assert response.json()["data"] == {"error_code": "NOT_FOUND"}
