import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from zipfile import ZipFile

import httpx
import numpy as np
import pytest
import rasterio
from affine import Affine
from PIL import Image

from models.change_results import ChangeRequest, ChangeResult
from services.change.artifacts import ARTIFACT_VERSION
from services.exports.change_zip_artifacts import product
from tests.support.inference import switch_owner
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS
ZIP = "/api/exports/change-zip"
REQUEST_ID = "90f0bdba-6b7e-4a45-a078-dce12340f6d2"
ARTIFACT_FILENAMES = ("transition.tif", "visualization.png", "legend.json")
TRANSFORM = Affine(10, 0, 100, 0, -10, 200)


@pytest.fixture
def download_case(inference_env):
    env = inference_env
    matrix = [[0] * 6 for _ in range(6)]
    metadata = {
        "artifact_version": ARTIFACT_VERSION,
        "transition_geotiff": {"filename": "transition.tif", "media_type": "image/tiff"},
        "visualization_png": {"filename": "visualization.png", "media_type": "image/png"},
        "legend": {"filename": "legend.json", "media_type": "application/json"},
    }
    async def save_result():
        now = datetime.now(timezone.utc)
        async with env.sessions.begin() as db:
            row = ChangeResult(
                request_id=REQUEST_ID, user_id=env.user.id, calculation_version="fixture", grid_policy_version="fixture",
                lease_owner="fixture", phase="SUCCEEDED", status="SUCCEEDED", mapping_status="SUCCEEDED",
                started_at=now, heartbeat_at=now, calculated_at=now, matrix_m2=matrix, artifact_metadata=metadata,
            )
            db.add(row)
            await db.flush()
            db.add(ChangeRequest(request_id=REQUEST_ID, user_id=env.user.id,
                                 change_result_id=row.id, request_fingerprint="a" * 64))
            return row.id

    result_id = env.client.portal.call(save_result)
    directory = env.root / "artifacts" / str(result_id)
    directory.mkdir(parents=True)
    with rasterio.open(
        directory / "transition.tif", "w", driver="GTiff", width=2, height=1,
        count=1, dtype="uint8", crs="EPSG:3857", transform=TRANSFORM, nodata=255,
    ) as dataset:
        dataset.write(np.array([[1, 255]], dtype=np.uint8), 1)
    Image.new("RGBA", (2, 1), (230, 25, 75, 255)).save(directory / "visualization.png")
    (directory / "legend.json").write_text(
        json.dumps({"classification_scheme_version": "land-cover-6/v1",
                    "nodata_value": 255, "transitions": [{"code": 1, "color": "#e6194b"}]}),
        encoding="utf-8",
    )
    return env, result_id, directory


def _prefixes(result_id):
    return f"/api/change-results/{REQUEST_ID}", f"/api/change-results/history/{result_id}"


def _submit(env, result_id):
    return env.client.post(ZIP, json={"result_id": str(result_id)})


def _queue(env, result_id):
    response = _submit(env, result_id)
    assert response.status_code == 202, response.text
    item = response.json()["data"]
    assert item["status"] == "queued"
    return item["id"]


def _process(env):
    assert env.client.portal.call(env.client.app.state.change_zip.process_next)


def _detail(env, export_id):
    response = env.client.get(f"{ZIP}/{export_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _artifact_contents(directory):
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def test_download_zip_serves_registered_archive_without_modifying_sources(download_case):
    env, result_id, directory = download_case
    originals = _artifact_contents(directory)
    for prefix in _prefixes(result_id):
        assert env.client.get(f"{prefix}/download.zip").status_code == 409
    assert env.client.get(ZIP, params={"result_id": result_id}).json()["data"] is None

    export_id = _queue(env, result_id)
    _process(env)
    detail = _detail(env, export_id)
    assert detail["status"] == "ready", detail
    for prefix in _prefixes(result_id):
        response = env.client.get(f"{prefix}/download.zip")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/zip"
        assert response.headers["content-disposition"] == f'attachment; filename="change-result-{result_id}.zip"'
        assert response.headers["cache-control"] == "no-store"
        with ZipFile(io.BytesIO(response.content)) as archive:
            assert set(archive.namelist()) == set(ARTIFACT_FILENAMES)
            for filename in archive.namelist():
                assert archive.read(filename) == originals[filename]
            with rasterio.MemoryFile(archive.read("transition.tif")) as memory, memory.open() as dataset:
                np.testing.assert_array_equal(dataset.read(1), [[1, 255]])
                assert dataset.nodata == 255
                assert dataset.crs.to_epsg() == 3857
                assert dataset.transform == TRANSFORM
    assert _artifact_contents(directory) == originals
    assert {path.name for path in product(export_id).parent.iterdir()} == {"result.zip", "receipt.json"}


def test_zip_is_queued_before_work_and_other_requests_respond_during_compression(download_case, monkeypatch):
    env, result_id, _ = download_case
    original_open = ZipFile.open
    first_write = Event()
    resume = Event()

    def pause_first_entry(archive, name, mode="r", *args, **kwargs):
        if name == "transition.tif" and mode == "w":
            first_write.set()
            assert resume.wait(5)
        return original_open(archive, name, mode, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", pause_first_entry)
    export_id = _queue(env, result_id)
    assert not first_write.is_set()
    with ThreadPoolExecutor(max_workers=1) as executor:
        run = executor.submit(_process, env)
        try:
            assert first_write.wait(5)
            assert _detail(env, export_id)["status"] == "running"
            assert env.client.get("/openapi.json").status_code == 200
            assert env.client.post(f"{ZIP}/{export_id}/download").status_code == 409
            assert not run.done()
        finally:
            resume.set()
        run.result(timeout=5)
    assert _detail(env, export_id)["status"] == "ready"


def test_zip_write_failure_removes_partial_archive_without_touching_sources(download_case, monkeypatch):
    env, result_id, directory = download_case
    originals = _artifact_contents(directory)
    original_open = ZipFile.open

    def fail_after_first_entry(archive, name, mode="r", *args, **kwargs):
        if name == "visualization.png" and mode == "w":
            raise OSError(f"cannot write to {directory.parent}")
        return original_open(archive, name, mode, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", fail_after_first_entry)
    export_id = _queue(env, result_id)
    _process(env)
    failed = _detail(env, export_id)
    assert failed["status"] == "failed"
    assert "重新打包" in failed["reason"]
    assert str(directory.parent) not in failed["reason"]
    assert _artifact_contents(directory) == originals
    assert not list(product(export_id).parent.iterdir())
    assert env.client.post(f"{ZIP}/{export_id}/download").status_code == 409
    monkeypatch.setattr(ZipFile, "open", original_open)
    retry = _queue(env, result_id)
    assert retry != export_id
    _process(env)
    assert _detail(env, retry)["status"] == "ready"


def test_interrupted_zip_transfer_can_retry_same_registered_archive(download_case):
    env, result_id, _ = download_case
    export_id = _queue(env, result_id)
    _process(env)
    before = _detail(env, export_id)
    assert before["status"] == "ready", before

    async def disconnected_client(scope, receive, send):
        async def fail_on_body(message):
            if scope["method"] == "GET" and message["type"] == "http.response.body":
                raise BrokenPipeError("client disconnected")
            await send(message)

        await env.client.app(scope, receive, fail_on_body)

    async def disconnect_download():
        transport = httpx.ASGITransport(disconnected_client)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            grant = await client.post(f"{ZIP}/{export_id}/download")
            assert grant.status_code == 200, grant.text
            with pytest.raises(BrokenPipeError, match="client disconnected"):
                await client.get(grant.json()["data"]["url"])

    env.client.portal.call(disconnect_download)
    assert product(export_id).is_file()
    grant = env.client.post(f"{ZIP}/{export_id}/download")
    assert grant.status_code == 200, grant.text
    assert env.client.get(grant.json()["data"]["url"]).content == product(export_id).read_bytes()
    assert _detail(env, export_id)["expires_at"] == before["expires_at"]


@pytest.mark.parametrize("mapping", ["RUNNING", "RECOVERY_PENDING"])
def test_zip_submission_waits_for_mapping_even_if_files_exist(download_case, mapping):
    env, result_id, _ = download_case
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE change_results SET status='PROCESSING', mapping_status=%s WHERE id=%s", (mapping, result_id))
    response = _submit(env, result_id)
    assert response.status_code == 409, response.text
    assert response.json()["data"]["error_code"] == "CHANGE_MAPPING_PENDING"
    assert env.client.get(ZIP, params={"result_id": result_id}).json()["data"] is None


def test_worker_refuses_a_transition_raster_with_invalid_data_before_its_last_block(download_case):
    env, result_id, directory = download_case
    codes = np.full((16, 32), 255, dtype=np.uint8)
    codes[0, 0] = 36
    with rasterio.open(
        directory / "transition.tif", "w", driver="GTiff", width=32, height=16,
        count=1, dtype="uint8", crs="EPSG:3857", transform=TRANSFORM,
        nodata=255, tiled=True, blockxsize=16, blockysize=16,
    ) as raster:
        raster.write(codes, 1)
    export_id = _queue(env, result_id)
    _process(env)
    failed = _detail(env, export_id)
    assert failed["status"] == "failed"
    assert "transition.tif" in failed["reason"]
    assert not product(export_id).exists()


@pytest.mark.parametrize("filename", ARTIFACT_FILENAMES)
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_zip_and_single_downloads_check_their_own_artifacts(download_case, filename, damage):
    env, result_id, directory = download_case
    broken = directory / filename
    if damage == "missing":
        broken.unlink()
        response = _submit(env, result_id)
        assert response.status_code == 404, response.text
        assert response.json()["data"]["missing_items"] == [filename]
        assert str(broken) not in response.text
    else:
        broken.write_bytes(b"broken result file")
        export_id = _queue(env, result_id)
        _process(env)
        failed = _detail(env, export_id)
        assert failed["status"] == "failed"
        assert filename in failed["reason"]
        assert str(broken) not in failed["reason"]
        assert not product(export_id).exists()

    for prefix in _prefixes(result_id):
        for candidate in ARTIFACT_FILENAMES:
            artifact = env.client.get(f"{prefix}/artifacts/{candidate}")
            if candidate == filename:
                assert artifact.status_code == 404
                assert str(broken) not in artifact.text
            else:
                assert artifact.status_code == 200
                assert artifact.content == (directory / candidate).read_bytes()


def test_current_and_history_downloads_require_owner_and_known_artifact_name(download_case):
    env, result_id, _ = download_case
    for prefix in _prefixes(result_id):
        assert env.client.get(f"{prefix}/artifacts/unknown.tif").status_code == 404
    export_id = _queue(env, result_id)
    _process(env)
    assert _detail(env, export_id)["status"] == "ready"
    switch_owner(env)
    for prefix in _prefixes(result_id):
        assert env.client.get(f"{prefix}/download.zip").status_code == 404
        for filename in ARTIFACT_FILENAMES:
            assert env.client.get(f"{prefix}/artifacts/{filename}").status_code == 404
    assert _submit(env, result_id).status_code == 404
    assert env.client.get(f"{ZIP}/{export_id}").status_code == 404
    assert env.client.post(f"{ZIP}/{export_id}/download").status_code == 404


def test_downloads_remain_available_when_only_matrix_is_missing(download_case):
    env, result_id, _ = download_case
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE change_results SET matrix_m2=NULL WHERE id=%s", (result_id,))
    export_id = _queue(env, result_id)
    _process(env)
    assert _detail(env, export_id)["status"] == "ready"
    for prefix in _prefixes(result_id):
        assert env.client.get(f"{prefix}/download.zip").status_code == 200
        for filename in ARTIFACT_FILENAMES:
            assert env.client.get(f"{prefix}/artifacts/{filename}").status_code == 200
    for path in (f"/api/change-results/history/{result_id}", f"/api/change-results/history/{result_id}/report.pdf"):
        assert env.client.get(path).status_code == 409
