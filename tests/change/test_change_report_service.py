import asyncio
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import os
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
from contextlib import contextmanager
import json
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://user:pass@localhost/test')

import fiona
import httpx
import numpy as np
import pytest
import rasterio
from affine import Affine
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader
from shapely.geometry import box, shape

from config.db_config import get_db
from router.change import routes as change_results
from services.change import report as change_report
from services.change.artifacts import VERIFICATION_VERSION, write_change_artifacts
from services.change.downloads import zip_source
from services.change.errors import ChangeResultError
from services.change.transition_matrix import compute_transition_matrix_m2
from services.exports import legacy_pdf
from utils.report.pdf import format_crs_label, format_report_datetime
from utils.report.thumbnail_cache import ThumbnailCache, cache_scope
from utils.gis.classification_area import summarize_classification_area_m2
from utils.gis.classification_storage import RasterGrid, write_classification_result
from utils.web.exception_handler import register_exception_handlers
from utils.security.get_user_by_token import get_current_user
from services.change.vector_export import export_classification_change_vector
from utils.gis.classification_storage import saved_raster_grid


pytestmark = pytest.mark.http


@pytest.fixture
def report_case(tmp_path, monkeypatch):
    now = datetime(2026, 9, 20, tzinfo=timezone.utc)
    records, images, snapshots = {}, {}, {}
    grid = RasterGrid(40, 20, 'EPSG:3857', Affine(2, 0, 0, 0, -2, 40))
    for index, period in enumerate(('before', 'after'), 1):
        original = tmp_path / f'{period}.tif'
        with rasterio.open(original, 'w', driver='GTiff', width=40, height=20,
                           count=3, dtype='uint16', crs=grid.crs, transform=grid.transform) as ds:
            ds.write(np.arange(2400, dtype=np.uint16).reshape(3, 20, 40))
        stored = write_classification_result(tmp_path, period, grid,
                                            np.ones((20, 40), dtype=np.uint8),
                                            np.ones((20, 40), dtype=np.uint8))
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        records[period] = SimpleNamespace(
            id=period, user_id=7, status='SUCCEEDED', identity_sha256=str(index)*64,
            image_content_sha256=digest, weight_content_sha256='a'*64,
            completed_at=now, classes_path=str(stored.classes_path),
            valid_mask_path=str(stored.valid_mask_path), crs=grid.crs,
            transform=list(grid.transform)[:6], raster_width=40, raster_height=20,
            area_status='SUCCEEDED', class_area_m2=[0, 3200, 0, 0, 0, 0],
        )
        images[index] = SimpleNamespace(
            img_path=str(original), image_name=f'{period} catalog image',
            capture_date=now.date(), resolution=2.0 + index, satellite=f'SAT-{index}',
            resolution_x=None, resolution_y=None,
        )
        snapshots[period] = dict(
            result_id=period, identity_sha256=str(index)*64, source_image_id=index,
            image_content_sha256=digest, weight_content_sha256='a'*64,
            completed_at=now.isoformat(), classification_scheme_version='land-cover-6/v1',
            area_status='SUCCEEDED', class_area_m2=[0, 3200, 0, 0, 0, 0],
            source={'image': {'id': index, 'name': 'image<font>&test',
                              'crs': grid.crs, 'width': 40, 'height': 20},
                    'model': {'name': 'model', 'version': '2.1.0'}},
        )
    row = SimpleNamespace(id=150, user_id=7, status='SUCCEEDED', calculated_at=now,
                          matrix_m2=[[0]*6 for _ in range(6)], common_valid_area_m2=None,
                          before_snapshot=snapshots['before'], after_snapshot=snapshots['after'],
                          mapping_status='LEGACY_NO_MAP', artifact_metadata=None, transition_snapshot=None,
                          crs=None, transform=None, raster_width=None, raster_height=None)
    row.matrix_m2[1][1] = 2000
    monkeypatch.setattr(change_report.change_crud, 'get_history_by_id', AsyncMock(
        side_effect=lambda db, key, user: row if (key, user) == (150, 7) else None,
    ))
    monkeypatch.setattr(change_report.classification_crud, 'get_result_by_id', AsyncMock(side_effect=lambda db, key, user: records.get(key)))
    monkeypatch.setattr(change_report.image_crud, 'get_image_by_id', AsyncMock(side_effect=lambda db, key, user, **_: images.get(key)))
    monkeypatch.setattr(legacy_pdf, 'history_exists', AsyncMock(
        side_effect=lambda db, user, source, key: (user, source, key) == (7, 'classification_change', '150'),
    ))
    app = FastAPI()
    app.include_router(change_results.router)
    register_exception_handlers(app)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    app.dependency_overrides[get_db] = lambda: SimpleNamespace(
        rollback=AsyncMock(), close=AsyncMock(), scalar=AsyncMock(return_value=None),
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(id=7))),
    )
    return TestClient(app, raise_server_exceptions=False), row, records, images


def test_missing_saved_area_is_explained_not_500(report_case):
    client, row, records, _ = report_case
    row.before_snapshot['class_area_m2'] = None
    records['before'].class_area_m2 = None
    response = client.get('/api/change-results/history/150/report.pdf')
    assert response.status_code == 409
    assert response.headers['content-type'].startswith('application/json')
    assert 'before' in response.text and 'area' in response.text
    assert response.json()['message'] == '无法生成报告，请核对前期分类面积统计。'


def test_report_does_not_treat_missing_artifact_metadata_as_verified_legacy(report_case):
    client, row, _, _ = report_case
    row.mapping_status = None
    row.artifact_metadata = None

    response = client.get('/api/change-results/history/150/report.pdf')

    assert response.status_code == 409
    assert response.json()['data']['error_code'] == 'CHANGE_MAPPING_UNVERIFIED'


@pytest.mark.parametrize(('mapping', 'code'), [
    ('RUNNING', 'CHANGE_MAPPING_PENDING'),
    ('RECOVERY_PENDING', 'CHANGE_MAPPING_PENDING'),
    ('FAILED', 'CHANGE_MAPPING_REQUIRED'),
    ('STOPPED', 'CHANGE_MAPPING_REQUIRED'),
])
def test_saved_matrix_report_waits_for_its_map(report_case, mapping, code):
    client, row, _, _ = report_case
    row.mapping_status = mapping
    row.status = 'FAILED' if mapping in ('FAILED', 'STOPPED') else 'PROCESSING'

    response = client.get('/api/change-results/history/150/report.pdf')

    assert response.status_code == 409
    assert response.json()['data']['error_code'] == code


def test_report_refuses_in_progress_map_without_waiting_for_cpu_slot(report_case):
    client, row, _, _ = report_case
    row.status = 'PROCESSING'
    row.mapping_status = 'RUNNING'

    async def request_report():
        async with change_report.heavy_tasks.slot('cpu', 7), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url='http://test',
        ) as browser:
            return await asyncio.wait_for(browser.get('/api/change-results/history/150/report.pdf'), timeout=2)

    response = asyncio.run(request_report())
    assert response.status_code == 409
    assert response.json()['data']['error_code'] == 'CHANGE_MAPPING_PENDING'


def test_report_explains_a_busy_classification_and_preserves_manual_retry(report_case, monkeypatch):
    client, _, records, _ = report_case

    @contextmanager
    def busy(*_paths):
        raise TimeoutError(records['before'].classes_path)
        yield

    monkeypatch.setattr(change_report, 'classification_raster_read_lock', busy)
    response = client.get('/api/change-results/history/150/report.pdf')

    assert response.status_code == 409
    assert response.json()['message'] == '分类图暂时打不开，报告尚未生成。请稍后点“重试”。'
    assert response.json()['data'] == {
        'error_code': 'RESOURCE_BUSY', 'status': 'SUCCEEDED', 'missing_items': [],
        'retryable': True, 'auto_retry': False, 'actions': ['retry'],
    }
    assert records['before'].classes_path not in response.text


@pytest.mark.parametrize("period", ["before", "after"])
@pytest.mark.parametrize("resource", ["original", "classes", "mask"])
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_report_identifies_unreadable_period_resources(report_case, period, resource, damage):
    client, _, records, images = report_case
    path = Path({
        "original": images[1 if period == "before" else 2].img_path,
        "classes": records[period].classes_path,
        "mask": records[period].valid_mask_path,
    }[resource])
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"invalid GeoTIFF")

    response = client.get('/api/change-results/history/150/report.pdf')
    assert response.status_code == 409
    expected = {"period": period, "resource": "original" if resource == "original" else "mask"}
    assert response.json()["data"]["missing_items"] == [expected]
    assert str(path) not in response.text


def test_report_uses_current_image_catalog_metadata(report_case, monkeypatch):
    client, _, _, _ = report_case
    captured = {}

    def capture(report):
        captured.update(report)
        return b"%PDF-1.4"

    monkeypatch.setattr(change_report, "build_pdf", capture)
    response = client.get('/api/change-results/history/150/report.pdf')

    assert response.status_code == 200
    assert captured["before"]["name"] == "before catalog image"
    assert captured["after"]["name"] == "after catalog image"
    assert captured["before"]["capture_date"] == "2026-09-20"
    assert captured["before"]["satellite"] == "SAT-1"
    assert captured["after"]["resolution"] == "4 米/像素"
    assert captured["before"]["crs"] == "EPSG:3857"
    assert captured["detection_time"] == "2026-09-20 08:00:00"
    assert len(captured["generated_at"]) == 19
    assert captured["generated_at"][4] == "-" and captured["generated_at"][10] == " "


def test_report_freezes_catalog_metadata_at_acceptance(report_case):
    _, _, _, images = report_case
    images[1].image_name = '受理前已改名'
    db = SimpleNamespace(close=AsyncMock())

    async def capture():
        original = await change_report.capture_report(db, 7, '150', 'ha')
        images[1].image_name = '受理后再次改名'
        current = await change_report.report_context(db, 7, '150')
        renewed = await change_report.capture_report(db, 7, '150', 'ha', snapshot=original.snapshot)
        return original, current, renewed

    original, current, renewed = asyncio.run(capture())
    assert current.source_key == original.source_key == renewed.source_key
    assert current.metadata["before"]["name"] == '受理后再次改名'
    frozen = json.loads(json.dumps(renewed.snapshot))
    pdf = change_report.render_captured_report(frozen, lambda *_: None)
    first_page = PdfReader(BytesIO(pdf)).pages[0].extract_text()
    assert '受理前已改名' in first_page
    assert '受理后再次改名' not in first_page
    assert '实际模型版本\n2.1.0\n2.1.0' in first_page


def test_report_reuses_verified_thumbnails_across_units_and_rejects_original_replacement(report_case, tmp_path):
    _, _, _, images = report_case
    db = SimpleNamespace(close=AsyncMock())
    directory = tmp_path / "report-thumbnails"

    first = asyncio.run(change_report.capture_report(db, 7, "150", "ha"))
    change_report.verify_captured_report(first.snapshot)
    first_pdf = change_report.render_captured_report(first.snapshot, lambda *_: None, thumbnail_dir=directory)
    assert b"/DCTDecode" in first_pdf
    cache = {path.name: path.stat().st_mtime_ns for path in directory.iterdir()}
    assert len(cache) == 3  # One shared original and the two classification rasters.

    second = asyncio.run(change_report.capture_report(db, 7, "150", "m2"))
    change_report.verify_captured_report(second.snapshot)
    second_pdf = change_report.render_captured_report(second.snapshot, lambda *_: None, thumbnail_dir=directory)
    assert {path.name: path.stat().st_mtime_ns for path in directory.iterdir()} == cache
    first_images = PdfReader(BytesIO(first_pdf)).pages[1].images
    second_images = PdfReader(BytesIO(second_pdf)).pages[1].images
    assert [image.data for image in first_images] == [image.data for image in second_images]

    original = Path(images[1].img_path)
    before = original.stat()
    with rasterio.open(original, "r+") as raster:
        raster.write(np.zeros((20, 40), dtype="uint16"), 1)
    os.utime(original, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(change_report.ReportError) as exc:
        change_report.render_captured_report(first.snapshot, lambda *_: None, thumbnail_dir=directory)
    assert exc.value.data["missing_items"] == [{"period": "before", "resource": "original"}]


def test_report_reuses_classification_thumbnail_prepared_for_single_result(report_case, tmp_path):
    _, row, records, _ = report_case
    cache = ThumbnailCache(tmp_path / "shared-thumbnails", user_id=7)
    classification = records["before"]
    prepared_key = change_report.prepare_classification_thumbnail(classification, cache)
    entries = cache_scope(cache.root, 7, "classification", classification.id)
    thumbnail, = entries.glob("*.thumbnail")
    assert prepared_key == thumbnail.stem
    prepared_mtime = thumbnail.stat().st_mtime_ns

    captured = asyncio.run(change_report.capture_report(SimpleNamespace(), 7, "150", "ha"))
    first = change_report.render_captured_report(captured.snapshot, lambda *_: None, thumbnail_cache=cache)
    row.id = 151  # A second report history referencing the same two classification records.
    second = change_report.render_captured_report(
        {**captured.snapshot, "result_id": row.id}, lambda *_: None, thumbnail_cache=cache,
    )

    first_images = PdfReader(BytesIO(first)).pages[1].images
    second_images = PdfReader(BytesIO(second)).pages[1].images
    assert [image.data for image in first_images] == [image.data for image in second_images]
    assert thumbnail.stat().st_mtime_ns == prepared_mtime


def test_report_parallel_periods_keep_order_and_locate_missing_image(report_case):
    _, _, _, images = report_case
    captured = asyncio.run(change_report.capture_report(SimpleNamespace(), 7, "150", "ha"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        content = change_report.render_captured_report(captured.snapshot, lambda *_: None, map_pair=pool.map)
        first_page = PdfReader(BytesIO(content)).pages[0].extract_text()
        assert first_page.index("before catalog image") < first_page.index("after catalog image")

        Path(images[2].img_path).unlink()
        with pytest.raises(change_report.ReportError) as exc:
            change_report.render_captured_report(captured.snapshot, lambda *_: None, map_pair=pool.map)
        assert exc.value.data["missing_items"] == [{"period": "after", "resource": "original"}]


@pytest.mark.parametrize(("legacy_resolution", "expected"), [
    (Decimal("10"), "10 米/像素"), (None, "未记录"),
    (Decimal("0.7999999999998872457496190691"), "0.8 米/像素"),
    (Decimal("0.00004"), "<0.0001 米/像素"),
])
def test_pdf_prints_horizontal_before_vertical_and_preserves_legacy_resolution(report_case, legacy_resolution, expected):
    client, row, _, images = report_case
    images[1].resolution = None
    images[1].resolution_x = Decimal("0.8000")
    images[1].resolution_y = Decimal("1.2000")
    images[2].resolution = legacy_resolution
    row.before_snapshot["source"]["image"]["resolution"] = "9.0000"

    response = client.get("/api/change-results/history/150/report.pdf")

    assert response.status_code == 200, response.text
    parameters = PdfReader(BytesIO(response.content)).pages[0].extract_text()
    assert f"分辨率\n0.8 × 1.2 米/像素\n{expected}" in parameters


def test_report_datetime_uses_24_hour_local_format():
    assert format_report_datetime("2026-09-19T13:20:34.496561+00:00") == "2026-09-19 21:20:34"


def test_crs_label_uses_readable_wkt_name():
    value = 'PROJCS["CGCS2000 / 3-degree Gauss-Kruger zone 40",GEOGCS["CGCS2000"]]'

    assert format_crs_label(value) == "CGCS2000 / 3-degree Gauss-Kruger zone 40"
    assert format_crs_label("EPSG:4528") == "EPSG:4528"


def test_report_falls_back_to_classification_area_when_snapshot_area_is_missing(report_case, monkeypatch):
    client, row, records, _ = report_case
    row.before_snapshot['class_area_m2'] = None
    records['before'].class_area_m2 = [0, 6400, 0, 0, 0, 0]
    captured = {}

    monkeypatch.setattr(change_report, 'build_pdf', lambda report: captured.update(report) or b'%PDF-1.4')
    response = client.get('/api/change-results/history/150/report.pdf')

    assert response.status_code == 200
    assert captured['before_area'] == [0, 6400, 0, 0, 0, 0]


def test_report_allows_legacy_snapshot_without_image_hash(report_case, monkeypatch):
    client, row, records, _ = report_case
    row.before_snapshot.pop('image_content_sha256')
    row.before_snapshot['inference_parameters'] = None
    records['before'].inference_parameters = None
    monkeypatch.setattr(change_report, 'build_pdf', lambda report: b'%PDF-1.4')

    response = client.get('/api/change-results/history/150/report.pdf')

    assert response.status_code == 200


def test_failed_mapping_attempt_keeps_existing_report_context(known_spatial_case):
    _, row, _, _ = known_spatial_case
    previous = asyncio.run(change_report.report_context(SimpleNamespace(), 7, "150"))

    row.mapping_status, row.mapping_attempt_id = 'FAILED', 'new-attempt'

    current = asyncio.run(change_report.report_context(SimpleNamespace(), 7, "150"))
    assert current.source_key == previous.source_key


def test_report_rejects_mismatched_image_hash(report_case, monkeypatch):
    client, row, _, _ = report_case
    row.before_snapshot['image_content_sha256'] = 'different'
    monkeypatch.setattr(change_report, 'build_pdf', lambda report: b'%PDF-1.4')

    response = client.get('/api/change-results/history/150/report.pdf')

    assert response.status_code == 409
    assert 'before' in response.text and 'image' in response.text


def test_report_includes_persisted_transition_artifact_and_snapshot(report_case, monkeypatch, tmp_path):
    client, row, _, _ = report_case
    artifact_root = tmp_path / "change-artifacts"
    artifact_dir = artifact_root / str(row.id)
    artifact_dir.mkdir(parents=True)
    from PIL import Image

    image = Image.new("RGBA", (1800, 900), (255, 0, 0, 255))
    image.save(artifact_dir / "visualization.png")
    with rasterio.open(artifact_dir / 'transition.tif', 'w', driver='GTiff', width=1, height=1,
                       count=1, dtype='uint8', crs='EPSG:3857', nodata=255,
                       transform=Affine(2, 0, 0, 0, -2, 2)) as dataset:
        dataset.write(np.array([[1]], dtype=np.uint8), 1)
    legend = {
        "artifact_version": "change-artifacts-v1",
        "classification_scheme_version": "land-cover-6/v1",
        "classes": [{"id": 0, "name": "其他／背景", "color": "#000000"}],
        "transitions": [{"code": 1, "before": {"id": 0, "name": "其他／背景"}, "after": {"id": 1, "name": "水系"}, "color": "#e6194b"}],
    }
    (artifact_dir / "legend.json").write_text(json.dumps(legend, ensure_ascii=False), encoding="utf-8")
    row.artifact_metadata = {
        "artifact_version": "change-artifacts-v1",
        "transition_geotiff": {"filename": "transition.tif"},
        "visualization_png": {"filename": "visualization.png"},
        "legend": {"filename": "legend.json"},
    }
    row.mapping_status = 'SUCCEEDED'
    row.transition_snapshot = {
        "classification_scheme_version": "land-cover-6/v1",
        "nodata_value": 255,
        "transition_pixel_counts": [0, 1] + [0] * 34,
        "transition_area_m2": [0.0, 100.0] + [0.0] * 34,
        "unchanged_pixel_count": 2,
        "unchanged_area_m2": 200.0,
        "nodata_pixel_count": 1,
        "nodata_area_m2": 100.0,
    }
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(artifact_root))
    captured = {}
    monkeypatch.setattr(change_report, "build_pdf", lambda report: captured.update(report) or b"%PDF-1.4")

    response = client.get('/api/change-results/history/150/report.pdf?unit=ha')

    assert response.status_code == 200
    assert captured["transition_snapshot"] == row.transition_snapshot
    assert captured["transition_legend"] == legend
    assert captured["transition_png"]
    with Image.open(BytesIO(captured["transition_png"])) as rendered:
        assert max(rendered.size) <= 1600


def test_legacy_report_marks_missing_multi_value_transition_artifact(report_case, monkeypatch):
    client, row, _, _ = report_case
    row.artifact_metadata = {}
    captured = {}
    monkeypatch.setattr(change_report, "build_pdf", lambda report: captured.update(report) or b"%PDF-1.4")

    response = client.get('/api/change-results/history/150/report.pdf')

    assert response.status_code == 200
    assert captured["transition_snapshot"] is None
    assert captured["transition_legend"] is None
    assert captured["legacy_transition_note"] == "这条历史记录未保存地物类别变化图，以下仅显示已保存的变化面积矩阵。"


@pytest.fixture
def known_spatial_case(report_case, tmp_path, monkeypatch):
    client, row, records, images = report_case
    # Equal-area 100 m squares. The later grid starts one column further east.
    cells = {
        "before": ([[5, 0, 1, 2], [3, 4, 0, 5]], [[1, 1, 1, 1], [1, 1, 0, 1]]),
        "after": ([[1, 2, 2, 4], [0, 3, 0, 5]], [[1, 0, 1, 1], [1, 1, 0, 1]]),
    }
    for index, (period, (labels, mask)) in enumerate(cells.items(), 1):
        grid = RasterGrid(4, 2, "EPSG:6933", Affine(100, 0, (index - 1) * 100, 0, -100, 200))
        path = Path(images[index].img_path)
        with rasterio.open(path, "w", driver="GTiff", width=4, height=2, count=3,
                           dtype="uint8", crs=grid.crs, transform=grid.transform) as raster:
            raster.write(np.arange(24, dtype="uint8").reshape(3, 2, 4))
        stored = write_classification_result(tmp_path / "known", period, grid,
                                            np.array(labels, dtype="uint8"), np.array(mask, dtype="uint8"))
        record = records[period]
        record.classes_path, record.valid_mask_path = str(stored.classes_path), str(stored.valid_mask_path)
        record.crs, record.raster_width, record.raster_height = grid.crs, grid.width, grid.height
        record.transform = list(grid.transform)[:6]
        images[index].resolution = 100
        record.image_content_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        record.class_area_m2 = summarize_classification_area_m2(stored.classes_path, stored.valid_mask_path)
        getattr(row, f"{period}_snapshot").update(
            image_content_sha256=record.image_content_sha256, class_area_m2=record.class_area_m2,
        )
    before, after = records["before"], records["after"]
    sources = (before.classes_path, before.valid_mask_path, after.classes_path, after.valid_mask_path)
    transition = compute_transition_matrix_m2(*sources)
    row.matrix_m2, row.common_valid_area_m2 = transition.matrix_m2, transition.common_valid_area_m2
    row.crs, row.raster_width, row.raster_height = str(transition.grid.crs), transition.grid.width, transition.grid.height
    row.transform = list(transition.grid.transform)[:6]
    row.transition_snapshot = {
        key: getattr(transition, key) for key in (
            "classification_scheme_version", "nodata_value", "transition_pixel_counts", "transition_area_m2",
            "unchanged_pixel_count", "unchanged_area_m2", "nodata_pixel_count", "nodata_area_m2",
        )
    }
    root = tmp_path / "known-artifacts"
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(root))
    row.artifact_metadata = write_change_artifacts(
        before_classes_path=sources[0], before_valid_mask_path=sources[1],
        after_classes_path=sources[2], after_valid_mask_path=sources[3],
        result=transition, storage_root=root, result_id=row.id,
    )
    row.mapping_status = 'SUCCEEDED'
    return client, row, records, root / str(row.id)


def test_known_area_matrix_vectors_and_report_units_share_the_same_saved_result(known_spatial_case, tmp_path):
    client, row, records, directory = known_spatial_case
    # Hand-count valid cells in each whole image and the shared 3-by-2 grid.
    assert records["before"].class_area_m2 == pytest.approx([10000] * 5 + [20000], abs=0.1)
    assert records["after"].class_area_m2 == pytest.approx([10000] * 6, abs=0.1)
    matrix = np.zeros((6, 6))
    matrix[0, 1] = matrix[2, 2] = matrix[4, 0] = 10000
    assert np.asarray(row.matrix_m2) == pytest.approx(matrix, abs=0.1)
    assert row.common_valid_area_m2 == pytest.approx(30000, abs=0.1)
    url = "/api/change-results/history/150"
    raster = client.get(f"{url}/artifacts/transition.tif")
    assert raster.status_code == 200
    with rasterio.MemoryFile(raster.content) as memory, memory.open() as dataset:
        assert dataset.crs.to_epsg() == 6933
        assert dataset.transform == Affine(100, 0, 100, 0, -100, 200)
        assert (dataset.height, dataset.width, dataset.nodata) == (2, 3, 255)
        np.testing.assert_array_equal(dataset.read(1), [[1, 255, 255], [24, 255, 255]])
    gpkg = export_classification_change_vector(directory / "transition.tif", tmp_path, "gpkg", saved_raster_grid(row))
    with fiona.open(gpkg) as layer:
        assert layer.crs.to_epsg() == 6933
        expected = {
            ("其他／背景", "水系"): box(100, 100, 200, 200),
            ("种植土地", "其他／背景"): box(100, 0, 200, 100),
        }
        assert len(layer) == len(expected)
        for feature in layer:
            values = feature.properties
            assert shape(feature.geometry).equals(expected[(values["before_cls"], values["after_cls"])])
            assert values["area_m2"] == pytest.approx(10000, abs=0.1)

    persisted_matrix = copy.deepcopy(row.matrix_m2)
    for query, area in [("?unit=m2", "30000 平方米"), ("?unit=km2", "0.03 平方公里"),
                        ("?unit=ha", "3 公顷"), ("", "3 公顷")]:
        report = client.get(f"{url}/report.pdf{query}")
        assert report.status_code == 200, report.text
        assert report.headers["content-type"] == "application/pdf"
        assert report.headers["cache-control"] == "no-store"
        text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(report.content)).pages)
        assert f"共同有效区域面积：{area}" in text
    invalid = client.get(f"{url}/report.pdf?unit=acre")
    assert invalid.status_code == 422
    assert invalid.json()["data"] == {"error_code": "INVALID_FIELD", "field": "unit", "missing_items": []}
    assert row.matrix_m2 == persisted_matrix
    assert (directory / "transition.tif").read_bytes() == raster.content


@pytest.mark.parametrize("filename", ["transition.tif", "visualization.png", "legend.json"])
def test_report_requires_all_completed_mapping_files(known_spatial_case, filename):
    client, _, _, directory = known_spatial_case
    (directory / filename).unlink()
    response = client.get("/api/change-results/history/150/report.pdf")
    assert response.status_code == 409
    assert response.json()["data"]["missing_items"] == [{"resource": "transition_artifact"}]
    assert response.json()["data"]["error_code"] == "CHANGE_MAPPING_MISSING"
    assert response.json()["data"]["status"] == "SUCCEEDED"


def test_verified_mapping_shortcut_still_requires_matching_raster_bytes(known_spatial_case):
    _, row, _, directory = known_spatial_case
    row.analysis_identity_sha256 = "a" * 64
    row.artifact_metadata.update(
        verification_version=VERIFICATION_VERSION, source_version={"analysis_identity_sha256": row.analysis_identity_sha256},
    )
    path = directory / "transition.tif"
    original_stat = path.stat()
    row.artifact_metadata["transition_geotiff"].update(
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        size_bytes=original_stat.st_size, mtime_ns=original_stat.st_mtime_ns,
    )
    captured = asyncio.run(change_report.capture_report(SimpleNamespace(), 7, "150", "ha"))
    change_report.verify_captured_report(captured.snapshot)
    with rasterio.open(path, "r+") as raster:
        values = raster.read(1)
        values[0, 0] = 2  # Still a legal transition code, but differs from the published result.
        raster.write(values, 1)
    os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    with pytest.raises(change_report.ReportError) as exc:
        change_report.render_captured_report(captured.snapshot, lambda *_: None)
    assert exc.value.data["error_code"] == "CHANGE_MAPPING_UNREADABLE"


def test_report_checks_history_owner_before_opening_files(report_case):
    client, _, _, _ = report_case
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=8)
    response = client.get("/api/change-results/history/150/report.pdf")
    assert response.status_code == 404
    assert response.json()["data"]["missing_items"] == []


@pytest.mark.parametrize("defect", ["empty", "null_transitions", "null_classes", "numeric_classes", "wrong_visualization"])
def test_invalid_transition_report_resources_fail_report_and_download(known_spatial_case, defect):
    client, row, _, directory = known_spatial_case
    artifact_name = "legend.json"
    if defect == "wrong_visualization":
        row.artifact_metadata["visualization_png"]["filename"] = "transition.tif"
        artifact_name = "visualization.png"
    else:
        legend = directory / artifact_name
        content = json.loads(legend.read_text(encoding="utf-8"))
        if defect == "empty":
            content = {}
        elif defect == "null_transitions":
            content["transitions"] = None
        elif defect == "null_classes":
            content["classes"] = None
        else:
            content["classes"] = list(range(6))
        legend.write_text(json.dumps(content), encoding="utf-8")
    url = "/api/change-results/history/150"
    report = client.get(f"{url}/report.pdf")
    assert report.status_code == 409
    assert report.json()["data"]["missing_items"] == [{"resource": "transition_artifact"}]
    assert client.get(f"{url}/artifacts/{artifact_name}").status_code == 404
    with pytest.raises(ChangeResultError) as zip_error:
        zip_source(row).files(verify=True)
    assert zip_error.value.data["missing_items"] == [artifact_name]
    assert client.get(f"{url}/artifacts/transition.tif").status_code == 200
    assert export_classification_change_vector(directory / "transition.tif", directory, "gpkg",
                                               saved_raster_grid(row)).exists()


@pytest.mark.parametrize("defect", ["truncated", "shifted", "wrong_nodata"])
def test_invalid_transition_rasters_cannot_be_downloaded_or_exported(known_spatial_case, defect):
    client, row, _, directory = known_spatial_case
    path = directory / "transition.tif"
    if defect == "truncated":
        path.write_bytes(path.read_bytes()[:-8])
    else:
        with rasterio.open(path, "r+") as raster:
            if defect == "shifted":
                raster.transform = raster.transform * Affine.translation(1, 0)
            else:
                raster.nodata = 1
    url = "/api/change-results/history/150"
    assert client.get(f"{url}/artifacts/transition.tif").status_code == 404
    with pytest.raises(ChangeResultError) as zip_error:
        zip_source(row).files(verify=True)
    assert zip_error.value.data["missing_items"] == ["transition.tif"]
    with pytest.raises((ValueError, rasterio.errors.RasterioError)):
        export_classification_change_vector(path, directory, "gpkg", saved_raster_grid(row))
    report = client.get(f"{url}/report.pdf")
    assert report.status_code == 409
    assert report.json()["data"]["error_code"] == "CHANGE_MAPPING_UNREADABLE"


def test_report_rejects_a_classification_pair_on_the_other_period_grid(known_spatial_case):
    client, _, records, _ = known_spatial_case
    copyfile(records["after"].classes_path, records["before"].classes_path)
    copyfile(records["after"].valid_mask_path, records["before"].valid_mask_path)

    response = client.get("/api/change-results/history/150/report.pdf")
    assert response.status_code == 409
    assert response.json()["data"]["missing_items"] == [{"period": "before", "resource": "mask"}]


def test_legacy_report_can_use_valid_rasters_without_a_saved_transform(report_case):
    client, _, records, _ = report_case
    records["before"].transform = None
    assert client.get("/api/change-results/history/150/report.pdf").status_code == 200
