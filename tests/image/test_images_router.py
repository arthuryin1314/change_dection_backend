import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import os
import time
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import numpy as np
import pytest
import rasterio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from rasterio.transform import from_origin
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import Select
from starlette import formparsers

from config.db_config import get_db
from crud.image import records as crud_images
from router.image import routes as images
from services.image import lifecycle as workflow
from services.image.content import VerifiedContent
from services.image.source_metadata import ImageSource
from services.image import map_publications, mutations, storage, upload_receipts, upload_sessions
from services.resource import cleanup
from services.resource.heavy_tasks import heavy_tasks
from tests.support.rasters import write_raster
from utils.security.get_user_by_token import get_current_user
from utils.content_hash import FileIdentity
from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http


NEW_CONTENT_HASH = VerifiedContent("b" * 64, FileIdentity(1, 2, 3, 10, 456), None, None)
SOURCE_READINGS = ImageSource([1, 2, 3, 4], {})


async def _override_db():
    yield SimpleNamespace(
        commit=AsyncMock(), rollback=AsyncMock(), scalar=AsyncMock(return_value=True),
        execute=AsyncMock(), get=AsyncMock(return_value=None),
    )


def _override_user():
    return SimpleNamespace(id=7, token_version=0)


@pytest.fixture(autouse=True)
def account_versions(monkeypatch):
    monkeypatch.setattr(mutations, "get_user_versions", AsyncMock(return_value=(0, 1)))


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(images.router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app, raise_server_exceptions=False)


def test_metadata_suggestions_search_builtin_satellite_options():
    client = _make_client()

    async def empty_suggestions_db():
        yield SimpleNamespace(execute=AsyncMock(return_value=[]))

    client.app.dependency_overrides[get_db] = empty_suggestions_db
    response = client.get("/api/images/suggestions", params={"field": "satellite", "q": "高分二"})

    assert response.status_code == 200
    assert response.json()["data"]["items"] == [{
        "value": "高分二号", "label": "高分二号", "source": "builtin",
        "version": None, "provider": None, "updated_at": None,
    }]


def _image(image_id: int = 1, image_name: str = "河流影像") -> SimpleNamespace:
    return SimpleNamespace(
        id=image_id,
        image_name=image_name,
        resolution=10.0,
        resolution_x=None,
        resolution_y=None,
        capture_date=date(2026, 8, 29),
        satellite="高分一号",
        image_type="多光谱",
        region_code="330100",
        region_name=None,
        img_path="uploads/images/river.tif",
        content_sha256="a" * 64,
        content_sha256_size=4,
        content_sha256_mtime_ns=123,
        content_version=None,
        content_file_identity=None,
        content_mask_identity=None,
        content_mask_sha256=None,
        bbox=[120.0, 30.0, 121.0, 31.0],
        layer_name="river",
        legacy_layer_name=None,
        wms_url="http://example.com/river",
        boundary_files=[],
        upload_time=datetime(2026, 8, 29, 12, 0, 0),
    )


def test_image_chunk_waits_for_upload_capacity_before_reading_request_body(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")

    async def exercise():
        app = _make_client().app
        session = upload_sessions.begin_upload_session(
            7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1, file_hash="0" * 32,
        )
        body_read = asyncio.Event()
        task_id = uuid4()

        async def multipart():
            body_read.set()
            yield (b'--part\r\nContent-Disposition: form-data; name="chunk"; filename="chunk"\r\n'
                   b'Content-Type: application/octet-stream\r\n\r\nabcd\r\n--part--\r\n')

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async with heavy_tasks.slot("upload", 9), heavy_tasks.slot("upload", 9):
                pending = asyncio.create_task(client.put(
                    f"/api/images/uploads/{session['upload_id']}/chunks/0",
                    headers={"Content-Type": "multipart/form-data; boundary=part", "X-Heavy-Task-Id": str(task_id)},
                    content=multipart(),
                ))
                async with asyncio.timeout(2):
                    while heavy_tasks.status(7, task_id) is None and not body_read.is_set():
                        await asyncio.sleep(0)
                assert not body_read.is_set()
            response = await asyncio.wait_for(pending, timeout=2)
            assert response.status_code == 200
            assert response.json()["data"]["uploadedChunks"] == [0]

    asyncio.run(exercise())


def _chunk_request_scope(upload_id, task_id):
    path = f"/api/images/uploads/{upload_id}/chunks/0"
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PUT",
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"x-heavy-task-id", str(task_id).encode()), (b"content-type", b"multipart/form-data; boundary=part")],
    }


async def _wait_for_queued_chunk(task_id):
    async with asyncio.timeout(2):
        while (status := heavy_tasks.status(7, task_id)) is None:
            await asyncio.sleep(0)
    assert status.state == "waiting"


def test_disconnected_queued_chunk_leaves_the_next_upload_free_to_proceed(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")

    async def exercise():
        task_id, follower_id = uuid4(), uuid4()
        session = upload_sessions.begin_upload_session(
            7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1, file_hash="0" * 32,
        )
        scope = _chunk_request_scope(session["upload_id"], task_id)
        incoming = asyncio.Queue()
        outgoing = []

        async def send(message):
            outgoing.append(message)

        app = _make_client().app
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async with heavy_tasks.slot("upload", 9):
                async with heavy_tasks.slot("upload", 9):
                    pending = asyncio.create_task(app(scope, incoming.get, send))
                    await _wait_for_queued_chunk(task_id)
                    incoming.put_nowait({"type": "http.disconnect"})
                    follower = asyncio.create_task(client.put(
                        scope["path"], files={"chunk": ("0.part", b"abcd")},
                        headers={"X-Heavy-Task-Id": str(follower_id)},
                    ))
                    await _wait_for_queued_chunk(follower_id)
                    assert incoming.qsize() == 1
                    assert not pending.done()
                    assert not list((upload_sessions.session_dir(session["upload_id"]) / "chunks").iterdir())
                await asyncio.wait_for(pending, timeout=2)
                assert outgoing[0]["status"] == 400
                assert heavy_tasks.status(7, task_id) is None
                assert (await asyncio.wait_for(follower, timeout=2)).json()["data"]["uploadedChunks"] == [0]

    asyncio.run(exercise())


@pytest.mark.parametrize(("size_mib", "rolled_to_disk"), [(32, False), (33, True)])
def test_disconnect_during_chunk_reception_closes_the_partial_multipart_spool(tmp_path, monkeypatch,
                                                                             size_mib, rolled_to_disk):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    original_spool = formparsers.SpooledTemporaryFile
    spooled = []

    def track_spool(*args, **kwargs):
        file = original_spool(*args, **kwargs)
        spooled.append(file)
        return file

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", track_spool)

    async def exercise():
        task_id = uuid4()
        chunk = b"x" * (size_mib * 1024 * 1024)
        session = upload_sessions.begin_upload_session(
            7, file_name="river.tif", file_size=len(chunk), chunk_size=len(chunk), total_chunks=1, file_hash="0" * 32,
        )
        scope = _chunk_request_scope(session["upload_id"], task_id)
        part_started = asyncio.Event()
        disconnect = asyncio.Event()
        outgoing = []

        async def receive():
            if spooled:
                part_started.set()
                await disconnect.wait()
                return {"type": "http.disconnect"}
            return {"type": "http.request", "more_body": True, "body": (
                b'--part\r\nContent-Disposition: form-data; name="chunk"; filename="chunk"\r\n\r\n' + chunk
            )}

        async def send(message):
            outgoing.append(message)

        app = _make_client().app
        async with heavy_tasks.slot("upload", 9):
            pending = asyncio.create_task(app(scope, receive, send))
            await asyncio.wait_for(part_started.wait(), timeout=2)
            assert len(spooled) == 1 and not spooled[0].closed
            assert (spooled[0].name is not None) == rolled_to_disk
            disconnect.set()
            await asyncio.wait_for(pending, timeout=2)
            assert spooled[0].closed
            assert outgoing[0]["status"] == 400
            assert heavy_tasks.status(7, task_id) is None
            assert not list((upload_sessions.session_dir(session["upload_id"]) / "chunks").iterdir())
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await asyncio.wait_for(client.put(scope["path"], files={"chunk": ("0.part", chunk)}), timeout=2)
            assert response.json()["data"]["uploadedChunks"] == [0]

    asyncio.run(exercise())


def test_image_chunk_rejects_extra_files_without_publishing_the_part(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1, file_hash="0" * 32,
    )
    upload_id = session["upload_id"]
    response = _make_client().put(f"/api/images/uploads/{upload_id}/chunks/0", files={
        "chunk": ("0.part", b"abcd"), "another": ("another.part", b"abcd"),
    })

    assert response.status_code == 400
    assert response.json()["message"] == "系统无法读取这次上传的数据，请重新上传分片"
    assert upload_sessions.uploaded_chunks(upload_id) == []


def test_late_chunk_cannot_replace_a_part_that_image_completion_is_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1, file_hash="0" * 32,
    )
    upload_id = session["upload_id"]
    path = f"/api/images/uploads/{upload_id}/chunks/0"
    with _make_client() as client:
        assert client.put(path, files={"chunk": ("0.part", b"abcd")}).status_code == 200
        part, = upload_sessions.require_uploaded_chunks(upload_id, 1)
        with upload_sessions.lock_upload_session(upload_id), part.open("rb") as merging:
            blocked = client.put(path, files={"chunk": ("0.part", b"WXYZ")})
            assert blocked.status_code == 409
            assert blocked.json()["data"]["error_code"] == "RESOURCE_BUSY"
            assert merging.read() == b"abcd"
        assert list(part.parent.iterdir()) == [part]
        assert client.put(path, files={"chunk": ("0.part", b"WXYZ")}).status_code == 200
        assert part.read_bytes() == b"WXYZ"


def test_empty_chunk_form_field_keeps_the_required_file_error():
    response = _make_client().put(f"/api/images/uploads/{uuid4().hex}/chunks/0", files={"chunk": (None, "")})
    assert response.status_code == 422
    assert response.json()["message"] == "请填写必填项"
    assert response.json()["data"]["field"] == "chunk"


@pytest.mark.parametrize("method,path", [("POST", "/api/images"), ("PUT", "/api/images/1")])
def test_saving_an_image_queues_before_taking_write_locks(tmp_path, monkeypatch, method, path):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")

    async def exercise():
        app = _make_client().app
        db = SimpleNamespace(rollback=AsyncMock(), scalar=AsyncMock(return_value=True), execute=AsyncMock(return_value=[]))
        app.dependency_overrides[get_db] = lambda: db
        session = upload_sessions.begin_upload_session(
            7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1, file_hash="0" * 32,
        )
        files = _image_upload_form(session["upload_id"], "2026-08-29")
        task_id = uuid4()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async with heavy_tasks.slot("disk", 9):
                pending = asyncio.create_task(client.request(
                    method, path, files=files, headers={"X-Heavy-Task-Id": str(task_id)},
                ))
                async with asyncio.timeout(2):
                    while heavy_tasks.status(7, task_id) is None and not pending.done():
                        await asyncio.sleep(0)
                status = heavy_tasks.status(7, task_id)
                assert status is not None and status.state == "waiting" and status.reason == "disk"
                db.rollback.assert_awaited_once()
                db.scalar.assert_not_awaited()
            assert (await asyncio.wait_for(pending, timeout=2)).status_code == (422 if method == "POST" else 409)

    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=_image()))
    asyncio.run(exercise())


def test_query_images_returns_one_paginated_contract():
    client = _make_client()

    with patch.object(
        crud_images,
        "query_images",
        new=AsyncMock(return_value=([_image()], 3)),
    ):
        response = client.get(
            "/api/images",
            params={"page": 2, "pageSize": 2, "keyword": " 河流 "},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 200
    assert body["data"]["items"][0]["image_name"] == "河流影像"
    assert body["data"] | {"items": []} == {
        "items": [],
        "total": 3,
        "page": 2,
        "pageSize": 2,
        "totalPages": 2,
    }


def test_legacy_image_catalog_routes_are_not_published():
    paths = _make_client().get("/openapi.json").json()["paths"]

    assert "/api/images/list" not in paths
    assert "/api/images/search" not in paths
    assert "/api/images/upload" not in paths
    assert "/api/images/upload/init" not in paths
    assert "/api/images/upload/status" not in paths
    assert "/api/images/upload/chunk" not in paths
    assert "/api/images/upload/complete" not in paths
    assert "/api/images/update/{image_id}" not in paths


def test_query_images_rejects_invalid_pagination_and_keyword_length():
    client = _make_client()

    assert client.get("/api/images", params={"page": 0}).status_code == 422
    assert client.get("/api/images", params={"pageSize": 101}).status_code == 422
    assert client.get("/api/images", params={"keyword": "x" * 101}).status_code == 422


def test_get_image_keeps_the_image_record_contract():
    client = _make_client()

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=_image(image_id=9)),
    ):
        response = client.get("/api/images/9")

    assert response.status_code == 200
    assert response.json()["data"]["id"] == 9
    assert response.json()["data"]["image_name"] == "河流影像"


@pytest.mark.parametrize("stored,expected", [
    ((10, None, None), (10, "10", "10")),
    ((None, None, None), (None, None, None)),
    ((Decimal("NaN"), None, None), (None, None, None)),
    ((None, 0.8, 1.2), (None, "0.8", "1.2")),
    (
        (None, Decimal("10000000000000.0001"), Decimal("10000000000000.0002")),
        (None, "10000000000000.0001", "10000000000000.0002"),
    ),
    ((None, Decimal("1E+20"), Decimal("0.0001")), (None, "100000000000000000000", "0.0001")),
])
def test_catalog_and_detail_read_the_same_resolution_and_public_filename(monkeypatch, stored, expected):
    image = _image()
    image.resolution, image.resolution_x, image.resolution_y = stored
    image.img_path = r"E:\data\uploads\images\river.tif"
    monkeypatch.setattr(crud_images, "query_images", AsyncMock(return_value=([image], 1)))
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=image))

    with _make_client() as client:
        catalog = client.get("/api/images").json()["data"]["items"][0]
        detail = client.get("/api/images/1").json()["data"]

    for data in (catalog, detail):
        assert (data["resolution"], data["resolution_x"], data["resolution_y"]) == expected
        assert data["img_path"] == "river.tif"


@pytest.mark.parametrize("saved_layer,legacy_layer,saved_url,expected_layer,expected_url", [
    (None, "330100_河流_影像_1", None, "330100_河流_影像_1", "/api/images/1/map"),
    ("stored-layer", None, "http://example.com/wms", "stored-layer", "/api/images/1/map"),
    ("stored-layer", None, None, "stored-layer", "/api/images/1/map"),
    (None, None, None, None, None),
    (None, None, "http://example.com/saved", None, None),
])
def test_get_image_exposes_only_protected_map_urls_for_mapped_layers(
    monkeypatch, saved_layer, legacy_layer, saved_url, expected_layer, expected_url,
):
    image = _image(image_name="河流 影像")
    image.layer_name, image.legacy_layer_name, image.wms_url = saved_layer, legacy_layer, saved_url
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=image))

    response = _make_client().get("/api/images/1")

    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["layer_name"], data["wms_url"]) == (expected_layer, expected_url)


def test_get_image_accepts_the_saved_content_version(tmp_path, monkeypatch):
    client = _make_client()
    image = _image(image_id=9)
    monkeypatch.setattr(storage, "IMAGE_DIR", tmp_path)
    path = write_raster(
        tmp_path / "original.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs="EPSG:32650", transform=from_origin(500000, 3300000, 0.8, 1.2),
    )
    image.img_path = str(path)
    image.content_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()

    async def persist(_db, row, updates):
        vars(row).update(updates)
        return row

    monkeypatch.setattr(crud_images, "update_image_fields", persist)

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=image),
    ):
        response = client.get(
            "/api/images/9",
            params={"expected_sha256": image.content_sha256},
        )

    assert response.status_code == 200


def test_get_image_rejects_a_saved_digest_when_source_cannot_be_verified(monkeypatch):
    image = _image(image_id=9)
    image.img_path = None
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=image))

    with _make_client() as client:
        historical = client.get("/api/images/9", params={"expected_sha256": image.content_sha256})
        details = client.get("/api/images/9")

    assert historical.status_code == 409
    assert details.status_code == 200
    assert details.json()["data"]["content_version"] is None


def test_get_image_rejects_a_replaced_historical_content_version():
    client = _make_client()

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=_image(image_id=9)),
    ):
        response = client.get(
            "/api/images/9",
            params={"expected_sha256": "f" * 64},
        )

    assert response.status_code == 409
    assert response.json()["message"] == "找不到检测时使用的原图版本，无法预览当时的影像。请返回历史记录查看已有结果。"


def test_legacy_version_is_verified_from_original_and_mask_before_catalog_exposes_it(tmp_path, monkeypatch):
    image_dir = tmp_path / "images"
    image_dir.mkdir()
    monkeypatch.setattr(storage, "IMAGE_DIR", image_dir)
    original = write_raster(
        image_dir / "original.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs="EPSG:32650", transform=from_origin(500000, 3300000, 0.8, 1.2),
    )
    image = _image()
    image.img_path = str(original)
    image.content_sha256 = hashlib.sha256(original.read_bytes()).hexdigest()
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=image))
    monkeypatch.setattr(crud_images, "query_images", AsyncMock(return_value=([image], 1)))

    async def persist(_db, row, updates):
        vars(row).update(updates)
        return row

    monkeypatch.setattr(crud_images, "update_image_fields", persist)
    client = _make_client()

    def catalog_version():
        return client.get("/api/images").json()["data"]["items"][0]["content_version"]

    def detail_version():
        return client.get("/api/images/1").json()["data"]["content_version"]

    assert catalog_version() is None
    version = detail_version()
    assert version and catalog_version() == version

    # An old Windows stat recorded file creation time instead of NT ChangeTime.
    saved_identity = image.content_file_identity.copy()
    image.content_file_identity = {**saved_identity, "ctime_ns": 1}
    assert catalog_version() is None
    assert detail_version() == version
    assert image.content_file_identity == saved_identity

    stamp = original.stat()
    os.utime(original, ns=(stamp.st_atime_ns, stamp.st_mtime_ns - 10_000_000))
    assert catalog_version() is None
    assert detail_version() == version

    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False), rasterio.open(original, "r+") as dataset:
        dataset.write_mask(np.array([[255, 255], [0, 255]], dtype=np.uint8))
    mask = original.with_name("original.tif.msk")
    assert mask.is_file()
    assert catalog_version() is None
    masked_version = detail_version()
    assert masked_version and masked_version != version
    assert catalog_version() == masked_version

    original_digest = image.content_sha256
    other = write_raster(
        image_dir / "other.tif", np.ones((1, 2, 2), dtype=np.uint8),
        crs="EPSG:32650", transform=from_origin(500000, 3300000, 0.8, 1.2),
    )
    stamp = original.stat()
    os.utime(other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    other.replace(original)
    assert catalog_version() is None
    assert detail_version() is None
    assert image.content_sha256 == original_digest

    original.unlink()
    assert catalog_version() is None
    assert detail_version() is None
    assert image.content_sha256 is not None


def test_get_image_returns_404_when_the_record_is_missing():
    client = _make_client()

    with patch.object(
        crud_images,
        "get_image_by_id",
        new=AsyncMock(return_value=None),
    ):
        response = client.get("/api/images/999")

    assert response.status_code == 404
    assert response.json()["message"] == "未找到所选影像，请刷新影像列表后重新选择"


def test_delete_image_keeps_contract_through_lifecycle_owner():
    client = _make_client()

    with patch.object(
        workflow,
        "delete_image",
        new=AsyncMock(return_value=True),
    ):
        response = client.delete("/api/images/delete/9")

    assert response.status_code == 200
    assert response.json()["data"] == {"id": 9}


def test_query_images_uses_one_escaped_filter_for_count_and_page():
    expected_items = [_image()]
    page_result = Mock()
    page_result.scalars.return_value = iter(expected_items)
    db = SimpleNamespace(execute=AsyncMock(side_effect=[page_result, SimpleNamespace(scalar=lambda: 12)]))

    items, total = asyncio.run(crud_images.query_images(db, 7, 2, 5, "  %_\\  "))

    page_query, count_query = [call.args[0] for call in db.execute.await_args_list]
    assert isinstance(count_query, Select) and isinstance(page_query, Select)
    assert count_query.whereclause.compare(page_query.whereclause)
    assert "%\\%\\_\\\\%" in count_query.compile(dialect=postgresql.dialect()).params.values()
    sql = " ".join(str(page_query.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    )).split())
    assert "LIMIT 5 OFFSET 5" in sql
    assert items == expected_items
    assert total == 12


def test_legacy_upload_can_be_checked_and_cancelled_by_its_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path)
    client = _make_client()
    started = client.post("/api/images/uploads", json={
        "fileName": "river.tif", "fileSize": 8, "chunkSize": 4, "totalChunks": 2, "fileHash": "b" * 32,
    })
    upload_id = started.json()["data"]["uploadId"]
    path = f"/api/images/uploads/{upload_id}"
    status = client.get(path)
    assert status.status_code == 200, status.text
    assert status.json()["data"]["status"] == "uploading"
    cancelled = client.delete(path)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["status"] == "cancelled"
    assert not (tmp_path / upload_id).exists()


def test_legacy_upload_cancel_keeps_ownership_when_chunk_cleanup_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path)
    client = _make_client()
    started = client.post("/api/images/uploads", json={
        "fileName": "river.tif", "fileSize": 8, "chunkSize": 4, "totalChunks": 2, "fileHash": "b" * 32,
    })
    upload_id = started.json()["data"]["uploadId"]
    endpoint = f"/api/images/uploads/{upload_id}"
    assert client.put(f"{endpoint}/chunks/0", files={"chunk": ("part", b"abcd")}).status_code == 200
    directory = tmp_path / upload_id
    chunks = directory / upload_sessions.CHUNKS_DIR_NAME
    journal = directory / upload_sessions.SESSION_META_FILE
    original = upload_sessions.shutil.rmtree

    def file_access_denied(path, *args, **kwargs):
        if Path(path) in (directory, chunks):
            if kwargs.get("ignore_errors"):
                return
            raise PermissionError("测试阻止分片删除")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as blocked:
        blocked.setattr(upload_sessions.shutil, "rmtree", file_access_denied)
        refused = client.delete(endpoint)
        assert refused.status_code == 409, refused.text
        assert refused.json()["data"]["retryable"] is True
        assert journal.exists() and (chunks / "0.part").exists()
        assert client.get(endpoint).status_code == 200

    cancelled = client.delete(endpoint)
    assert cancelled.json()["data"]["status"] == "cancelled"
    assert not directory.exists()


def test_begin_upload_returns_the_resumable_session_contract():
    client = _make_client()
    session = {
        "upload_id": "a" * 32,
        "uploaded_chunks": [0, 2],
        "total_chunks": 3,
    }

    with patch.object(upload_sessions, "begin_upload_session", return_value=session):
        response = client.post("/api/images/uploads", json={
            "fileName": "river.tif",
            "fileSize": 12,
            "chunkSize": 4,
            "totalChunks": 3,
            "fileHash": "b" * 32,
        })

    assert response.status_code == 200
    assert response.json()["data"] == {
        "uploadId": "a" * 32,
        "uploadedChunks": [0, 2],
        "totalChunks": 3,
    }


def test_upload_chunk_is_reported_when_the_session_is_resumed():
    with TemporaryDirectory(dir=Path("tests")) as temp_dir, patch.object(
        upload_sessions,
        "TMP_UPLOAD_DIR",
        Path(temp_dir),
    ):
        client = _make_client()
        payload = {
            "fileName": "river.tif",
            "fileSize": 8,
            "chunkSize": 4,
            "totalChunks": 2,
            "fileHash": "e8dc4081b13434b45189a720b77b6818",
        }

        upload_id = client.post("/api/images/uploads", json=payload).json()["data"]["uploadId"]
        meta_file = upload_sessions.session_dir(upload_id) / upload_sessions.SESSION_META_FILE
        stale = time.time() - 60
        os.utime(meta_file, (stale, stale))
        response = client.put(
            f"/api/images/uploads/%20{upload_id.upper()}%20/chunks/0",
            files={"chunk": ("0.part", b"abcd", "application/octet-stream")},
        )

        assert response.status_code == 200
        assert meta_file.stat().st_mtime > stale
        assert response.json()["data"] == {
            "uploadId": upload_id,
            "uploadedChunks": [0],
            "totalChunks": 2,
        }
        assert client.post("/api/images/uploads", json=payload).json()["data"] == response.json()["data"]


def _image_upload_form(upload_id, capture_date):
    return {
        "uploadId": (None, upload_id),
        "imageName": (None, "河流影像"),
        "resolution": (None, "10"),
        "captureDate": (None, capture_date),
        "satellite": (None, "高分一号"),
        "imageType": (None, "多光谱"),
        "regionCode": (None, "330100"),
    }


@pytest.mark.parametrize(("hash_algorithm", "shared_workers_busy"), [
    ("md5", False), ("sha256-parts-v1", False), ("sha256-parts-v1", True),
])
def test_create_image_accepts_the_multipart_contract_and_reads_each_chunk_once(
    tmp_path, monkeypatch, hash_algorithm, shared_workers_busy,
):
    monkeypatch.chdir(tmp_path)
    images_dir = tmp_path / "uploads" / "images"
    boundaries_dir = tmp_path / "uploads" / "shapefiles"
    tif_bytes = write_raster(
        tmp_path / "input.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs="EPSG:4326", transform=from_origin(120, 31, 0.5, 0.5),
    ).read_bytes()
    # A valid TIFF can contain trailing bytes. They also have to survive every block read.
    tif_bytes += (b"first" * (1024 * 1024)) + (b"second" * (512 * 1024))
    split = (len(tif_bytes) + 1) // 2
    parts = (tif_bytes[:split], tif_bytes[split:])
    file_hash = (hashlib.sha256(b"".join(hashlib.sha256(part).digest() for part in parts)).hexdigest()
                 if hash_algorithm == "sha256-parts-v1" else hashlib.md5(tif_bytes).hexdigest())
    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=len(tif_bytes), chunk_size=split, total_chunks=2,
        file_hash=file_hash,
    )
    upload_id = session["upload_id"]
    upload_sessions.save_session(upload_id, {**upload_sessions.load_session(upload_id), "hash_algorithm": hash_algorithm})
    for index, chunk in enumerate(parts):
        upload_sessions.save_upload_chunk(7, upload_id, index, BytesIO(chunk))
    image = _image()
    monkeypatch.setattr(crud_images, "create_image", AsyncMock(return_value=image))
    monkeypatch.setattr(crud_images, "update_image_fields", AsyncMock())
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=image))
    monkeypatch.setattr(map_publications, "register", AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(map_publications, "start", Mock())

    chunk_reads = []
    open_path = Path.open

    def track_open(path, mode="r", *args, **kwargs):
        if mode == "rb" and path.suffix == ".part":
            chunk_reads.append(path.name)
        return open_path(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)

    async def save():
        app = _make_client().app
        async with AsyncExitStack() as holders:
            if shared_workers_busy:
                for user_id in range(8, 12):
                    await holders.enter_async_context(heavy_tasks.slot("raster", user_id))
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                return await asyncio.wait_for(client.post(
                    "/api/images", files=_image_upload_form(f" {upload_id.upper()} ", "2026-08-29"),
                ), timeout=5)

    response = asyncio.run(save())

    assert response.status_code == 200
    assert response.json()["data"]["image_name"] == "河流影像"
    assert crud_images.create_image.await_args.kwargs["bbox"] == [120.0, 30.0, 121.0, 31.0]
    assert crud_images.create_image.await_args.kwargs["content_fields"]["content_sha256"] == hashlib.sha256(tif_bytes).hexdigest()
    assert chunk_reads == ["0.part", "1.part"]
    assert [path.read_bytes() for path in images_dir.glob("*.tif")] == [tif_bytes]
    assert not boundaries_dir.exists()
    assert {"shp_path", "dbf_path", "prj_path"}.isdisjoint(response.json()["data"])


@pytest.mark.parametrize("capture_date,chunks_present,md5_matches,tif_readable,expected_status,expected_field", [
    ("无效日期", False, True, True, 422, "imageFile"),
    ("无效日期", True, True, True, 422, "captureDate"),
    ("   ", True, True, True, 422, "captureDate"),
    ("无效日期", True, False, False, 422, "imageFile"),
    ("无效日期", True, True, False, 422, "imageFile"),
])
def test_create_invalid_capture_date_does_not_write_assets(
    tmp_path, monkeypatch, capture_date, chunks_present, md5_matches, tif_readable, expected_status, expected_field,
):
    images_dir = tmp_path / "images"
    shapes_dir = tmp_path / "shapefiles"
    images_dir.mkdir()
    shapes_dir.mkdir()
    monkeypatch.setattr(storage, "IMAGE_DIR", images_dir)
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    if tif_readable:
        raster = write_raster(
            tmp_path / "readable.tif", np.zeros((1, 2, 2), dtype=np.uint8),
            crs="EPSG:4326", transform=from_origin(120, 31, 0.5, 0.5),
        ).read_bytes()
    else:
        raster = b"abcd"
    chunk_size = (len(raster) + 1) // 2
    file_hash = hashlib.md5(raster).hexdigest() if md5_matches else "0" * 32
    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=len(raster), chunk_size=chunk_size, total_chunks=2, file_hash=file_hash,
    )
    upload_id = session["upload_id"]
    if chunks_present:
        for index, chunk in enumerate((raster[:chunk_size], raster[chunk_size:])):
            upload_sessions.save_upload_chunk(7, upload_id, index, BytesIO(chunk))

    asset_writes = []
    open_path = Path.open

    def track_open(path, mode="r", *args, **kwargs):
        if mode == "wb" and (path.is_relative_to(images_dir) or path.is_relative_to(shapes_dir)):
            asset_writes.append(path)
        return open_path(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)
    response = _make_client().post("/api/images", files=_image_upload_form(upload_id, capture_date))

    assert response.status_code == expected_status
    assert response.json()["data"]["field"] == expected_field
    assert upload_sessions.load_session(upload_id)["status"] == "uploading"
    assert asset_writes == []


@pytest.mark.parametrize("defect,expected_message", [
    ("invalid_tiff", "影像文件无法打开，请重新导出 GeoTIFF 后上传"),
    ("missing_crs", "影像缺少坐标系，请补齐坐标系后重新导出 GeoTIFF 上传"),
    ("missing_transform", "影像缺少像素定位信息，请检查地理参考后重新导出 GeoTIFF 上传"),
])
def test_upload_rejects_invalid_geotiff_at_the_image_field(tmp_path, monkeypatch, defect, expected_message):
    images_dir = tmp_path / "images"
    monkeypatch.setattr(storage, "IMAGE_DIR", images_dir)
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    if defect == "missing_crs":
        content = write_raster(tmp_path / "no-crs.tif", np.zeros((1, 2, 2), dtype=np.uint8), crs=None).read_bytes()
    elif defect == "missing_transform":
        content = write_raster(
            tmp_path / "no-transform.tif", np.zeros((1, 2, 2), dtype=np.uint8), transform=None,
        ).read_bytes()
    else:
        content = b"this is not a TIFF"
    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=len(content), chunk_size=len(content), total_chunks=1,
        file_hash=hashlib.md5(content).hexdigest(),
    )
    upload_id = session["upload_id"]
    upload_sessions.save_upload_chunk(7, upload_id, 0, BytesIO(content))
    files = list(_image_upload_form(upload_id, "2026-08-29").items())
    if defect == "missing_crs":
        files.extend(("boundaryFiles", (f"river.{suffix}", b"fake boundary")) for suffix in ("shp", "dbf", "prj"))

    response = _make_client().post("/api/images", files=files)

    assert response.status_code == 422
    assert response.json()["message"] == expected_message
    assert response.json()["data"]["field"] == "imageFile"
    assert not list(images_dir.glob("*.tif"))
    assert upload_sessions.load_session(upload_id)["status"] == "uploading"


@pytest.mark.parametrize("method,path,operation,status,result_image_id,expected_status", [
    ("POST", "/api/images", "create", "completed", 1, 200),
    ("PUT", "/api/images/1", "edit:1", "completing", 1, 200),
    ("POST", "/api/images", "create", "completing", None, 409),
])
def test_invalid_capture_date_does_not_preempt_upload_recovery(
    tmp_path, monkeypatch, method, path, operation, status, result_image_id, expected_status,
):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1, file_hash="0" * 32,
    )
    upload_id = session["upload_id"]
    meta = upload_sessions.load_session(upload_id)
    meta.update(status=status, operation=operation, result_image_id=result_image_id)
    upload_sessions.save_session(upload_id, meta)
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=_image()))

    response = _make_client().request(method, path, files=_image_upload_form(f" {upload_id.upper()} ", "无效日期"))

    assert response.status_code == expected_status
    if result_image_id is None:
        assert response.json()["data"] == {
            "error_code": "UPLOAD_RESULT_UNCONFIRMED", "status": "UNCONFIRMED",
            "upload_id": upload_id, "retryable": True, "auto_retry": False, "actions": ["check_upload"],
        }
        assert upload_sessions.load_session(upload_id)["status"] == "completing"
    else:
        assert response.json()["data"]["id"] == result_image_id
        assert upload_sessions.load_session(upload_id)["status"] == "completed"


@pytest.mark.parametrize("operation,message_start", [
    ("edit:1", "此次上传已用于其他操作"),
    ("create", "未找到上次上传生成的影像记录"),
])
def test_upload_conflicts_offer_a_check_without_marking_saved_result_unconfirmed(
    tmp_path, monkeypatch, operation, message_start,
):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path)
    upload_id = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1, file_hash="0" * 32,
    )["upload_id"]
    meta = upload_sessions.load_session(upload_id)
    meta.update(status="completed", operation=operation, result_image_id=1)
    upload_sessions.save_session(upload_id, meta)
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=None))
    response = _make_client().post("/api/images", files=_image_upload_form(upload_id, "2026-08-29"))

    assert response.status_code == 409
    assert response.json()["message"].startswith(message_start)
    assert response.json()["data"] == {"error_code": "CONFLICT", "actions": ["check_upload"]}


@pytest.mark.parametrize("method,path,data,authenticated,expected_status,expected_details", [
    ("POST", "/api/images", {}, False, 401, {"error_code": "AUTH_REQUIRED"}),
    ("PUT", "/api/images/1", {"resolution": "abc"}, False, 401, {"error_code": "AUTH_REQUIRED"}),
    ("PUT", "/api/images/abc", {"resolution": "abc"}, True, 422,
     {"error_code": "INVALID_FIELD", "field": "image_id"}),
])
def test_image_form_errors_preserve_authentication_and_path_priority(
    method, path, data, authenticated, expected_status, expected_details,
):
    app = FastAPI()
    app.include_router(images.router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = _override_db
    if authenticated:
        app.dependency_overrides[get_current_user] = _override_user

    response = TestClient(app).request(method, path, data=data)

    assert response.status_code == expected_status
    assert response.json()["data"] == expected_details


def test_edit_image_accepts_metadata_without_a_new_tif():
    client = _make_client()

    with patch.object(
        workflow,
        "edit_image",
        new=AsyncMock(return_value=_image(image_name="新名称")),
    ) as edit:
        response = client.put("/api/images/1", data={"imageName": "新名称"})

    assert response.status_code == 200
    assert response.json()["data"]["image_name"] == "新名称"
    assert edit.await_args.args[3] is None
    assert edit.await_args.args[6]() is None
    assert edit.await_args.args[-1] is None


@pytest.mark.parametrize("horizontal,vertical,expected_field", [
    (".8", "1.2", None),
    ("10", "10", None),
    ("0.8123", "1.2", None),
    ("10000000", "1.2", None),
    ("0", "1.2", "resolutionX"),
    ("0.8", "-1.2", "resolutionY"),
    ("0.81234", "1.2", "resolutionX"),
    ("0.8", "1.2 m", "resolutionY"),
    ("0.8", "", "resolutionY"),
    ("0.8", None, "resolutionY"),
])
def test_edit_validates_and_persists_horizontal_and_vertical_resolution(monkeypatch, horizontal, vertical, expected_field):
    image = _image()
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=image))

    async def persist(_db, row, updates):
        vars(row).update(updates)
        return row

    monkeypatch.setattr(crud_images, "update_image_fields", persist)
    fields = {"resolutionX": (None, horizontal)}
    if vertical is not None:
        fields["resolutionY"] = (None, vertical)
    response = _make_client().put("/api/images/1", files=fields)
    data = response.json()["data"]

    if expected_field:
        assert response.status_code == 422
        assert data["field"] == expected_field
    else:
        assert response.status_code == 200
        assert (data["resolution_x"], data["resolution_y"]) == (
            horizontal if not horizontal.startswith(".") else "0" + horizontal,
            vertical,
        )


@pytest.mark.parametrize("image_exists,upload_id,expected_status,expected_detail", [
    (False, "../outside", 404, "未找到要编辑的影像，请刷新影像列表核对"),
    (True, "../outside", 422, "无法识别这次上传，请重新选择影像文件"),
    (True, "   ", 422, "无法识别这次上传，请重新选择影像文件"),
    (True, "", 200, None),
])
def test_edit_upload_id_preserves_missing_image_priority_and_optional_value(
    monkeypatch, image_exists, upload_id, expected_status, expected_detail,
):
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=_image() if image_exists else None))

    response = _make_client().put("/api/images/1", data={"uploadId": upload_id})

    assert response.status_code == expected_status
    if expected_detail:
        assert response.json()["message"] == expected_detail


def test_chunk_requires_the_file_before_validating_the_upload_id():
    path = "/api/images/uploads/invalid/chunks/0"
    client = _make_client()

    missing = client.put(path)
    invalid = client.put(path, files={"chunk": ("0.part", b"abcd")})

    assert missing.status_code == invalid.status_code == 422
    assert missing.json()["data"]["field"] == "chunk"
    assert invalid.json()["data"]["field"] == "uploadId"


def test_clear_optional_fields_preserves_the_legacy_layer_after_rename(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    image = _image()
    image.legacy_layer_name = "330100_河流影像_1"
    image.layer_name = image.wms_url = None
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=image))

    async def persist(_db, row, updates):
        vars(row).update(updates)
        return row

    monkeypatch.setattr(crud_images, "update_image_fields", persist)
    client = _make_client()
    before = client.get("/api/images/1").json()["data"]

    renamed = client.put("/api/images/1", files={"imageName": (None, "新影像")}).json()["data"]
    assert renamed["region_code"] == "330100"
    assert renamed["satellite"] == "高分一号"
    assert renamed["image_type"] == "多光谱"
    assert renamed["layer_name"] == before["layer_name"] == "330100_河流影像_1"
    assert renamed["wms_url"] == before["wms_url"]

    cleared = client.put("/api/images/1", files={field: (None, "") for field in (
        "regionCode", "satellite", "imageType",
    )}).json()["data"]
    assert (cleared["region_code"], cleared["satellite"], cleared["image_type"]) == (None, None, None)
    assert cleared["layer_name"] == before["layer_name"]
    assert cleared["wms_url"] == before["wms_url"]


def test_unbound_upload_cannot_replace_a_legacy_tiff(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    image = _image()
    image.region_code = None
    monkeypatch.setattr(crud_images, "get_image_by_id", AsyncMock(return_value=image))
    client = _make_client()

    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1, file_hash="0" * 32,
    )
    response = client.put("/api/images/1", files={"uploadId": (None, session["upload_id"])})

    assert response.status_code == 409
    assert response.json()["data"]["error_code"] == "IMAGE_VERSION_CHANGED"


def test_create_rejects_a_tif_whose_backend_md5_does_not_match():
    with TemporaryDirectory(dir=Path("tests")) as temp_dir:
        temp_root = Path(temp_dir)
        image_dir = temp_root / "images"
        image_dir.mkdir()
        with (
            patch.object(upload_sessions, "TMP_UPLOAD_DIR", temp_root),
            patch.object(storage, "IMAGE_DIR", image_dir),
        ):
            client = _make_client()
            upload_id = client.post("/api/images/uploads", json={
                "fileName": "river.tif",
                "fileSize": 4,
                "chunkSize": 4,
                "totalChunks": 1,
                "fileHash": "0" * 32,
            }).json()["data"]["uploadId"]
            assert client.put(
                f"/api/images/uploads/{upload_id}/chunks/0",
                files={"chunk": ("0.part", b"abcd", "application/octet-stream")},
            ).status_code == 200

            response = client.post("/api/images", files=_image_upload_form(upload_id, "2026-08-29"))

        assert response.status_code == 422
        assert response.json()["data"]["field"] == "imageFile"


def test_merge_tif_calculates_sha256_while_joining_chunks():
    payload = b"first-chunksecondchunk"
    with TemporaryDirectory(dir=Path("tests")) as temp_dir:
        temp_root = Path(temp_dir)
        image_dir = temp_root / "images"
        image_dir.mkdir()
        with (
            patch.object(upload_sessions, "TMP_UPLOAD_DIR", temp_root),
            patch.object(storage, "IMAGE_DIR", image_dir),
            patch.object(workflow, "read_image_source", return_value=SOURCE_READINGS),
        ):
            session = upload_sessions.begin_upload_session(
                7,
                file_name="river.tif",
                file_size=len(payload),
                chunk_size=len(b"first-chunk"),
                total_chunks=2,
                file_hash=hashlib.md5(payload).hexdigest(),
            )
            upload_id = session["upload_id"]
            chunks = upload_sessions.session_dir(upload_id) / upload_sessions.CHUNKS_DIR_NAME
            (chunks / "0.part").write_bytes(b"first-chunk")
            (chunks / "1.part").write_bytes(b"secondchunk")
            meta = upload_sessions.load_session(upload_id)

            chunk_paths = upload_sessions.require_uploaded_chunks(upload_id, meta["total_chunks"])
            path, image_source, content_hash = workflow._merge_tif(meta, chunk_paths)

        assert path.read_bytes() == payload
        assert image_source.bbox == [1, 2, 3, 4]
        assert content_hash.sha256 == hashlib.sha256(payload).hexdigest()
        assert content_hash.raster_identity.size == len(payload)
        assert content_hash.raster_identity.mtime_ns == path.stat().st_mtime_ns


def test_missing_upload_session_returns_404_instead_of_500():
    with TemporaryDirectory(dir=Path("tests")) as temp_dir, patch.object(
        upload_sessions,
        "TMP_UPLOAD_DIR",
        Path(temp_dir),
    ):
        response = _make_client().post("/api/images", files=_image_upload_form("a" * 32, "2026-08-29"))

    assert response.status_code == 404


def test_unknown_workflow_errors_do_not_leak_internal_details():
    with patch.object(
        workflow,
        "create_image",
        new=AsyncMock(side_effect=RuntimeError(r"E:\\secret\\image.tif")),
    ):
        response = _make_client().post("/api/images", files=_image_upload_form("a" * 32, "2026-08-29"))

    assert response.status_code == 500
    assert response.json()["message"] == "系统出现故障，请联系开发人员"
    assert "secret" not in response.text


def test_cleanup_reclaims_a_stale_completion_lock():
    with TemporaryDirectory(dir=Path("tests")) as temp_dir, patch.object(
        upload_sessions,
        "TMP_UPLOAD_DIR",
        Path(temp_dir),
    ):
        session_dir = Path(temp_dir) / ("a" * 32)
        session_dir.mkdir()
        meta_file = session_dir / upload_sessions.SESSION_META_FILE
        meta_file.write_text("{}", encoding="utf-8")
        lock_file = session_dir / upload_sessions.COMPLETE_LOCK_FILE
        lock_file.write_text("", encoding="utf-8")
        stale_time = time.time() - upload_sessions.UPLOAD_TTL_SECONDS - 1
        os.utime(lock_file, (stale_time, stale_time))

        asyncio.run(upload_sessions.cleanup_expired_tmp_uploads(asynccontextmanager(_override_db)))

        assert session_dir.exists()
        assert not lock_file.exists()


def test_create_recovers_a_committed_result_from_a_completing_session():
    with TemporaryDirectory(dir=Path("tests")) as temp_dir, patch.object(
        upload_sessions,
        "TMP_UPLOAD_DIR",
        Path(temp_dir),
    ):
        session = upload_sessions.begin_upload_session(
            7,
            file_name="river.tif",
            file_size=4,
            chunk_size=4,
            total_chunks=1,
            file_hash="0" * 32,
        )
        upload_id = session["upload_id"]
        meta = upload_sessions.load_session(upload_id)
        meta.update(status="completing", operation="create", result_image_id=1)
        upload_sessions.save_session(upload_id, meta)
        image = _image()
        db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock(), scalar=AsyncMock(return_value=True))

        with (
            patch.object(crud_images, "get_image_by_id", new=AsyncMock(return_value=image)),
            patch.object(crud_images, "create_image", new=AsyncMock()) as create_record,
        ):
            result = asyncio.run(workflow.create_image(
                db,
                7,
                upload_id,
                "河流影像",
                (Decimal("10"), Decimal("10")),
                lambda: date(2026, 8, 29),
                "高分一号",
                "多光谱",
                "330100",
            ))

        assert result is image
        create_record.assert_not_awaited()
        assert upload_sessions.load_session(upload_id)["status"] == "completed"


@pytest.fixture
def image_replacement_files(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "IMAGE_DIR", tmp_path / "images")
    old_tif = tmp_path / "images" / "old.tif"
    new_tif = tmp_path / "images" / "new.tif"
    boundaries = [tmp_path / "shapefiles" / "old" / f"boundary.{ext}" for ext in ("shp", "dbf", "prj")]
    for path in (old_tif, new_tif, *boundaries):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stored asset")
    return old_tif, new_tif, boundaries


def test_edit_recovers_a_committed_result_from_a_completing_session(image_replacement_files):
    old_tif, new_tif, boundaries = image_replacement_files
    with TemporaryDirectory(dir=Path("tests")) as temp_dir, patch.object(
        upload_sessions,
        "TMP_UPLOAD_DIR",
        Path(temp_dir),
    ):
        session = upload_sessions.begin_upload_session(
            7,
            file_name="river.tif",
            file_size=4,
            chunk_size=4,
            total_chunks=1,
            file_hash="0" * 32,
        )
        upload_id = session["upload_id"]
        meta = upload_sessions.load_session(upload_id)
        meta.update(
            status="completing",
            operation="edit:1",
            result_image_id=1,
            tif_path=str(new_tif),
            old_tif_path=str(old_tif),
            old_layer_name="old-layer",
            old_boundary_paths=[str(path) for path in boundaries],
        )
        asyncio.run(upload_sessions.save_prepared_assets(upload_id, meta))
        image = _image()
        image.img_path = str(new_tif)
        db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock(), scalar=AsyncMock(return_value=True))

        with (
            patch.object(crud_images, "get_image_by_id", new=AsyncMock(return_value=image)),
            patch.object(crud_images, "update_image_fields", new=AsyncMock()) as update,
            patch.object(crud_images, "referenced_assets", new=AsyncMock(return_value=(set(), set()))),
            patch.object(cleanup.map_publications, "sources_in_use", new=AsyncMock(return_value=set())),
            patch.object(cleanup, "delete_geotiff_layer", new=AsyncMock()) as delete_layer,
        ):
            result = asyncio.run(workflow.edit_image(
                db,
                7,
                1,
                upload_id,
                None,
                None,
                lambda: None,
                None,
                None,
                None,
                token_version=0,
            ))

        assert result is image
        update.assert_not_awaited()
        assert not old_tif.exists()
        assert all(path.read_bytes() == b"stored asset" for path in boundaries)
        assert new_tif.read_bytes() == b"stored asset"
        delete_layer.assert_awaited_once_with("old-layer")
        assert upload_sessions.load_session(upload_id)["status"] == "completed"


def test_edit_persists_old_resource_cleanup_before_commit(image_replacement_files):
    old_tif, new_tif, boundaries = image_replacement_files
    with TemporaryDirectory(dir=Path("tests")) as temp_dir, patch.object(
        upload_sessions,
        "TMP_UPLOAD_DIR",
        Path(temp_dir),
    ):
        session = upload_sessions.begin_upload_session(
            7,
            file_name="river.tif",
            file_size=4,
            chunk_size=4,
            total_chunks=1,
            file_hash="e2fc714c4727ee9395f324cd2e7f331f",
        )
        storage_id = session["upload_id"]
        upload_sessions.save_upload_chunk(7, storage_id, 0, BytesIO(b"abcd"))
        image = _image()
        image.img_path = str(old_tif)
        image.layer_name = "old-layer"
        image.boundary_files = [SimpleNamespace(
            id=1,
            shp_path=str(boundaries[0]),
            dbf_path=str(boundaries[1]),
            prj_path=str(boundaries[2]),
        )]
        upload_id = uuid4().hex
        meta = upload_sessions.load_session(storage_id)
        meta.update(has_receipt=True, target_image_version=mutations.image_version(image))
        upload_sessions.save_session(storage_id, meta)
        receipt = SimpleNamespace(status="open", target_image_id=image.id, upload_id=upload_id, storage_id=storage_id)

        async def update_fields(db, record, updates):
            for field, value in updates.items():
                setattr(record, field, value)
            return record

        async def commit_after_cleanup_is_durable():
            meta = upload_sessions.load_session(storage_id)
            assert meta["old_tif_path"] == str(old_tif)
            assert meta["old_layer_name"] == "old-layer"
            assert "boundary_dir" not in meta
            assert "old_boundary_paths" not in meta
            assert old_tif.read_bytes() == b"stored asset"

        db = SimpleNamespace(
            commit=AsyncMock(side_effect=commit_after_cleanup_is_durable),
            rollback=AsyncMock(),
            scalar=AsyncMock(return_value=True),
            execute=AsyncMock(return_value=[]),
            scalars=AsyncMock(return_value=[]),
        )
        with (
            patch.object(crud_images, "get_image_by_id", new=AsyncMock(return_value=image)),
            patch.object(crud_images, "update_image_fields", new=AsyncMock(side_effect=update_fields)),
            patch.object(crud_images, "referenced_assets", new=AsyncMock(return_value=(set(), set()))),
            patch.object(
                workflow,
                "_merge_tif",
                return_value=(new_tif, SOURCE_READINGS, NEW_CONTENT_HASH),
            ),
            patch.object(map_publications, "register", new=AsyncMock(return_value=uuid4())),
            patch.object(map_publications, "start") as start_publication,
            patch.object(cleanup, "delete_geotiff_layer", new=AsyncMock()) as delete_layer,
            patch.object(upload_receipts, "find_receipt", new=AsyncMock(return_value=receipt)),
            patch.object(upload_receipts, "lock_for_save", new=AsyncMock(return_value=receipt)),
        ):
            asyncio.run(workflow.edit_image(
                db,
                7,
                1,
                upload_id,
                None,
                None,
                lambda: None,
                None,
                None,
                None,
                token_version=0,
            ))

        db.commit.assert_awaited_once()
        assert image.content_sha256 == NEW_CONTENT_HASH.sha256
        assert image.content_sha256_size == NEW_CONTENT_HASH.raster_identity.size
        assert image.content_sha256_mtime_ns == NEW_CONTENT_HASH.raster_identity.mtime_ns
        assert old_tif.exists()
        assert image.layer_name is None
        assert all(path.read_bytes() == b"stored asset" for path in (new_tif, *boundaries))
        delete_layer.assert_not_awaited()
        assert start_publication.call_args.kwargs == {"replacement_upload_id": storage_id}


def test_create_does_not_compensate_resources_after_commit_succeeds():
    with TemporaryDirectory(dir=Path("tests")) as temp_dir, patch.object(
        upload_sessions,
        "TMP_UPLOAD_DIR",
        Path(temp_dir),
    ):
        session = upload_sessions.begin_upload_session(
            7,
            file_name="river.tif",
            file_size=4,
            chunk_size=4,
            total_chunks=1,
            file_hash="e2fc714c4727ee9395f324cd2e7f331f",
        )
        upload_sessions.save_upload_chunk(7, session["upload_id"], 0, BytesIO(b"abcd"))

        async def commit_after_intent_is_durable():
            meta = upload_sessions.load_session(session["upload_id"])
            assert meta["status"] == "completing"
            assert meta["operation"] == "create"
            assert meta["result_image_id"] == 1

        db = SimpleNamespace(
            commit=AsyncMock(side_effect=commit_after_intent_is_durable),
            rollback=AsyncMock(),
            scalar=AsyncMock(return_value=True),
            execute=AsyncMock(),
        )
        image = _image()
        with (
            patch.object(workflow, "_merge_tif", return_value=(
                workflow.storage.IMAGE_DIR / "new.tif", SOURCE_READINGS, NEW_CONTENT_HASH,
            )),
            patch.object(crud_images, "create_image", new=AsyncMock(return_value=image)),
            patch.object(crud_images, "update_image_fields", new=AsyncMock()),
            patch.object(
                crud_images,
                "get_image_by_id",
                new=AsyncMock(side_effect=RuntimeError("refresh failed")),
            ),
            patch.object(map_publications, "register", new=AsyncMock(return_value=uuid4())),
            patch.object(map_publications, "start") as start_publication,
            patch.object(cleanup, "delete_geotiff_layer", new=AsyncMock()) as delete_layer,
            patch.object(cleanup, "_remove_permanent_asset") as remove_path,
        ):
            result = asyncio.run(workflow.create_image(
                db,
                7,
                session["upload_id"],
                "河流影像",
                (Decimal("10"), Decimal("10")),
                lambda: date(2026, 8, 29),
                "高分一号",
                "多光谱",
                "330100",
            ))

        assert result is image
        start_publication.assert_called_once()
        db.commit.assert_awaited_once()
        db.rollback.assert_awaited_once()
        delete_layer.assert_not_awaited()
        remove_path.assert_not_called()
