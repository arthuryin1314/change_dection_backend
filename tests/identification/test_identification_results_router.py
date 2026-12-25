import asyncio
import hashlib
import io
import os
import threading
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile

import fiona
import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient
from pyproj import CRS, Transformer
from rasterio.crs import CRS as RasterioCRS
from rasterio.transform import array_bounds
from affine import Affine
from shapely.geometry import Point, shape

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from config.db_config import get_db
from crud.model import legacy as crud_ml_models
from crud.identification import results as crud_results
from crud.image import records as crud_images
from router.identification import results as identification_results
from services.identification import raster, results, vector_export
from schemas.identification.status import PROCESSING, SUCCEEDED
from services.identification.identity import ResultIdentity
from schemas.model.classification import inference_parameters
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import RasterGrid, write_classification_result
from utils.security.get_user_by_token import get_current_user
from utils.gis import classification_area
from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http


class FakeDatabase:
    def __init__(self):
        self.committed = False
        self.flushed = False
        self.rolled_back = False

    async def scalar(self, statement):
        return None

    async def flush(self):
        self.flushed = True

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


@pytest.fixture(autouse=True)
def available_area_guard(monkeypatch):
    monkeypatch.setattr(crud_results, "try_area_guard", AsyncMock(return_value=True))


def _make_client(db=None, current_user=None, *, app_handlers=False):
    database = db or FakeDatabase()
    user = current_user if current_user is not None else SimpleNamespace(id=7, is_admin=True)

    async def override_db():
        yield database

    app = FastAPI()
    app.include_router(identification_results.router)
    if app_handlers:
        register_exception_handlers(app)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app), database


def test_vector_export_internal_failure_keeps_saved_result_and_trace(tmp_path, monkeypatch, caplog):
    client, _ = _make_client(app_handlers=True)
    row = _stored_result(tmp_path)
    monkeypatch.setattr(crud_results, "get_succeeded_history_by_id", AsyncMock(return_value=row))
    monkeypatch.setattr(raster, "export_identification_vector", Mock(
        side_effect=OSError("private export directory unavailable"),
    ))

    response = client.get("/api/identification-results/result-1/vector?format=gpkg")

    assert response.status_code == 500
    assert response.json()["message"] == "系统暂时无法导出识别结果的矢量文件，请联系开发人员"
    assert response.json()["data"]["reason_code"] == "IDENTIFICATION_VECTOR_EXPORT_INTERNAL_ERROR"
    assert response.json()["data"]["status"] == SUCCEEDED
    assert response.json()["data"]["trace_id"] in caplog.text
    assert "private export directory" not in response.text


def test_vector_polygonization_runs_outside_the_web_process(tmp_path, monkeypatch):
    client, _ = _make_client()
    row = _stored_result(tmp_path)
    monkeypatch.setattr(crud_results, "get_succeeded_history_by_id", AsyncMock(return_value=row))
    monkeypatch.setattr(raster, "TemporaryDirectory", partial(TemporaryDirectory, dir=tmp_path))

    def reject_web_polygonization(*_args):
        raise AssertionError("carrying out polygonization in the Web process")

    monkeypatch.setattr(vector_export, "raster_polygons", reject_web_polygonization)
    response = client.get("/api/identification-results/result-1/vector?format=gpkg")

    assert response.status_code == 200, response.text
    assert not list(tmp_path.glob("identification-vector-*"))
    path = tmp_path / "download.gpkg"
    path.write_bytes(response.content)
    with fiona.open(path) as layer:
        assert {feature.properties["class_name"] for feature in layer} == {"其他／背景", "水系"}


def test_vector_reports_invalid_raster_and_cleans_up_download_directory(tmp_path, monkeypatch):
    client, _ = _make_client()
    row = _stored_result(tmp_path)
    Path(row.classes_path).write_bytes(b"unreadable raster")
    monkeypatch.setattr(crud_results, "get_succeeded_history_by_id", AsyncMock(return_value=row))
    monkeypatch.setattr(raster, "TemporaryDirectory", partial(TemporaryDirectory, dir=tmp_path))

    response = client.get("/api/identification-results/result-1/vector?format=gpkg")

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["data"]["error_code"] == "ARTIFACT_UNAVAILABLE"
    assert not list(tmp_path.glob("identification-vector-*"))


def test_saved_identification_failure_uses_plain_language_and_keeps_failure_code(tmp_path, monkeypatch):
    client, _ = _make_client(app_handlers=True)
    row = _stored_result(tmp_path)
    row.status = "FAILED"
    row.failure_detail = "TIMEOUT: legacy internal /private/container"
    job = SimpleNamespace(status="TIMEOUT", failure={"code": "TIMEOUT", "message": row.failure_detail})
    monkeypatch.setattr(crud_results, "get_result_by_id", AsyncMock(return_value=row))
    monkeypatch.setattr(results.crud_jobs, "get_classification_job", AsyncMock(return_value=job))

    response = client.get("/api/identification-results/result-1")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["failure"] == {"code": "TIMEOUT", "message": "地物识别超时，请稍后重新识别"}
    assert data["failure_detail"] == "地物识别超时，请稍后重新识别"
    assert "/private/" not in response.text


@pytest.mark.parametrize("stored_detail", ["PROCESSING_INTERRUPTED", "处理进程中断，可重新提交"])
def test_interrupted_classification_keeps_the_same_next_step_for_legacy_and_current_records(
    tmp_path, monkeypatch, stored_detail,
):
    client, _ = _make_client(app_handlers=True)
    row = _stored_result(tmp_path)
    row.status = "FAILED"
    row.failure_detail = stored_detail
    monkeypatch.setattr(crud_results, "get_result_by_id", AsyncMock(return_value=row))
    monkeypatch.setattr(results.crud_jobs, "get_classification_job", AsyncMock(return_value=None))

    response = client.get("/api/identification-results/result-1")

    assert response.status_code == 200
    assert response.json()["data"]["failure_detail"] == "地物识别已中断，可以重新提交识别任务"


class ExpiringCurrentUser:
    is_admin = True
    def __init__(self, db):
        self.db = db

    @property
    def id(self):
        if self.db.rolled_back:
            raise RuntimeError("current_user was accessed after rollback")
        return 7


@pytest.mark.parametrize("file_format, media_type", [
    ("gpkg", "application/geopackage+sqlite3"), ("shp", "application/zip"),
])
@pytest.mark.parametrize("crs, transform", [
    ("EPSG:4326", Affine(0.01, 0, 120, 0, -0.01, 32)),
    ("EPSG:2227", Affine(100, 0, 6550000, 0, -100, 1950000)),
    ("EPSG:4807", Affine(0.01, 0, 2, 0, -0.01, 50)),
])
def test_identification_vector_download_preserves_saved_pixels_and_crs(
    tmp_path, file_format, media_type, crs, transform,
):
    client, db = _make_client()
    result_id = "a" * 32
    classes = np.zeros((6, 8), dtype=np.uint8)
    classes[0, :2] = 1
    classes[1, 2] = 1
    classes[2, 4] = 4
    # The inner NoData cell touches the outside NoData cell at one corner.
    classes[3:, 5:] = [[5, 5, 5], [5, 0, 5], [5, 5, 0]]
    valid = (classes > 0).astype(np.uint8)
    valid[2, 0] = 1
    stored = write_classification_result(
        tmp_path, result_id, RasterGrid(8, 6, crs, transform), classes, valid,
    )
    source_paths = (stored.classes_path, stored.valid_mask_path)
    original_bytes = [path.read_bytes() for path in source_paths]
    lookup = AsyncMock(return_value=SimpleNamespace(
        classes_path=str(stored.classes_path), valid_mask_path=str(stored.valid_mask_path),
    ))
    with patch.object(crud_results, "get_succeeded_history_by_id", lookup):
        response = client.get(f"/api/identification-results/{result_id}/vector", params={"format": file_format})

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == media_type
    assert response.headers["content-disposition"].startswith("attachment;")
    suffix = "gpkg" if file_format == "gpkg" else "zip"
    assert f"identification-{result_id}.{suffix}" in response.headers["content-disposition"]
    lookup.assert_awaited_once_with(db, result_id, 7)
    assert [path.read_bytes() for path in source_paths] == original_bytes

    vector_path = tmp_path / "download.gpkg"
    if file_format == "gpkg":
        vector_path.write_bytes(response.content)
    else:
        with ZipFile(io.BytesIO(response.content)) as archive:
            assert {Path(name).suffix for name in archive.namelist()} == {".shp", ".shx", ".dbf", ".prj", ".cpg"}
            assert all(Path(name).name == name for name in archive.namelist())
            archive.extractall(tmp_path)
        vector_path, = tmp_path.glob("*.shp")
    source_crs = CRS.from_user_input(crs)
    to_lon_lat = Transformer.from_crs(source_crs, source_crs.geodetic_crs, always_xy=True)
    geod = source_crs.get_geod()
    # NTF (Paris) uses grads, where 200 grads is a half-turn.
    degrees_per_unit = 0.9 if crs == "EPSG:4807" else 1

    def cell_area(row, column):
        x, y = zip(*(transform @ corner for corner in (
            (column, row), (column + 1, row), (column + 1, row + 1), (column, row + 1),
        )))
        lon, lat = to_lon_lat.transform(x, y)
        return abs(geod.polygon_area_perimeter(
            np.asarray(lon) * degrees_per_unit, np.asarray(lat) * degrees_per_unit,
        )[0])

    with fiona.open(vector_path) as collection:
        assert CRS.from_wkt(collection.crs_wkt).equals(source_crs, ignore_axis_order=True)
        features = [(shape(feature.geometry), feature.properties) for feature in collection]
    assert len(features) == 5
    expected = {
        ((0, 0), (0, 1)): "水系", ((1, 2),): "水系", ((2, 0),): "其他／背景", ((2, 4),): "种植土地",
        ((3, 5), (3, 6), (3, 7), (4, 5), (4, 7), (5, 5), (5, 6)): "房屋建筑",
    }
    observed = {}
    for geometry, properties in features:
        assert geometry.is_valid
        covered = tuple((row, column) for row, column in np.ndindex(classes.shape)
                        if geometry.contains(Point(transform @ (column + 0.5, row + 0.5))))
        observed[covered] = properties["class_name"]
        assert properties["area_m2"] == pytest.approx(sum(cell_area(*cell) for cell in covered), rel=1e-6)
    assert observed == expected


def test_identification_vector_download_requires_own_saved_raster(tmp_path):
    client, _ = _make_client()
    result_id = "b" * 32
    url = f"/api/identification-results/{result_id}/vector?format=gpkg"

    with patch.object(crud_results, "get_succeeded_history_by_id", new=AsyncMock(return_value=None)):
        response = client.get(url)
    assert response.status_code == 404

    for classes_path in (None, str(tmp_path / "missing.tif")):
        old = SimpleNamespace(classes_path=classes_path, valid_mask_path=str(tmp_path / "valid.tif"),
                              crs="EPSG:4326", transform=[1, 0, 120, 0, -1, 32], raster_width=1, raster_height=1)
        with patch.object(crud_results, "get_succeeded_history_by_id", new=AsyncMock(return_value=old)):
            response = client.get(url)
        assert response.status_code == 409
        assert response.json()["detail"] == "找不到生成矢量文件所需的分类图或有效区域文件。请重新进行地物识别后再导出。"


def _sources(tmp_path):
    weight_path = tmp_path / "fixture.pth"
    weight_path.write_bytes(b"fake weight for source identity")
    image = SimpleNamespace(
        id=1,
        user_id=7,
        image_name="计算时影像",
        img_path=__file__,
        content_sha256="a" * 64,
        content_sha256_size=os.path.getsize(__file__),
        content_sha256_mtime_ns=os.stat(__file__).st_mtime_ns,
    )
    model = SimpleNamespace(
        id=11,
        user_id=7,
        model_name="计算时模型",
        model_type="semantic_segmentation",
        framework="PyTorch",
        weight_file_path=str(weight_path),
        weight_content_sha256="b" * 64,
        weight_content_sha256_size=weight_path.stat().st_size,
        weight_content_sha256_mtime_ns=weight_path.stat().st_mtime_ns,
    )
    return image, model


def _stored_result(tmp_path, *, status=SUCCEEDED, grid=None):
    grid = grid if grid is not None else RasterGrid(
        width=2,
        height=1,
        crs="EPSG:4326",
        transform=Affine(0.01, 0, 110, 0, -0.01, 30),
    )
    stored = write_classification_result(
        tmp_path,
        "result-1",
        grid,
        np.array([[0, 1]], dtype=np.uint8),
        np.array([[1, 1]], dtype=np.uint8),
    )
    return SimpleNamespace(
        id="result-1",
        user_id=7,
        source_image_id=1,
        source_model_id=11,
        source_snapshot={
            "image": {"id": 1, "name": "计算时影像"},
            "model": {"id": 11, "name": "计算时模型"},
        },
        identity_sha256="c" * 64,
        image_content_sha256="a" * 64,
        weight_content_sha256="b" * 64,
        inference_parameters={"tile_size": 512, "overlap": 128},
        classification_scheme_version="land-cover-6/v1",
        pipeline_version="deeplab-native/v1",
        grid_policy_version="native-v1",
        status=status,
        started_at=datetime(2026, 9, 6, tzinfo=timezone.utc),
        completed_at=datetime(2026, 9, 6, tzinfo=timezone.utc),
        lease_owner="worker",
        failure_detail=None,
        classes_path=str(stored.classes_path),
        valid_mask_path=str(stored.valid_mask_path),
        crs=grid.crs,
        transform=list(grid.transform)[:6],
        raster_width=grid.width,
        raster_height=grid.height,
        resolution=[abs(grid.transform.a), abs(grid.transform.e)],
        bounds=list(array_bounds(grid.height, grid.width, grid.transform)),
        class_area_m2=[1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
        area_status="SUCCEEDED",
        area_completed_at=datetime(2026, 9, 6, tzinfo=timezone.utc),
        area_failure_detail=None,
    )


def test_resolve_returns_complete_identity_match_without_writing_database(tmp_path):
    client, db = _make_client()
    image, model = _sources(tmp_path)
    row = _stored_result(tmp_path)
    lookup = AsyncMock(return_value=row)

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=image),
    ), patch.object(
        crud_ml_models,
        "get_ml_model_by_id",
        new=AsyncMock(return_value=model),
    ), patch.object(
        crud_results,
        "get_result_by_identity",
        new=lookup,
    ):
        response = client.get(
            "/api/identification-results/resolve",
            params={"image_id": 1, "model_id": 11},
        )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "SUCCEEDED"
    assert data["result"]["result_id"] == "result-1"
    assert data["result"]["class_area_m2"] == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    assert db.flushed is False
    assert db.committed is False


@pytest.mark.parametrize(
    ("other_source", "detail"), [
        ("image", "未找到所选影像，请刷新影像列表后重新选择"),
        ("model", "未找到所选模型，请重新选择模型"),
    ],
)
def test_resolve_hides_sources_owned_by_another_user(tmp_path, other_source, detail):
    client, db = _make_client(current_user=SimpleNamespace(id=8, is_admin=True))
    image, model = _sources(tmp_path)
    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=None if other_source == "image" else image),
    ) as get_image, patch.object(
        crud_ml_models,
        "get_ml_model_by_id",
        new=AsyncMock(return_value=None if other_source == "model" else model),
    ) as get_model:
        response = client.get("/api/identification-results/resolve", params={"image_id": 1, "model_id": 11})

    assert response.status_code == 404
    assert response.json()["detail"] == detail
    get_image.assert_awaited_once_with(db, 1, 8)
    if other_source == "model":
        get_model.assert_awaited_once_with(db, 11, 8)
    assert not db.committed


def test_history_lists_saved_results_and_reads_detail_without_writing(tmp_path):
    client, db = _make_client()
    row = _stored_result(tmp_path)

    with patch.object(
        crud_results,
        "list_succeeded_history",
        new=AsyncMock(return_value=([row], 1)),
        create=True,
    ), patch.object(
        crud_results,
        "get_succeeded_history_by_id",
        new=AsyncMock(return_value=row),
        create=True,
    ):
        listing = client.get("/api/identification-results/history")
        detail = client.get("/api/identification-results/history/result-1")

    assert listing.status_code == 200
    assert listing.json()["data"] == {
        "items": [{
            "result_id": "result-1",
            "model_available": True,
            "source": row.source_snapshot,
            "completed_at": "2026-09-06T00:00:00+00:00",
            "area_status": "SUCCEEDED",
        }],
        "total": 1,
        "page": 1,
        "page_size": 20,
    }
    assert detail.status_code == 200
    assert detail.json()["data"]["source"] == row.source_snapshot
    assert detail.json()["data"]["render_status"] == "AVAILABLE"
    assert db.committed is False
    assert db.flushed is False


def test_history_with_removed_model_keeps_saved_result_and_cannot_rerun(tmp_path):
    from services.inference import queue
    from services.identification import submissions
    from utils.web.exception_handler import register_exception_handlers

    client, db = _make_client()
    register_exception_handlers(client.app)
    row = _stored_result(tmp_path)
    row.source_model_id = None
    image, _ = _sources(tmp_path)
    image.boundary_files = []
    with patch.object(crud_results, "list_succeeded_history", new=AsyncMock(return_value=([row], 1))), patch.object(
        crud_results, "get_succeeded_history_by_id", new=AsyncMock(return_value=row),
    ), patch.object(
        crud_images, "get_image_by_id", new=AsyncMock(return_value=image),
    ), patch.object(
        queue, "get_user_by_id", new=AsyncMock(return_value=SimpleNamespace(id=7)),
    ), patch.object(
        submissions, "get_model_and_version", new=AsyncMock(return_value=(None, None)),
    ), patch.object(
        queue, "get_model_and_version", new=AsyncMock(return_value=(None, None)),
    ):
        listing = client.get("/api/identification-results/history").json()["data"]
        detail = client.get("/api/identification-results/history/result-1").json()["data"]
        retry = client.post("/api/identification-results", json={"image_id": 1, "model_id": 11})
    assert listing["items"][0]["model_available"] is False
    assert detail["model_available"] is False
    assert detail["source"] == row.source_snapshot
    assert detail["class_area_m2"] == [1, 2, 3, 4, 5, 6]
    assert detail["render_status"] == "AVAILABLE"
    assert retry.status_code == 404
    assert retry.json()["message"] == "未找到所选模型，请重新选择模型"
    assert db.committed is False


@pytest.mark.parametrize("file_attr", ["classes_path", "valid_mask_path"])
@pytest.mark.parametrize("damage", ["removed", "corrupt"])
def test_history_detail_preserves_statistics_when_saved_rasters_cannot_render(tmp_path, file_attr, damage):
    client, db = _make_client()
    row = _stored_result(tmp_path)
    path = Path(getattr(row, file_attr))
    if damage == "removed":
        path.unlink()
    else:
        path.write_bytes(b"invalid GeoTIFF")

    with patch.object(
        crud_results,
        "get_succeeded_history_by_id",
        new=AsyncMock(return_value=row),
        create=True,
    ):
        response = client.get("/api/identification-results/history/result-1")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["render_status"] == "MISSING"
    assert data["artifact_check"]["missing"] == [path.name]
    assert data["render_grid"] is None
    assert data["class_area_m2"] == row.class_area_m2
    assert str(path) not in response.text
    assert db.committed is False


def test_resolve_missing_identity_does_not_write(tmp_path):
    client, db = _make_client()
    image, model = _sources(tmp_path)

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=image),
    ), patch.object(
        crud_ml_models,
        "get_ml_model_by_id",
        new=AsyncMock(return_value=model),
    ), patch.object(
        crud_results,
        "get_result_by_identity",
        new=AsyncMock(return_value=None),
    ), patch.object(
        crud_results,
        "get_latest_by_sources",
        new=AsyncMock(return_value=None),
    ):
        response = client.get(
            "/api/identification-results/resolve",
            params={"image_id": 1, "model_id": 11},
        )

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "MISSING"}
    assert db.flushed is False
    assert db.committed is False


def test_resolve_snapshots_current_user_before_releasing_read_transaction(tmp_path):
    db = FakeDatabase()
    client, _ = _make_client(db, ExpiringCurrentUser(db))
    image, model = _sources(tmp_path)

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=image),
    ), patch.object(
        crud_ml_models,
        "get_ml_model_by_id",
        new=AsyncMock(return_value=model),
    ), patch.object(
        crud_results,
        "get_result_by_identity",
        new=AsyncMock(return_value=None),
    ), patch.object(
        crud_results,
        "get_latest_by_sources",
        new=AsyncMock(return_value=None),
    ):
        response = client.get(
            "/api/identification-results/resolve",
            params={"image_id": 1, "model_id": 11},
        )

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "MISSING"}


def test_area_request_computes_saved_grid_and_commits_complete_summary(tmp_path):
    db = FakeDatabase()
    client, _ = _make_client(db, ExpiringCurrentUser(db))
    row = _stored_result(tmp_path)
    row.area_status = "NOT_COMPUTED"
    row.class_area_m2 = None
    saved = AsyncMock(return_value=True)

    with patch.object(
        crud_results,
        "get_result_by_id",
        new=AsyncMock(return_value=row),
    ), patch.object(
        crud_results,
        "mark_area_succeeded",
        new=saved,
    ):
        response = client.post(
            "/api/identification-results/result-1/areas",
            params={"identity_sha256": "c" * 64},
        )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["result_id"] == "result-1"
    assert data["identity_sha256"] == "c" * 64
    assert data["area_status"] == "SUCCEEDED"
    assert data["class_area_m2"] == pytest.approx(
        [1069626.783188343, 1069626.783188343, 0, 0, 0, 0]
    )
    assert db.rolled_back is True
    assert db.committed is True
    assert saved.await_args.kwargs["lease_owner"] == "worker"
    assert saved.await_args.kwargs["completed_at"] == row.completed_at


def test_area_requests_serialize_large_raster_scans(tmp_path):
    rows = {
        "before": _stored_result(tmp_path / "before"),
        "after": _stored_result(tmp_path / "after"),
    }
    for row in rows.values():
        row.id = row.id + row.id
        row.area_status = "NOT_COMPUTED"
        row.class_area_m2 = None

    active = 0
    peak = 0

    async def lookup(db, result_id, user_id):
        return rows[result_id]

    async def save(*args, **kwargs):
        return True

    def scan(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        import time

        time.sleep(0.02)
        active -= 1
        return [1, 2, 3, 4, 5, 6]

    async def run():
        original_semaphore = raster._area_scan_slots
        raster._area_scan_slots = asyncio.Semaphore(1)
        with patch.object(
            crud_results,
            "get_result_by_id",
            new=lookup,
        ), patch.object(
            crud_results,
            "mark_area_succeeded",
            new=save,
        ), patch.object(
            raster,
            "summarize_classification_area_m2",
            new=scan,
        ):
            try:
                await asyncio.gather(
                    identification_results.calculate_identification_result_areas(
                        "before", "c" * 64, FakeDatabase(), SimpleNamespace(id=7)
                    ),
                    identification_results.calculate_identification_result_areas(
                        "after", "c" * 64, FakeDatabase(), SimpleNamespace(id=7)
                    ),
                )
            finally:
                raster._area_scan_slots = original_semaphore

    asyncio.run(run())
    assert peak == 1


def test_area_request_rejects_result_replaced_during_scan(tmp_path):
    client, db = _make_client()
    row = _stored_result(tmp_path)
    row.area_status = "NOT_COMPUTED"
    row.class_area_m2 = None

    with patch.object(
        crud_results,
        "get_result_by_id",
        new=AsyncMock(return_value=row),
    ), patch.object(
        crud_results,
        "mark_area_succeeded",
        new=AsyncMock(return_value=False),
    ):
        response = client.post(
            "/api/identification-results/result-1/areas",
            params={"identity_sha256": "c" * 64},
        )

    assert response.status_code == 409
    assert db.committed is False


def test_get_returns_persisted_spatial_contract_and_hides_other_users(tmp_path):
    client, _ = _make_client()
    row = _stored_result(tmp_path)
    lookup = AsyncMock(side_effect=[row, None])

    with patch.object(
        crud_results,
        "get_result_by_id",
        new=lookup,
    ):
        response = client.get("/api/identification-results/result-1")
        missing = client.get("/api/identification-results/other-user-result")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["grid"] == {
        "crs": "EPSG:4326",
        "transform": [0.01, 0, 110, 0, -0.01, 30],
        "width": 2,
        "height": 1,
        "resolution": [0.01, 0.01],
        "bounds": [110, 29.99, 110.02, 30],
    }
    assert data["classes"] == [
        {"id": 0, "name": "其他／背景"},
        {"id": 1, "name": "水系"},
        {"id": 2, "name": "林地"},
        {"id": 3, "name": "道路"},
        {"id": 4, "name": "种植土地"},
        {"id": 5, "name": "房屋建筑"},
    ]
    assert missing.status_code == 404


def test_get_reports_an_unverified_legacy_grid_without_rewriting_result(tmp_path):
    client, db = _make_client()
    row = _stored_result(tmp_path)
    row.classes_path = None
    row.crs = None

    with patch.object(crud_results, "get_result_by_id", new=AsyncMock(return_value=row)):
        response = client.get("/api/identification-results/result-1")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "SUCCEEDED"
    assert data["artifact_check"] == {"status": "UNVERIFIED", "missing": []}
    assert data["grid"]["crs"] is None
    assert not db.committed


def test_get_keeps_saved_classification_available_when_the_file_is_busy(tmp_path, monkeypatch):
    from utils.gis.classification_result_lock import classification_result_lock

    client, db = _make_client(app_handlers=True)
    row = _stored_result(tmp_path)
    monkeypatch.setattr(crud_results, "get_result_by_id", AsyncMock(return_value=row))
    with classification_result_lock(Path(row.classes_path).parent):
        response = client.get("/api/identification-results/result-1")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "SUCCEEDED"
    assert data["artifact_check"] == {"status": "BUSY", "missing": []}
    assert data["class_area_m2"] == row.class_area_m2
    assert not db.committed
    assert client.get("/api/identification-results/result-1").json()["data"]["status"] == "SUCCEEDED"


def test_render_preserves_query_validation_order_before_result_lookup():
    client, _ = _make_client()
    register_exception_handlers(client.app)
    url = "/api/identification-results/missing/render"
    requested = {"bbox": "invalid", "width": 0, "height": 0, "classes": [6]}

    with patch.object(crud_results, "get_result_by_id", new=AsyncMock(return_value=None)):
        invalid_size = client.get(url, params=requested)
        invalid_class = client.get(url, params={**requested, "width": 2, "height": 1})
        missing_result = client.get(url, params={**requested, "width": 2, "height": 1, "classes": [1]})

    assert invalid_size.status_code == 422
    assert invalid_size.json()["data"]["field"] == "width"
    assert invalid_class.status_code == 422
    assert invalid_class.json()["data"]["field"] == "classes"
    assert missing_result.status_code == 404
    assert missing_result.json()["message"] == "未找到这条识别结果，请到“识别历史”核对"


def test_render_defaults_to_1_through_5_but_explicit_zero_renders_background(tmp_path):
    client, _ = _make_client()
    row = _stored_result(tmp_path)

    with patch.object(
        crud_results,
        "get_result_by_id",
        new=AsyncMock(return_value=row),
    ):
        default = client.get(
            "/api/identification-results/result-1/render",
            params={"bbox": "110,29.99,110.02,30", "width": 2, "height": 1, "srs": "EPSG:4326"},
        )
        background = client.get(
            "/api/identification-results/result-1/render",
            params=[
                ("bbox", "110,29.99,110.02,30"),
                ("width", "2"),
                ("height", "1"),
                ("srs", "EPSG:4326"),
                ("classes", "0"),
            ],
        )

    assert default.status_code == 200
    assert background.status_code == 200
    default_alpha = [pixel[3] for pixel in Image.open(io.BytesIO(default.content)).convert("RGBA").getdata()]
    background_alpha = [pixel[3] for pixel in Image.open(io.BytesIO(background.content)).convert("RGBA").getdata()]
    assert default_alpha == [0, 180]
    assert background_alpha == [180, 0]


def test_render_rejects_failed_or_unready_result(tmp_path):
    client, _ = _make_client()
    row = _stored_result(tmp_path, status=PROCESSING)

    with patch.object(
        crud_results,
        "get_result_by_id",
        new=AsyncMock(return_value=row),
    ):
        response = client.get(
            "/api/identification-results/result-1/render",
            params={"bbox": "110,29.99,110.02,30", "width": 2, "height": 1},
        )

    assert response.status_code == 409

def _hold_vector_export_in_worker(classes_path, valid_mask_path, directory, file_format):
    with classification_raster_read_lock(classes_path, valid_mask_path):
        signal = classes_path.parent / "export_started"
        release = signal.with_name("export_release")
        pending_signal = signal.with_suffix(".tmp")
        pending_signal.write_text(str(os.getpid()), encoding="utf-8")
        pending_signal.replace(signal)
        deadline = monotonic() + 10
        while not release.exists():
            assert monotonic() < deadline, "vector export was not released"
            sleep(0.01)
        return vector_export._export_identification_vector(classes_path, valid_mask_path, directory, file_format)


def test_existing_maps_render_while_area_and_vector_export_keep_reading(tmp_path):
    rows = {period: _stored_result(tmp_path / period) for period in ("before", "after")}
    for period, row in rows.items():
        row.id = period
        row.area_status = "NOT_COMPUTED"
        row.class_area_m2 = None
    area_reading = threading.Event()
    release = threading.Event()
    export_signal = Path(rows["before"].classes_path).parent / "export_started"
    export_release = export_signal.with_name("export_release")
    original_scan = classification_area._summarize_classification_area_m2_unlocked

    def hold_area_scan(*args, **kwargs):
        area_reading.set()
        assert release.wait(10), "area scan was not released"
        return original_scan(*args, **kwargs)

    async def wait_for_export():
        while not export_signal.exists():
            await asyncio.sleep(0.01)
        assert int(export_signal.read_text(encoding="utf-8")) != os.getpid()

    async def lookup(db, result_id, user_id):
        return rows[result_id]

    async def save(db, **kwargs):
        row = rows[kwargs["result_id"]]
        row.area_status = SUCCEEDED
        row.class_area_m2 = kwargs["class_area_m2"]
        row.area_completed_at = kwargs["area_completed_at"]
        return True

    async def run():
        client, _ = _make_client()
        with patch.object(
            crud_results, "get_result_by_id", new=lookup,
        ), patch.object(
            crud_results, "get_succeeded_history_by_id", new=lookup,
        ), patch.object(
            crud_results, "mark_area_succeeded", new=save,
        ), patch.object(
            classification_area, "_summarize_classification_area_m2_unlocked", new=hold_area_scan,
        ), patch.object(vector_export, "_export_identification_vector", new=_hold_vector_export_in_worker):
            async with AsyncClient(transport=ASGITransport(app=client.app, raise_app_exceptions=False), base_url="http://test") as http:
                params = {"bbox": "110,29.99,110.02,30", "width": 2, "height": 1, "classes": [0, 1]}
                area = asyncio.create_task(http.post("/api/identification-results/before/areas", params={"identity_sha256": "c" * 64}))
                export = asyncio.create_task(http.get("/api/identification-results/before/vector?format=gpkg"))
                try:
                    assert await asyncio.to_thread(area_reading.wait, 2)
                    await asyncio.wait_for(wait_for_export(), timeout=6)
                    before, after = await asyncio.wait_for(asyncio.gather(
                        http.get("/api/identification-results/before/render", params=params),
                        http.get("/api/identification-results/after/render", params=params),
                    ), timeout=2)
                    assert [before.status_code, after.status_code] == [200, 200]
                    for response in (before, after):
                        assert np.asarray(Image.open(io.BytesIO(response.content)))[:, :, 3].any()
                    assert not area.done() and not export.done()
                    release.set()
                    export_release.touch()
                    assert (await area).status_code == 200
                    assert (await export).status_code == 200
                    history = await http.get("/api/identification-results/before/render", params=params)
                    assert history.status_code == 200
                    cached_area = await http.post("/api/identification-results/before/areas", params={"identity_sha256": "c" * 64})
                    assert cached_area.status_code == 200
                    reused = await http.get("/api/identification-results/before/render", params=params)
                    assert reused.content == history.content == before.content
                finally:
                    release.set()
                    export_release.touch()
                    await asyncio.gather(area, export)

    asyncio.run(run())


@pytest.mark.parametrize("busy_step", ["is_stored_classification_reusable", "render_classification_png"])
def test_render_maps_busy_file_lock_to_retryable_409(tmp_path, busy_step):
    client, _ = _make_client(app_handlers=True)
    row = _stored_result(tmp_path)
    with patch.object(crud_results, "get_result_by_id", new=AsyncMock(return_value=row)), patch.object(
        raster, busy_step, side_effect=TimeoutError("等待识别结果文件锁超时"),
    ):
        response = client.get("/api/identification-results/result-1/render", params={"bbox": "110,29.99,110.02,30", "width": 2, "height": 1})
    assert response.status_code == 409
    assert response.json()["data"] == {
        "error_code": "RESOURCE_BUSY", "status": "SUCCEEDED", "retryable": True,
        "auto_retry": False, "actions": ["retry"],
    }
    assert "分类图" in response.json()["message"]
    assert response.json()["message"] == "分类图已保存，暂时无法在地图上显示。请稍后重新加载分类图，无需重新识别"


def test_resolve_unavailable_result_does_not_invalidate_or_write(tmp_path):
    client, db = _make_client()
    image, model = _sources(tmp_path)
    row = _stored_result(tmp_path)
    Path(row.valid_mask_path).unlink()

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=image),
    ), patch.object(
        crud_ml_models,
        "get_ml_model_by_id",
        new=AsyncMock(return_value=model),
    ), patch.object(
        crud_results,
        "get_result_by_identity",
        new=AsyncMock(return_value=row),
    ):
        response = client.get(
            "/api/identification-results/resolve",
            params={"image_id": 1, "model_id": 11},
        )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "UNAVAILABLE"
    assert data["artifact_check"] == {"status": "MISSING", "missing": ["valid_mask.tif"]}
    assert data["result"]["class_area_m2"] == row.class_area_m2
    assert db.flushed is False
    assert db.committed is False


def test_area_failure_is_persisted_without_invalidating_classification(tmp_path):
    client, db = _make_client(app_handlers=True)
    row = _stored_result(tmp_path)
    row.area_status = "NOT_COMPUTED"
    row.class_area_m2 = None
    save_failure = AsyncMock(return_value=True)

    with patch.object(
        crud_results,
        "get_result_by_id",
        new=AsyncMock(return_value=row),
    ), patch.object(
        raster,
        "summarize_classification_area_m2",
        side_effect=ValueError("有效掩膜损坏"),
    ), patch.object(
        crud_results,
        "mark_area_failed",
        new=save_failure,
    ):
        response = client.post(
            "/api/identification-results/result-1/areas",
            params={"identity_sha256": "c" * 64},
        )

    assert response.status_code == 500
    assert response.json()["data"]["area_status"] == "FAILED"
    assert response.json()["data"]["status"] == "SUCCEEDED"
    assert db.rolled_back is True
    assert db.committed is True
    assert save_failure.await_args.kwargs["lease_owner"] == "worker"
    assert save_failure.await_args.kwargs["completed_at"] == row.completed_at
    assert row.status == SUCCEEDED


@pytest.mark.parametrize("is_admin", [False, True])
def test_area_file_error_and_saved_history_keep_diagnostics_in_logs(tmp_path, is_admin, caplog):
    client, _ = _make_client(current_user=SimpleNamespace(id=7, is_admin=is_admin), app_handlers=True)
    row = _stored_result(tmp_path)
    row.area_status, row.class_area_m2 = "NOT_COMPUTED", None
    Path(row.classes_path).unlink()

    async def save_failure(db, **fields):
        row.area_status = "FAILED"
        row.area_failure_detail = fields["detail"]
        row.area_completed_at = fields["area_completed_at"]
        return True

    with patch.object(crud_results, "get_result_by_id", new=AsyncMock(return_value=row)), patch.object(
        crud_results, "mark_area_failed", new=save_failure,
    ), patch.object(crud_results, "get_succeeded_history_by_id", new=AsyncMock(return_value=row)):
        failed = client.post("/api/identification-results/result-1/areas", params={"identity_sha256": "c" * 64})
        history = client.get("/api/identification-results/history/result-1")

    assert failed.status_code == 500
    assert history.status_code == 200
    assert row.area_status == "FAILED"
    assert "classes.tif" in row.area_failure_detail
    assert failed.json()["message"] == "分类图已保存，面积统计失败。无需重新识别，请联系开发人员"
    assert failed.json()["data"]["error_code"] == "INTERNAL_ERROR"
    assert failed.json()["data"]["reason_code"] == "CLASSIFICATION_AREA_INTERNAL_ERROR"
    assert failed.json()["data"]["trace_id"] in caplog.text
    assert "classes.tif" in caplog.text
    assert history.json()["data"]["area_failure_detail"] == "分类图已保存，面积统计失败。无需重新识别，请联系开发人员"
    assert "classes.tif" not in failed.text
    assert str(row.classes_path) not in history.text
    assert history.json()["data"]["status"] == "SUCCEEDED"


@pytest.mark.parametrize("is_admin", [False, True])
def test_area_timeout_exposes_only_public_retry_reason(tmp_path, is_admin):
    client, _ = _make_client(current_user=SimpleNamespace(id=7, is_admin=is_admin), app_handlers=True)
    row = _stored_result(tmp_path)
    row.area_status, row.class_area_m2 = "NOT_COMPUTED", None
    diagnostic = f"等待结果锁超时: {row.classes_path}"
    with patch.object(crud_results, "get_result_by_id", new=AsyncMock(return_value=row)), patch.object(
        raster, "summarize_classification_area_m2", side_effect=TimeoutError(diagnostic),
    ):
        response = client.post("/api/identification-results/result-1/areas", params={"identity_sha256": "c" * 64})
    assert response.status_code == 409
    assert response.json()["data"]["error_code"] == "RESOURCE_BUSY"
    assert response.json()["data"]["auto_retry"] is False
    assert "classes.tif" not in response.text


def test_area_request_rejects_stale_identity_before_scanning(tmp_path):
    client, db = _make_client()
    row = _stored_result(tmp_path)
    row.area_status = "NOT_COMPUTED"
    row.class_area_m2 = None

    with patch.object(
        crud_results,
        "get_result_by_id",
        new=AsyncMock(return_value=row),
    ), patch.object(
        raster,
        "summarize_classification_area_m2",
    ) as summarize:
        response = client.post(
            "/api/identification-results/result-1/areas",
            params={"identity_sha256": "d" * 64},
        )

    assert response.status_code == 409
    assert db.rolled_back is False
    summarize.assert_not_called()


def test_resolve_recomputes_changed_source_hash_without_persisting_cache(tmp_path):
    client, db = _make_client()
    image, model = _sources(tmp_path)
    changed_source = tmp_path / "changed-source.tif"
    changed_source.write_bytes(b"changed-image-content")
    image.img_path = str(changed_source)
    image.content_sha256_size = 0
    lookup = AsyncMock(return_value=None)

    expected_identity = ResultIdentity(
        user_id=7,
        image_content_sha256=hashlib.sha256(b"changed-image-content").hexdigest(),
        weight_content_sha256="b" * 64,
        inference_parameters=inference_parameters(),
    ).sha256()

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=image),
    ), patch.object(
        crud_ml_models,
        "get_ml_model_by_id",
        new=AsyncMock(return_value=model),
    ), patch.object(
        crud_results,
        "get_result_by_identity",
        new=lookup,
    ), patch.object(
        crud_results,
        "get_latest_by_sources",
        new=AsyncMock(return_value=None),
    ):
        response = client.get(
            "/api/identification-results/resolve",
            params={"image_id": 1, "model_id": 11},
        )

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "MISSING"}
    lookup.assert_awaited_once_with(db, 7, expected_identity, image_id=1)
    assert db.flushed is False
    assert db.committed is False


@pytest.mark.parametrize(
    ("status", "failure_detail", "expected"),
    (
        (PROCESSING, None, {"status": PROCESSING}),
        ("FAILED", "模型推理失败", {"status": "FAILED", "failure_detail": "系统无法正常运行模型，请联系开发人员"}),
    ),
)
def test_resolve_exposes_matching_unready_status_without_writing(
    tmp_path,
    status,
    failure_detail,
    expected,
):
    client, db = _make_client()
    image, model = _sources(tmp_path)
    row = _stored_result(tmp_path, status=status)
    row.failure_detail = failure_detail

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=image),
    ), patch.object(
        crud_ml_models,
        "get_ml_model_by_id",
        new=AsyncMock(return_value=model),
    ), patch.object(
        crud_results,
        "get_result_by_identity",
        new=AsyncMock(return_value=row),
    ):
        response = client.get(
            "/api/identification-results/resolve",
            params={"image_id": 1, "model_id": 11},
        )

    assert response.status_code == 200
    assert response.json()["data"] == expected
    assert db.flushed is False
    assert db.committed is False


def test_change_resolver_distinguishes_previous_source_version(tmp_path):
    image, model = _sources(tmp_path)
    db = FakeDatabase()
    old = SimpleNamespace(id="old-version")

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=image),
    ), patch.object(
        crud_ml_models,
        "get_ml_model_by_id",
        new=AsyncMock(return_value=model),
    ), patch.object(
        crud_results,
        "get_result_by_identity",
        new=AsyncMock(return_value=None),
    ), patch.object(
        crud_results,
        "get_latest_by_sources",
        new=AsyncMock(return_value=old),
    ):
        resolution = asyncio.run(
            results.resolve_identification_for_change(
                db,
                user_id=7,
                image_id=1,
                model_id=11,
            )
        )

    assert resolution.status == "MISSING"
    assert resolution.reason == "VERSION_MISMATCH"


def test_resolve_reports_busy_result_without_suggesting_a_new_submission(tmp_path):
    from services.identification.artifacts import ArtifactCheck

    client, _ = _make_client(app_handlers=True)
    row = _stored_result(tmp_path)
    with patch.object(
        results,
        "resolve_identification_for_change",
        new=AsyncMock(return_value=results.IdentificationResolution(
            "UNAVAILABLE", row, artifact_check=ArtifactCheck("BUSY"),
        )),
    ):
        response = client.get(
            "/api/identification-results/resolve",
            params={"image_id": 1, "model_id": 11},
        )

    assert response.status_code == 200
    assert response.json()["data"]["artifact_check"] == {"status": "BUSY", "missing": []}


@pytest.mark.parametrize("crs,transform", [
    ("EPSG:4528", Affine(0.8, 0, 40558753.6, 0, -0.8, 3571463.2)),
    (RasterioCRS.from_epsg(4528).to_wkt(), Affine(0.8, 0, 40558753.6, 0, -0.8, 3571463.2)),
    ("EPSG:4326", Affine(0.01, 0, 110, 0, -0.01, 30)),
])
def test_history_render_grid_produces_reprojected_classification_png(tmp_path, crs, transform):
    client, db = _make_client()
    row = _stored_result(tmp_path, grid=RasterGrid(width=2, height=1, crs=crs, transform=transform))
    with patch.object(crud_results, "get_succeeded_history_by_id", new=AsyncMock(return_value=row)), patch.object(
        crud_results, "get_result_by_id", new=AsyncMock(return_value=row),
    ):
        detail = client.get("/api/identification-results/history/result-1")
        assert detail.status_code == 200
        data = detail.json()["data"]
        assert data["grid"]["crs"] == crs
        grid = data["render_grid"]
        assert grid["crs"] == "EPSG:3857"
        left, bottom, right, top = grid["bounds"]
        assert 12_000_000 < left < right < 14_000_000
        assert 3_000_000 < bottom < top < 4_500_000
        image = client.get("/api/identification-results/result-1/render", params={
            "bbox": ",".join(map(str, grid["bounds"])), "srs": grid["crs"],
            "width": 200, "height": 100, "classes": [0, 1],
        })
    assert image.status_code == 200
    pixels = np.array(Image.open(io.BytesIO(image.content)).convert("RGBA"))
    opaque = pixels[pixels[:, :, 3] > 0]
    assert {tuple(pixel) for pixel in opaque} == {(0, 0, 0, 180), (0, 0, 255, 180)}
    assert not db.committed


@pytest.mark.parametrize("crs,bounds", [
    ("EPSG:NOT_REAL", [110, 29, 111, 30]),
    (None, [110, 29, 111, 30]),
    ("EPSG:4326", [110, 95, 111, 96]),
    ("EPSG:4326", None),
])
def test_history_projection_failure_keeps_other_detail_readable(tmp_path, crs, bounds):
    client, db = _make_client()
    row = _stored_result(tmp_path)
    row.crs = crs
    row.bounds = bounds
    with patch.object(crud_results, "get_succeeded_history_by_id", new=AsyncMock(return_value=row)):
        response = client.get("/api/identification-results/history/result-1")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == SUCCEEDED
    assert data["class_area_m2"] == row.class_area_m2
    assert data["render_grid"] is None
    assert data["render_error"] == "系统无法根据已保存的定位信息显示分类图，请联系开发人员。"
    assert not db.committed


@pytest.mark.parametrize("crs,expected", [
    ("EPSG:4326", "EPSG:4326 · WGS 84"),
    (RasterioCRS.from_epsg(4528).to_wkt(), "EPSG:4528 · CGCS2000 / 3-degree Gauss-Kruger zone 40"),
    ('LOCAL_CS["Local survey grid",UNIT["metre",1],AXIS["Easting",EAST],AXIS["Northing",NORTH]]', "Local survey grid"),
    ("invalid projection", "无法识别的坐标系"),
    (None, "未记录"),
])
def test_history_shows_crs_label_and_preserves_original_definition(tmp_path, crs, expected):
    client, _ = _make_client()
    row = _stored_result(tmp_path)
    row.crs = crs
    with patch.object(crud_results, "get_succeeded_history_by_id", new=AsyncMock(return_value=row)):
        response = client.get("/api/identification-results/history/result-1")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["crs_label"] == expected
    assert data["grid"]["crs"] == crs
