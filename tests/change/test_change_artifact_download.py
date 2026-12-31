import asyncio
import io
import json
import os
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import numpy as np
import pytest
import rasterio
from affine import Affine
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")

from config.db_config import get_db
from crud.change import results as crud_results
from router.change import routes as change_results
from utils.security.get_user_by_token import get_current_user
from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http


REQUEST_ID = "90f0bdba-6b7e-4a45-a078-dce12340f6d2"
DOWNLOAD_URLS = [
    f"/api/change-results/{REQUEST_ID}/download.zip",
    "/api/change-results/history/41/download.zip",
]
ARTIFACT_FILENAMES = ("transition.tif", "visualization.png", "legend.json")


@pytest.fixture
def download_case(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    directory = root / "41"
    directory.mkdir(parents=True)
    with rasterio.open(
        directory / "transition.tif", "w", driver="GTiff", width=2, height=1,
        count=1, dtype="uint8", crs="EPSG:3857",
        transform=Affine(10, 0, 100, 0, -10, 200), nodata=255,
    ) as dataset:
        dataset.write(np.array([[1, 255]], dtype=np.uint8), 1)
    Image.new("RGBA", (2, 1), (230, 25, 75, 255)).save(directory / "visualization.png")
    (directory / "legend.json").write_text(
        json.dumps({"classification_scheme_version": "land-cover-6/v1",
                    "nodata_value": 255, "transitions": [{"code": 1, "color": "#e6194b"}]}),
        encoding="utf-8",
    )
    row = SimpleNamespace(
        id=41, request_id=REQUEST_ID, user_id=7, status="SUCCEEDED", mapping_status=None,
        matrix_m2=[[0] * 6 for _ in range(6)], calculated_at=datetime.now(timezone.utc),
        crs=None, transform=None, raster_width=None, raster_height=None,
        artifact_metadata={
            "artifact_version": "change-artifacts-v1",
            "transition_geotiff": {"filename": "transition.tif", "media_type": "image/tiff"},
            "visualization_png": {"filename": "visualization.png", "media_type": "image/png"},
            "legend": {"filename": "legend.json", "media_type": "application/json"},
        },
    )
    async def lookup(db, key, user_id):
        return row if user_id == row.user_id and key in (41, REQUEST_ID) else None
    monkeypatch.setattr(crud_results, "get_by_request", AsyncMock(side_effect=lookup))
    monkeypatch.setattr(crud_results, "get_history_by_id", AsyncMock(side_effect=lookup))
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(root))
    temporary = tmp_path / "downloads"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    app = FastAPI()
    app.include_router(change_results.router)
    register_exception_handlers(app)
    async def database():
        yield SimpleNamespace(rollback=AsyncMock(), close=AsyncMock(), scalar=AsyncMock(return_value=None))
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    return app, row, directory, temporary


@asynccontextmanager
async def _paused_zip_download(app, monkeypatch, url):
    loop = asyncio.get_running_loop()
    original_write = ZipFile.write
    compression_started = asyncio.Event()
    resume_compression = Event()
    compression_wait_expired = Event()

    def pause_first_write(archive, filename, arcname=None, *args, **kwargs):
        if arcname == "transition.tif":
            loop.call_soon_threadsafe(compression_started.set)
            if not resume_compression.wait(timeout=3):
                compression_wait_expired.set()
        return original_write(archive, filename, arcname, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "write", pause_first_write)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        request = asyncio.create_task(client.get(url))
        try:
            await asyncio.wait_for(compression_started.wait(), timeout=5)
            yield client, request, compression_wait_expired
        finally:
            resume_compression.set()
            await request


@pytest.mark.parametrize("url", DOWNLOAD_URLS)
def test_other_request_responds_while_zip_is_compressing(download_case, monkeypatch, url):
    app, _, _, _ = download_case

    async def exercise_download():
        async with _paused_zip_download(app, monkeypatch, url) as (client, download, wait_expired):
            probe = await asyncio.wait_for(client.get("/openapi.json"), timeout=2)
            assert probe.status_code == 200
            assert not wait_expired.is_set(), "另一个请求等到压缩解除阻塞后才获得响应"
            assert not download.done()
        assert download.result().status_code == 200

    asyncio.run(exercise_download())


def _artifact_contents(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


@pytest.mark.parametrize("url", DOWNLOAD_URLS)
def test_download_zip_preserves_persisted_files_and_cleans_temporary_archive(download_case, url):
    app, _, directory, temporary = download_case
    originals = _artifact_contents(directory)
    with TestClient(app) as client:
        response = client.get(url)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == 'attachment; filename="change-result-41.zip"'
    assert response.headers["cache-control"] == "no-store"
    with ZipFile(io.BytesIO(response.content)) as archive:
        assert set(archive.namelist()) == {"transition.tif", "visualization.png", "legend.json"}
        for filename in archive.namelist():
            assert archive.read(filename) == originals[filename]
        with rasterio.MemoryFile(archive.read("transition.tif")) as memory:
            with memory.open() as dataset:
                np.testing.assert_array_equal(dataset.read(1), [[1, 255]])
                assert dataset.nodata == 255
                assert dataset.crs.to_epsg() == 3857
                assert dataset.transform == Affine(10, 0, 100, 0, -10, 200)
    assert list(directory.parent.iterdir()) == [directory]
    assert _artifact_contents(directory) == originals
    assert list(temporary.iterdir()) == []


@pytest.mark.parametrize("url", DOWNLOAD_URLS)
def test_zip_write_failure_removes_partial_archive_without_touching_sources(download_case, monkeypatch, url):
    app, _, directory, _ = download_case
    originals = _artifact_contents(directory)
    original_write = ZipFile.write

    def fail_after_first_entry(archive, filename, arcname=None, *args, **kwargs):
        if arcname == "visualization.png":
            raise OSError(f"cannot write to {directory.parent}")
        return original_write(archive, filename, arcname, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "write", fail_after_first_entry)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(url)
    assert response.status_code == 500
    assert response.json()["message"] == "系统无法将变化结果打包为 ZIP，请联系开发人员"
    assert response.json()["data"]["error_code"] == "INTERNAL_ERROR"
    assert response.json()["data"]["reason_code"] == "CHANGE_ZIP_INTERNAL_ERROR"
    assert response.json()["data"]["trace_id"]
    assert str(directory.parent) not in response.text
    assert response.json()["data"]["status"] == "SUCCEEDED"
    assert list(directory.parent.iterdir()) == [directory]
    assert _artifact_contents(directory) == originals


@pytest.mark.parametrize("url", DOWNLOAD_URLS)
def test_interrupted_zip_transfer_removes_temporary_archive(download_case, url):
    app, _, directory, _ = download_case

    async def disconnected_client(scope, receive, send):
        async def fail_on_body(message):
            if message["type"] == "http.response.body":
                raise BrokenPipeError("client disconnected")
            await send(message)

        await app(scope, receive, fail_on_body)

    async def exercise_transfer():
        transport = httpx.ASGITransport(disconnected_client)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with pytest.raises(BrokenPipeError, match="client disconnected"):
                await client.get(url)

    asyncio.run(exercise_transfer())
    assert list(directory.parent.iterdir()) == [directory]


@pytest.mark.parametrize("url", DOWNLOAD_URLS)
def test_cancelled_zip_request_removes_archive_after_compression(download_case, monkeypatch, url):
    app, _, directory, _ = download_case

    async def exercise_cancellation():
        with pytest.raises(asyncio.CancelledError):
            async with _paused_zip_download(app, monkeypatch, url) as (_, request, wait_expired):
                assert not wait_expired.is_set()
                request.cancel()

    asyncio.run(exercise_cancellation())
    assert list(directory.parent.iterdir()) == [directory]


def test_download_requires_owner_and_complete_persisted_artifact(download_case):
    app, row, directory, _ = download_case
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=8)
    with TestClient(app) as client:
        response = client.get(DOWNLOAD_URLS[0])
    assert response.status_code == 404

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    (directory / "legend.json").unlink()
    with TestClient(app) as client:
        response = client.get(DOWNLOAD_URLS[0])
    assert response.status_code == 404
    assert list(directory.parent.glob(".change-result-*.zip")) == []


@pytest.mark.parametrize("mapping", ["RUNNING", "RECOVERY_PENDING"])
def test_current_and_history_zip_wait_for_mapping_even_if_files_exist(download_case, mapping):
    app, row, directory, _ = download_case
    row.status, row.mapping_status = "PROCESSING", mapping

    with TestClient(app) as client:
        for url in DOWNLOAD_URLS:
            response = client.get(url)
            assert response.status_code == 409
            assert response.json()["data"]["error_code"] == "CHANGE_MAPPING_PENDING"
    assert not list(directory.parent.glob(".change-result-*.zip"))


def test_zip_refuses_a_transition_raster_with_invalid_data_before_its_last_block(download_case):
    app, _, directory, _ = download_case
    codes = np.full((16, 32), 255, dtype=np.uint8)
    codes[0, 0] = 36
    with rasterio.open(
        directory / "transition.tif", "w", driver="GTiff", width=32, height=16,
        count=1, dtype="uint8", crs="EPSG:3857", transform=Affine(10, 0, 100, 0, -10, 200),
        nodata=255, tiled=True, blockxsize=16, blockysize=16,
    ) as raster:
        raster.write(codes, 1)

    with TestClient(app) as client:
        response = client.get(DOWNLOAD_URLS[1])

    assert response.status_code == 404
    assert response.json()["data"]["artifact_status"] == "UNREADABLE"
    assert not list(directory.parent.glob(".change-result-*.zip"))


@pytest.mark.parametrize("filename", ARTIFACT_FILENAMES)
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_each_download_checks_its_own_artifacts(download_case, filename, damage):
    app, _, directory, temporary = download_case
    broken = directory / filename
    if damage == "missing":
        broken.unlink()
    else:
        broken.write_bytes(b"broken result file")

    with TestClient(app) as client:
        for download in DOWNLOAD_URLS:
            response = client.get(download)
            assert response.status_code == 404
            assert str(broken) not in response.text
            for candidate in ARTIFACT_FILENAMES:
                artifact = client.get(f"{download.removesuffix('/download.zip')}/artifacts/{candidate}")
                if candidate == filename:
                    assert artifact.status_code == 404
                    assert str(broken) not in artifact.text
                else:
                    assert artifact.status_code == 200
                    assert artifact.content == (directory / candidate).read_bytes()
    assert not list(directory.parent.glob(".change-result-*.zip"))
    assert not list(temporary.iterdir())


def test_current_and_history_downloads_require_owner_and_known_artifact_name(download_case):
    app, _, _, _ = download_case
    with TestClient(app) as client:
        for download in DOWNLOAD_URLS:
            prefix = download.removesuffix("/download.zip")
            assert client.get(f"{prefix}/artifacts/unknown.tif").status_code == 404
            app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=8)
            assert client.get(download).status_code == 404
            for filename in ARTIFACT_FILENAMES:
                assert client.get(f"{prefix}/artifacts/{filename}").status_code == 404
            app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=8)


def test_current_and_history_downloads_remain_available_when_only_matrix_is_missing(download_case):
    app, row, _, _ = download_case
    row.matrix_m2 = None
    with TestClient(app) as client:
        for download in DOWNLOAD_URLS:
            assert client.get(download).status_code == 200
            for filename in ARTIFACT_FILENAMES:
                assert client.get(f"{download.removesuffix('/download.zip')}/artifacts/{filename}").status_code == 200
        for path in ("/api/change-results/history/41", "/api/change-results/history/41/report.pdf"):
            assert client.get(path).status_code == 409
