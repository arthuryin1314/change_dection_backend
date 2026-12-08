import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Barrier, Event
from zipfile import ZipFile

import fiona
import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from PIL import Image
from psycopg2.extras import Json
from pyproj import CRS
from affine import Affine
from rasterio.transform import from_origin
from shapely.geometry import Polygon, box, shape
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from inference_worker.worker import InferenceWorker
from models.binary_change_results import BinaryChangeResult
from models.inference_jobs import InferenceJob
from router.image import image_lifecycle
from scripts.ticket75_acceptance import REFERENCE, RESULTS
from scripts.ticket78_acceptance import verify_vector
from tests.model_package_fixtures import change_manifest
from tests.test_inference_worker import Containers, inference_env
from tests.worker_fixtures import GPU_IMAGE, gpu_config, zipped


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL"
)

TASKS = "/api/binary-change-tasks"
CHANGE_HISTORY = "/api/change-results/history"


def pair(env):
    after = env.root / "after.tif"
    shutil.copyfile(env.source, after)
    with rasterio.open(after, "r+") as image:
        pixels = image.read()
        pixels[:, 0, 0] = 7
        pixels[:, 3, 4] = 0
        image.write(pixels)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET capture_date='2025-01-01' WHERE id=%s", (env.image_id,))
        cursor.execute(
            "INSERT INTO images (user_id,image_name,img_path,capture_date) "
            "VALUES (%s,'后期',%s,'2025-01-01') RETURNING id",
            (env.user.id, str(after)),
        )
        after_id = cursor.fetchone()[0]
    return {"before_image_id": env.image_id, "after_image_id": after_id}


def switch_owner(env):
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO user_info (username,phone,password,is_admin) "
            "VALUES ('陌生用户','13900000061','fixture',false) RETURNING id"
        )
        env.user.id = cursor.fetchone()[0]
    env.user.is_admin = False


def register_binary(env, *, version="1.0.0", threshold=0.25, weight=b"first", model_id=None):
    manifest = change_manifest(version=version, threshold=threshold, alignment="first-grid-nearest/v1")
    package = zipped(manifest, {"adapter.py": b"fixture", "weights/model.pth": weight, "config.json": b"{}"})
    response = env.client.post(
        "/api/models/upload", data={"model_name": "二值检测"} if model_id is None else {"model_id": model_id},
        files={"file": ("change.zip", package, "application/zip")},
    )
    assert response.status_code == 200, response.text
    model = response.json()["data"]
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s",
            (GPU_IMAGE, model["version_id"]),
        )
    if model_id is None:
        path = f'/api/models/{model["model_id"]}/versions/{model["version_id"]}/production'
        response = env.client.post(path)
        assert response.status_code == 200, response.text
    return model


def submit(env, request, code=202):
    response = env.client.post(TASKS, json=request)
    assert response.status_code == code, response.text
    return response.json()["data"]


def status(env, task_id):
    response = env.client.get(f"{TASKS}/{task_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def result(env, task_id):
    response = env.client.get(f"{TASKS}/{task_id}/result")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _deletion_preview(env, history_id):
    response = env.client.post(f"{CHANGE_HISTORY}/delete-preview", json={"result_ids": [history_id]})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _confirm_deletion(env, preview):
    response = env.client.post(f"{CHANGE_HISTORY}/delete-confirm", json={
        "confirmation_token": preview["confirmation_token"],
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]


class BinaryContainers(Containers):
    def __init__(self):
        super().__init__()
        self.observed = []
        self.cleanup_started, self.cleanup_release = Event(), Event()
        self.cleanup_release.set()
        self.fail_cleanup = False

    def validate(self, manifest, image_digest, workspace, name, *, source_paths, cleanup_on_exit):
        from model_worker.runtime import RuntimeFailure

        assert not cleanup_on_exit
        weight = (workspace / "model" / "weights" / "model.pth").read_bytes()
        with rasterio.open(source_paths[0]) as first, rasterio.open(source_paths[1]) as after:
            self.observed.append((weight, manifest.threshold, first.read(1)[0, 0], after.read(1)[0, 0]))
            self.started.set()
            assert self.release.wait(10), "测试未释放容器"
            if self.failure is not None:
                raise RuntimeFailure(self.failure, "受控容器失败")
            valid = (first.read_masks() > 0).all(axis=0) & (after.read_masks() > 0).all(axis=0)
            output = workspace / "output"
            output.mkdir()
            profile = first.profile.copy()
            profile.update(count=1, nodata=255)
            with rasterio.open(output / "mask.tif", "w", **profile) as target:
                probability = {b"first": 0.5, b"second": 0.75}[weight]
                target.write(np.where(valid, int(probability >= manifest.threshold), 255).astype(np.uint8), 1)
            return {
                "shape": [first.height, first.width], "crs": str(first.crs),
                "transform": list(first.transform)[:6], "valid_pixels": int(valid.sum()),
                "histogram": {str(int(probability >= manifest.threshold)): int(valid.sum())},
            }, ""

    def cleanup(self, name):
        from model_worker.runtime import RuntimeFailure

        self.cleanup_started.set()
        assert self.cleanup_release.wait(10), "测试未释放容器清理"
        if self.fail_cleanup:
            raise RuntimeFailure("CLEANUP_FAILED", "受控清理暂不可用")
        super().cleanup(name)


def consumer(env, runtime):
    from inference_worker.worker import InferenceWorker

    return InferenceWorker(
        env.sessions, env.store, runtime, env.root / "jobs", env.root / "results",
        binary_storage_root=env.binary_root,
    )


def concurrent_submissions(env, request):
    start = Barrier(2)

    def post():
        with TestClient(env.client.app) as client:
            start.wait(timeout=10)
            return client.post(TASKS, json=request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(post), pool.submit(post)]
        responses = [future.result(timeout=10) for future in futures]
    for response in responses:
        assert response.status_code == 202, response.text
    return [response.json()["data"] for response in responses]


def test_binary_task_submission_is_owner_scoped_ordered_and_durable(inference_env):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    invalid = env.client.post(TASKS, json={**request, "after_image_id": env.image_id})
    assert invalid.status_code == 422, invalid.text

    first = env.client.post(TASKS, json=request)
    assert first.status_code == 202, first.text
    queued = first.json()["data"]
    assert queued["status"] == "QUEUED"
    task_id = queued["task_id"]
    assert env.client.post(TASKS, json=request).json()["data"]["task_id"] == task_id
    status = env.client.get(f"{TASKS}/{task_id}")
    assert status.status_code == 200, status.text
    assert status.json()["data"]["status"] == "QUEUED"
    assert env.client.get(f"{TASKS}/{task_id}/result").status_code == 404
    assert env.client.get(f"{TASKS}/history").json()["data"]["items"] == []

    reversed_request = {**request, "before_image_id": request["after_image_id"], "after_image_id": env.image_id}
    reversed_task = env.client.post(TASKS, json=reversed_request)
    assert reversed_task.status_code == 202, reversed_task.text
    assert reversed_task.json()["data"]["task_id"] != task_id

    switch_owner(env)
    assert env.client.post(TASKS, json=request).status_code == 404
    assert env.client.get(f"{TASKS}/{task_id}").status_code == 404
    assert env.client.get(f"{TASKS}/{task_id}/result").status_code == 404


def test_unified_history_paginates_across_modes_and_keeps_legacy_detail(inference_env):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    binary = submit(env, request)["task_id"]
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    legacy_matrix = [[3, 2, 0, 0, 0, 0], [2, 3, 0, 0, 0, 0]] + [[0] * 6 for _ in range(4)]
    with env.connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO change_results
                (request_id, user_id, calculation_version, grid_policy_version,
                 status, phase, submitted_inputs, lease_owner, started_at, heartbeat_at,
                 completed_at, calculated_at, created_at, before_snapshot, matrix_m2)
                VALUES ('legacy', %s, 'test', 'test', 'SUCCEEDED', 'SUCCEEDED', '{}',
                        'legacy', '2025-01-03', '2025-01-03', '2025-01-03', '2025-01-03', '2025-01-03',
                        '{"source":{"image":{"name":"旧前期"},"model":{"name":"旧模型"}}}', %s) RETURNING id""",
            (env.user.id, json.dumps(legacy_matrix)),
        )
        legacy = cursor.fetchone()[0]
    base = "/api/change-results/history"
    first = env.client.get(f"{base}/unified", params={"page_size": 1})
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert (data["total"], data["page"], data["page_size"]) == (2, 1, 1)
    assert [(item["mode"], item["result_id"]) for item in data["items"]] == [("binary", binary)]
    binary_source = data["items"][0]["source"]
    assert binary_source["model"]["name"] == "二值检测"
    assert binary_source["after"]["capture_date"] == "2025-01-01"
    second = env.client.get(f"{base}/unified", params={"page_size": 1, "page": 2}).json()["data"]
    classification = second["items"][0]
    assert (classification["mode"], classification["result_id"]) == ("classification", legacy)
    assert classification["result_status"] == "AVAILABLE"
    assert classification["model_available"] is False
    assert classification["source"]["before"] == {"name": "旧前期", "capture_date": None}
    assert classification["source"]["model"]["name"] == "旧模型"
    for mode, result_id in (("binary", binary), ("classification", legacy)):
        filtered = env.client.get(f"{base}/unified", params={"mode": mode}).json()["data"]
        assert (filtered["total"], filtered["items"][0]["result_id"]) == (1, result_id)
    assert env.client.get(f"{base}/{legacy}").json()["data"]["matrix_m2"] == legacy_matrix
    switch_owner(env)
    assert env.client.get(f"{base}/unified").json()["data"]["total"] == 0
    assert env.client.get(f"{base}/{legacy}").status_code == 404


def test_concurrent_requests_share_one_task_before_during_and_after_container_run(inference_env):
    env = inference_env
    model = register_binary(env)
    request = {**pair(env), "model_id": model["model_id"]}
    first, second = concurrent_submissions(env, request)
    task_id = first["task_id"]
    assert second["task_id"] == task_id
    assert env.client.delete(f'/api/models/{model["model_id"]}').status_code == 409

    runtime = BinaryContainers()
    runtime.release.clear()
    runtime.cleanup_release.clear()
    worker = consumer(env, runtime)
    with ThreadPoolExecutor(max_workers=1) as pool:
        potentially_running = pool.submit(asyncio.run, worker.run_once())
        try:
            assert runtime.started.wait(10)
            assert submit(env, request)["status"] == "RUNNING"
            assert submit(env, request)["task_id"] == task_id
            assert env.client.delete(f'/api/models/{model["model_id"]}').status_code == 409
            runtime.release.set()
            assert runtime.cleanup_started.wait(10)
            finalizing = submit(env, request)
            assert (finalizing["task_id"], finalizing["status"]) == (task_id, "RUNNING")
            assert env.client.delete(f'/api/models/{model["model_id"]}').status_code == 409
        finally:
            runtime.release.set()
            runtime.cleanup_release.set()
        assert potentially_running.result(timeout=10)

    assert runtime.observed == [(b"first", 0.25, 5, 7)]
    assert status(env, task_id)["status"] == "SUCCEEDED"
    assert submit(env, request, 200)["task_id"] == task_id
    assert not asyncio.run(worker.run_once())
    saved = result(env, task_id)
    assert saved["artifact"]["valid_pixels"] == 61
    response = env.client.get(saved["raster_url"])
    assert response.status_code == 200, response.text
    with rasterio.MemoryFile(response.content) as memory, memory.open() as raster:
        pixels = raster.read(1)
        assert (raster.width, raster.height, raster.nodata) == (9, 7, 255)
        assert (pixels[0, 0], pixels[1, 2], pixels[3, 4]) == (1, 255, 255)
    history = env.client.get(f"{TASKS}/history").json()["data"]
    assert history["total"] == 1
    assert history["items"][0]["task_id"] == task_id
    switch_owner(env)
    assert env.client.get(f"{TASKS}/{task_id}/result").status_code == 404
    assert env.client.get(saved["raster_url"]).status_code == 404
    assert env.client.get(f"{TASKS}/history").json()["data"]["total"] == 0


def test_production_switch_while_version_is_pinned_but_task_is_not_written(inference_env, monkeypatch):
    from router import ml_models
    from services import binary_change_tasks

    env = inference_env
    v1 = register_binary(env)
    v2 = register_binary(env, model_id=v1["model_id"], version="2.0.0", threshold=0.85, weight=b"second")
    request = {**pair(env), "model_id": v1["model_id"]}
    pinned, allow_create, switching = Event(), Event(), Event()
    resolve, lock = binary_change_tasks.resolve_binary_production, ml_models._locked_model

    async def pause_creation(db, model_id):
        resolved = await resolve(db, model_id)
        pinned.set()
        assert await asyncio.to_thread(allow_create.wait, 10), "测试未释放排队事务"
        return resolved

    async def observe_switch(db, model_id):
        switching.set()
        return await lock(db, model_id)

    monkeypatch.setattr(binary_change_tasks, "resolve_binary_production", pause_creation)
    monkeypatch.setattr(ml_models, "_locked_model", observe_switch)
    switch_url = f'/api/models/{v1["model_id"]}/versions/{v2["version_id"]}/production'
    with ThreadPoolExecutor(max_workers=2) as pool:
        submit_v1 = pool.submit(submit, env, request)
        try:
            assert pinned.wait(10)
            switch = pool.submit(env.client.post, switch_url)
            assert switching.wait(10)
        finally:
            allow_create.set()
        first = submit_v1.result(timeout=10)
        switched = switch.result(timeout=10)
        assert switched.status_code == 200, switched.text

    second = submit(env, request)
    assert first["task_id"] != second["task_id"]
    for task, version, threshold in ((first, v1, 0.25), (second, v2, 0.85)):
        assert task["source"]["model"]["version_id"] == version["version_id"]
        assert task["source"]["model"]["threshold"] == threshold
    runtime = BinaryContainers()
    worker = consumer(env, runtime)
    assert asyncio.run(worker.run_once())
    assert asyncio.run(worker.run_once())
    assert not asyncio.run(worker.run_once())
    assert runtime.observed == [(b"first", 0.25, 5, 7), (b"second", 0.85, 5, 7)]
    for task in (first, second):
        assert result(env, task["task_id"])["source"]["model"] == task["source"]["model"]
    assert env.client.get(f"{TASKS}/history").json()["data"]["total"] == 2


def test_switch_production_while_v1_is_running_does_not_change_its_weights(inference_env):
    from pypdf import PdfReader

    env = inference_env
    v1 = register_binary(env)
    v2 = register_binary(env, model_id=v1["model_id"], version="2.0.0", threshold=0.85, weight=b"second")
    request = {**pair(env), "model_id": v1["model_id"]}
    first = submit(env, request)
    runtime = BinaryContainers()
    runtime.release.clear()
    worker = consumer(env, runtime)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(asyncio.run, worker.run_once())
        try:
            assert runtime.started.wait(10)
            switch_url = f'/api/models/{v1["model_id"]}/versions/{v2["version_id"]}/production'
            switched = env.client.post(switch_url)
            assert switched.status_code == 200, switched.text
            second = submit(env, request)
            assert second["task_id"] != first["task_id"]
            assert status(env, first["task_id"])["source"]["model"]["version_id"] == v1["version_id"]
            assert status(env, first["task_id"])["status"] == "RUNNING"
        finally:
            runtime.release.set()
        assert running.result(timeout=10)
    assert asyncio.run(worker.run_once())
    assert runtime.observed == [(b"first", 0.25, 5, 7), (b"second", 0.85, 5, 7)]
    for task, version, threshold, pixel in ((first, v1, 0.25, 1), (second, v2, 0.85, 0)):
        saved = result(env, task["task_id"])
        assert saved["source"]["model"]["version_id"] == version["version_id"]
        assert saved["source"]["model"]["threshold"] == threshold
        assert saved["changed_pixels"] == (61 if pixel else 0)
        # This legacy fixture places EPSG:4528 pixels outside its projection domain.
        assert (saved["changed_area_m2"], saved["valid_area_m2"], saved["change_ratio"]) == (None, None, None)
        preview = env.client.get(saved["preview_url"])
        assert preview.status_code == 200, preview.text
        assert preview.headers["content-type"] == "image/png"
        with Image.open(BytesIO(preview.content)) as png:
            rgba = png.convert("RGBA")
            assert rgba.getpixel((0, 0)) == (pixel * 255, pixel * 255, pixel * 255, 255)
            assert rgba.getpixel((2, 1))[3] == 0
            assert rgba.getpixel((4, 3))[3] == 0
        response = env.client.get(saved["raster_url"])
        assert response.status_code == 200, response.text
        with rasterio.MemoryFile(response.content) as memory, memory.open() as raster:
            assert raster.read(1)[0, 0] == pixel
    report = env.client.get(saved["report_url"])
    assert report.status_code == 200, report.text
    assert "坐标信息无法用于面积计算" in PdfReader(BytesIO(report.content)).pages[0].extract_text()
    history = env.client.get(f"{TASKS}/history").json()["data"]
    assert {item["task_id"] for item in history["items"]} == {first["task_id"], second["task_id"]}
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE binary_change_results SET artifact=(artifact::jsonb - 'changed_pixels')::json WHERE id=%s",
                       (first["task_id"],))
    assert result(env, first["task_id"])["changed_pixels"] == 61
    switch_owner(env)
    assert env.client.get(saved["preview_url"]).status_code == 404


def seed_saved_binary_result(env, labels, crs, transform):
    from utils.content_hash import resolve_content_sha256

    sources = pair(env)
    height, width = labels.shape
    profile = dict(driver="GTiff", width=width, height=height, dtype="uint8", crs=crs, transform=transform)
    for path, channel in ((env.source, 0), (env.root / "after.tif", 2)):
        rgb = np.full((3, height, width), 30, dtype=np.uint8)
        rgb[channel] = 180
        rgb[:, labels == 255] = 0
        with rasterio.open(path, "w", count=3, nodata=0, **profile) as raster:
            raster.write(rgb)
    request = {**sources, "model_id": register_binary(env)["model_id"]}
    task_id = submit(env, request)["task_id"]
    output = env.binary_root / task_id / "binary.tif"
    output.parent.mkdir(parents=True)
    with rasterio.open(output, "w", count=1, nodata=255, **profile) as raster:
        raster.write(labels, 1)
    with env.connection.cursor() as cursor:
        # Historical results predate the saved changed_pixels field.
        cursor.execute("UPDATE binary_change_results SET artifact=%s WHERE id=%s", (Json({
            "width": width, "height": height, "crs": crs, "transform": list(transform)[:6],
            "nodata": 255, "valid_pixels": int((labels != 255).sum()), "sha256": resolve_content_sha256(output).sha256,
        }), task_id))
        cursor.execute("UPDATE inference_jobs SET status='SUCCEEDED', finished_at=now() WHERE binary_result_id=%s",
                       (task_id,))
    return task_id


@pytest.mark.parametrize("file_format, mime_type, suffix", [
    ("gpkg", "application/geopackage+sqlite3", "gpkg"),
    ("shp", "application/zip", "zip"),
])
def test_saved_binary_vector_keeps_hole_and_diagonal_single_pixels(
    inference_env, tmp_path, file_format, mime_type, suffix,
):
    env = inference_env
    labels = np.zeros((6, 7), dtype=np.uint8)
    labels[1:4, 1:4] = 1
    labels[2, 2] = 255
    labels[0, 5] = labels[1, 6] = 1
    labels[5, :] = 255
    task_id = seed_saved_binary_result(env, labels, "EPSG:6933", from_origin(100000, 3100000, 100, 100))
    response = env.client.get(f"{TASKS}/{task_id}/result/vector", params={"format": file_format})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == mime_type
    filename = f"binary-change-{task_id}.{suffix}"
    assert f'filename="{filename}"' in response.headers["content-disposition"]
    path = tmp_path / filename
    path.write_bytes(response.content)
    if file_format == "shp":
        with ZipFile(path) as archive:
            assert set(archive.namelist()) == {f"binary-change.{ext}" for ext in ("shp", "shx", "dbf", "prj", "cpg")}
            archive.extractall(tmp_path)
        path = tmp_path / "binary-change.shp"

    outer = box(100100, 3099600, 100400, 3099900)
    hole = box(100200, 3099700, 100300, 3099800)
    references = [
        Polygon(outer.exterior.coords, [hole.exterior.coords]),
        box(100500, 3099900, 100600, 3100000),
        box(100600, 3099800, 100700, 3099900),
    ]
    with fiona.open(path) as layer:
        assert CRS.from_wkt(layer.crs_wkt).equals(CRS.from_epsg(6933), ignore_axis_order=True)
        features = [(shape(row.geometry), dict(row.properties)) for row in layer]
    assert len(features) == len(references)
    for reference in references:
        [(geometry, fields)] = [(geometry, fields) for geometry, fields in features if geometry.equals(reference)]
        assert geometry.is_valid
        assert fields == {"change_typ": "检测到变化", "area_m2": pytest.approx(reference.area, abs=0.1)}


@pytest.mark.parametrize("variant", ["changed", "zero"])
def test_saved_binary_vector_matches_ticket75_reference(inference_env, tmp_path, variant):
    env = inference_env
    with rasterio.open(REFERENCE.with_name(RESULTS[variant])) as raster:
        task_id = seed_saved_binary_result(env, raster.read(1), raster.crs.to_string(), raster.transform)
    url = f"{TASKS}/{task_id}/result/vector"
    for file_format, extension in (("gpkg", "gpkg"), ("shp", "zip")):
        response = env.client.get(url, params={"format": file_format})
        assert response.status_code == 200, response.text
        path = tmp_path / f"download.{extension}"
        path.write_bytes(response.content)
        verify_vector(path, variant, file_format)


def test_binary_vector_requires_owner_and_completed_saved_raster(inference_env):
    env = inference_env
    pending = submit(env, {**pair(env), "model_id": register_binary(env)["model_id"]})
    pending_url = f"{TASKS}/{pending['task_id']}/result/vector?format=gpkg"
    response = env.client.get(pending_url)
    assert response.status_code == 404 and "任务暂无成功结果" in response.json()["message"]

    task_id = seed_saved_binary_result(env, np.ones((2, 2), dtype=np.uint8), "EPSG:6933",
                                       from_origin(100000, 3100000, 100, 100))
    vector_url = f"{TASKS}/{task_id}/result/vector"
    assert env.client.get(vector_url, params={"format": "geojson"}).status_code == 422
    (env.binary_root / task_id / "binary.tif").unlink()
    for url in (f"{TASKS}/{task_id}/result", vector_url + "?format=gpkg", vector_url + "?format=shp"):
        response = env.client.get(url)
        assert response.status_code == 409
        assert response.json()["message"] == "缺少原始结果栅格，无法导出矢量"
    for download in ("preview", "raster", "report.pdf"):
        response = env.client.get(f"{TASKS}/{task_id}/result/{download}")
        assert response.status_code == 409
        assert response.json()["message"] == "二值变化检测结果文件缺失或损坏，请重新提交"
    switch_owner(env)
    for file_format in ("gpkg", "shp"):
        response = env.client.get(vector_url, params={"format": file_format})
        assert response.status_code == 404 and "任务不存在" in response.json()["message"]


@pytest.mark.parametrize("changed_label", [1, 0])
def test_saved_binary_result_areas_exclude_nodata_holes(inference_env, changed_label):
    labels = np.zeros((10, 11), dtype=np.uint8)
    labels[:8, 0] = 255
    labels[3:5, 4] = 255
    labels[1:3, 5:9] = changed_label
    task_id = seed_saved_binary_result(inference_env, labels, "EPSG:6933", from_origin(100000, 3100000, 100, 100))

    saved = result(inference_env, task_id)
    # EPSG:6933 preserves area. The reference polygons cover 100 full 100 m squares,
    # of which the 4-by-2 rectangle contributes exactly eight hectares.
    assert saved["valid_area_m2"] == pytest.approx(1_000_000, abs=0.1)
    assert saved["changed_area_m2"] == pytest.approx(changed_label * 80_000, abs=0.1)
    assert saved["change_ratio"] == pytest.approx(changed_label * 0.08, abs=1e-7)
    assert saved["changed_pixels"] == changed_label * 8


@pytest.mark.parametrize(("crs", "transform", "changed", "valid", "ratio"), [
    # Each equal-area parallelogram covers 10,200 m² by independently applying the determinant.
    ("EPSG:6933", Affine(100, 20, 100000, 10, -100, 3100000), 10_200, 40_800, 0.25),
    # WGS84 ellipsoidal strip areas after inverse spherical Mercator; the wider
    # southern row contributes more ground area than the northern row.
    ("EPSG:3857", from_origin(100000, 6000000, 1000, 1000), 459266.8617, 1837172.7236, 0.2499856741),
])
def test_binary_result_areas_for_rotated_or_variable_scale_grids(inference_env, crs, transform, changed, valid, ratio):
    labels = np.array([[1, 0, 0], [0, 255, 255]], dtype=np.uint8)
    task_id = seed_saved_binary_result(inference_env, labels, crs, transform)

    saved = result(inference_env, task_id)
    assert saved["changed_area_m2"] == pytest.approx(changed, abs=0.1)
    assert saved["valid_area_m2"] == pytest.approx(valid, abs=0.1)
    assert saved["change_ratio"] == pytest.approx(ratio, abs=1e-8)


@pytest.mark.parametrize("changed_label", [1, 0])
def test_saved_binary_report_contains_originals_and_saved_mask_in_order(inference_env, changed_label):
    from pypdf import PdfReader

    env = inference_env
    labels = np.zeros((10, 11), dtype=np.uint8)
    labels[:8, 0] = 255
    labels[3:5, 4] = 255
    labels[1:3, 5:9] = changed_label
    task_id = seed_saved_binary_result(env, labels, "EPSG:6933", from_origin(100000, 3100000, 100, 100))
    saved = result(env, task_id)
    version = saved["source"]["model"]
    v2 = register_binary(env, model_id=version["id"], version="2.0.0", threshold=0.85, weight=b"second")
    switch_url = f'/api/models/{version["id"]}/versions/{v2["version_id"]}/production'
    assert env.client.post(switch_url).status_code == 200
    history = env.client.get(f"{TASKS}/history").json()["data"]["items"]
    assert [item["task_id"] for item in history] == [task_id]

    report = env.client.get(saved["report_url"])
    assert report.status_code == 200, report.text
    assert report.headers["content-type"] == "application/pdf"
    pages = PdfReader(BytesIO(report.content)).pages
    assert len(pages) == 1
    page = pages[0]
    text = page.extract_text()
    assert text.index("前期原图") < text.index("后期原图") < text.index("黑白变化图")
    assert "1.0.0" in text and "2.0.0" not in text
    assert {f"{changed_label * 8} 公顷", "100 公顷", f"{changed_label * 8}%"} <= set(text.splitlines())
    image_names = [args[0] for args, operation in page.get_contents().operations if operation == b"Do"]
    before, after, mask = [page.images[name].image.convert("RGB") for name in image_names]
    assert before.getpixel((2, 0))[0] > before.getpixel((2, 0))[2]
    assert after.getpixel((2, 0))[2] > after.getpixel((2, 0))[0]
    assert mask.getpixel((5, 1)) == (changed_label * 255,) * 3
    assert mask.getpixel((2, 0)) == (0, 0, 0)
    hole = mask.getpixel((4, 3))
    assert hole == mask.getpixel((0, 0))
    assert hole not in ((255, 255, 255), (0, 0, 0))
    with rasterio.open(env.root / "after.tif", "r+") as raster:
        modified = raster.read(1)
        modified[0, 1] = 240
        raster.write(modified, 1)
    assert env.client.get(saved["report_url"]).status_code == 409
    assert result(env, task_id)["changed_pixels"] == changed_label * 8
    switch_owner(env)
    assert env.client.get(saved["report_url"]).status_code == 404


@pytest.mark.parametrize("damage", ["missing", "truncated", "wrong-grid", "sidecar"])
def test_concurrent_retry_of_incomplete_result_only_runs_one_replacement(inference_env, damage):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    runtime = BinaryContainers()
    worker = consumer(env, runtime)
    first = submit(env, request)
    assert asyncio.run(worker.run_once())
    task_id = first["task_id"]
    before = result(env, task_id)
    assert submit(env, request, 200)["finished_at"] == before["finished_at"]
    assert not asyncio.run(worker.run_once())

    raster = env.binary_root / task_id / "binary.tif"
    if damage == "missing":
        raster.unlink()
    elif damage == "truncated":
        raster.write_bytes(raster.read_bytes()[:96])
    elif damage == "wrong-grid":
        with rasterio.open(raster, "r+") as replacement:
            replacement.transform = from_origin(500002, 3200000, .8, .8)
    else:
        with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False):
            with rasterio.open(raster, "r+") as replacement:
                replacement.write_mask(np.full((7, 9), 255, dtype=np.uint8))
        assert raster.with_suffix(".tif.msk").is_file()
    assert env.client.get(f"{TASKS}/{task_id}/result").status_code == 409
    old_history_id = f"binary:{task_id}"
    preview = _deletion_preview(env, old_history_id)
    assert preview["deletable_ids"] == [old_history_id]
    first_retry, second_retry = concurrent_submissions(env, request)
    assert first_retry["task_id"] == second_retry["task_id"]
    assert first_retry["task_id"] != task_id
    assert env.client.get(f"{TASKS}/{task_id}").status_code == 404
    assert not raster.parent.exists()
    assert env.client.get(f"{TASKS}/history").json()["data"]["total"] == 0
    assert asyncio.run(worker.run_once())
    assert not asyncio.run(worker.run_once())
    assert len(runtime.observed) == 2
    assert _confirm_deletion(env, preview) == {
        "deleted_ids": [],
        "skipped": [{"result_id": old_history_id, "reason": "NOT_AVAILABLE", "references": []}],
    }
    assert result(env, first_retry["task_id"])["artifact"]["valid_pixels"] == 61
    assert env.client.get(f"{TASKS}/history").json()["data"]["total"] == 1


def test_binary_history_cleanup_can_resume_and_retry_after_same_input_replacement(inference_env, monkeypatch):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    original_images = [env.source, env.root / "after.tif"]
    original_bytes = [path.read_bytes() for path in original_images]
    runtime = BinaryContainers()
    worker = consumer(env, runtime)
    old_task_id = submit(env, request)["task_id"]
    assert asyncio.run(worker.run_once())
    old_directory = env.binary_root / old_task_id
    (old_directory / "binary.tif").write_bytes(b"damaged old result")
    old_history_id = f"binary:{old_task_id}"
    preview = _deletion_preview(env, old_history_id)
    assert preview["deletable_ids"] == [old_history_id]

    committing, allow_commit = Event(), Event()
    resubmitting = Event()
    cleanup_started, allow_cleanup = Event(), Event()
    commit = AsyncSession.commit
    rmtree = shutil.rmtree
    cleanup_attempts = []

    async def pause_delete_commit(db):
        if any(isinstance(row, BinaryChangeResult) and row.id == old_task_id for row in db.deleted):
            committing.set()
            assert await asyncio.to_thread(allow_commit.wait, 10), "测试未释放删除事务"
        await commit(db)

    def observe_submission(http_request):
        if http_request.method == "POST" and http_request.url.path == TASKS:
            resubmitting.set()

    def pause_first_cleanup(path, *args, **kwargs):
        if Path(path) == old_directory:
            cleanup_attempts.append(path)
            if len(cleanup_attempts) == 1:
                cleanup_started.set()
                assert allow_cleanup.wait(15), "测试未释放旧成果清理"
                raise PermissionError("模拟旧成果文件暂时被占用")
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "commit", pause_delete_commit)
    monkeypatch.setattr(shutil, "rmtree", pause_first_cleanup)
    monkeypatch.setattr(image_lifecycle.upload_sessions, "TMP_UPLOAD_DIR", env.root / "isolated-tmp-uploads")
    env.client.event_hooks["request"].append(observe_submission)
    with ThreadPoolExecutor(max_workers=2) as pool:
        deletion = pool.submit(_confirm_deletion, env, preview)
        try:
            assert committing.wait(10)
            rerun = pool.submit(submit, env, request)
            assert resubmitting.wait(10)
            allow_commit.set()
            assert cleanup_started.wait(10)
            assert not deletion.done()
            replacement_id = rerun.result(timeout=10)["task_id"]
            assert replacement_id != old_task_id
            assert env.client.get(f"{TASKS}/{old_task_id}").status_code == 404
            assert old_directory.is_dir()
            assert asyncio.run(worker.run_once())
            saved = result(env, replacement_id)
            download = env.client.get(saved["raster_url"])
            assert download.status_code == 200, download.text
            raster_sha256 = sha256(download.content).hexdigest()
        finally:
            allow_commit.set()
            allow_cleanup.set()
        assert deletion.result(timeout=10) == {"deleted_ids": [old_history_id], "skipped": []}
    assert old_directory.is_dir()

    asyncio.run(image_lifecycle.retry_pending_cleanup())
    assert len(cleanup_attempts) == 2
    assert not old_directory.exists()
    assert result(env, replacement_id) == saved
    downloaded_again = env.client.get(saved["raster_url"])
    assert downloaded_again.status_code == 200, downloaded_again.text
    assert sha256(downloaded_again.content).hexdigest() == raster_sha256
    assert [path.read_bytes() for path in original_images] == original_bytes
    history = env.client.get(f"{CHANGE_HISTORY}/unified", params={"mode": "binary"}).json()["data"]
    assert [item["result_id"] for item in history["items"]] == [replacement_id]
    assert submit(env, request, 200)["task_id"] == replacement_id
    assert not asyncio.run(worker.run_once())
    assert len(runtime.observed) == 2

    switch_owner(env)
    assert env.client.get(saved["raster_url"]).status_code == 404
    assert env.client.post(TASKS, json=request).status_code == 404
    assert _deletion_preview(env, f"binary:{replacement_id}") == {
        "deletable_ids": [],
        "excluded": [{"result_id": f"binary:{replacement_id}", "reason": "NOT_AVAILABLE", "references": []}],
        "confirmation_token": None,
    }


def test_worker_recovery_skips_finished_binary_task_deleted_after_initial_scan(inference_env):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    task_id = submit(env, request)["task_id"]
    runtime = BinaryContainers()
    runtime.release.clear()
    scanned, resume = Event(), Event()
    first_session = True

    @asynccontextmanager
    async def paused_sessions():
        nonlocal first_session
        pause = first_session
        first_session = False
        async with env.sessions() as db:
            yield db
        if pause:
            scanned.set()
            assert await asyncio.to_thread(resume.wait, 10), "测试未释放 Worker 恢复"

    recovery_runtime = BinaryContainers()
    recovering = InferenceWorker(paused_sessions, env.store, recovery_runtime, env.root / "jobs", env.root / "results",
                                 binary_storage_root=env.binary_root)
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(asyncio.run, consumer(env, runtime).run_once())
        try:
            assert runtime.started.wait(10)
            recovery = pool.submit(asyncio.run, recovering.recover())
            assert scanned.wait(10)
            runtime.release.set()
            assert running.result(timeout=10)
            history_id = f"binary:{task_id}"
            preview = _deletion_preview(env, history_id)
            assert _confirm_deletion(env, preview)["deleted_ids"] == [history_id]
        finally:
            runtime.release.set()
            resume.set()
        recovery.result(timeout=10)
    assert env.client.get(f"{TASKS}/{task_id}").status_code == 404
    assert not recovery_runtime.cleaned


def test_worker_handles_binary_history_deleted_before_publish_acknowledgement(inference_env):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    task_id = submit(env, request)["task_id"]
    committed, allow_exception = Event(), Event()

    class Database(AsyncSession):
        async def commit(self):
            publishing = any(isinstance(row, InferenceJob) and row.status == "SUCCEEDED"
                             for row in self.identity_map.values())
            await super().commit()
            if publishing:
                committed.set()
                assert await asyncio.to_thread(allow_exception.wait, 10), "测试未释放 Worker 发布确认"
                raise OSError("模拟 Worker 发布事务确认丢失")

    sessions = async_sessionmaker(env.sessions.kw["bind"], class_=Database, expire_on_commit=False)
    runtime = BinaryContainers()
    worker = InferenceWorker(sessions, env.store, runtime, env.root / "jobs", env.root / "results",
                             binary_storage_root=env.binary_root)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(asyncio.run, worker.run_once())
        try:
            assert committed.wait(10)
            history_id = f"binary:{task_id}"
            preview = _deletion_preview(env, history_id)
            assert _confirm_deletion(env, preview)["deleted_ids"] == [history_id]
        finally:
            allow_exception.set()
        assert running.result(timeout=10)
    assert env.client.get(f"{TASKS}/{task_id}").status_code == 404
    assert len(runtime.cleaned) == 1


@pytest.mark.parametrize("committed", [False, True])
def test_binary_history_cleanup_recovery_respects_the_database_commit(inference_env, monkeypatch, committed):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    task_id = submit(env, request)["task_id"]
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    raster_url = result(env, task_id)["raster_url"]
    raster_path = env.binary_root / task_id / "binary.tif"
    raster_bytes = raster_path.read_bytes()
    preview = _deletion_preview(env, f"binary:{task_id}")
    commit = AsyncSession.commit

    async def interrupt_delete_commit(db):
        if committed:
            await commit(db)
        raise OSError("模拟删除事务提交结果未返回")

    monkeypatch.setattr(image_lifecycle.upload_sessions, "TMP_UPLOAD_DIR", env.root / "isolated-tmp-uploads")
    with monkeypatch.context() as failure:
        failure.setattr(AsyncSession, "commit", interrupt_delete_commit)
        with pytest.raises(OSError, match="模拟删除事务提交结果未返回"):
            _confirm_deletion(env, preview)

    assert raster_path.read_bytes() == raster_bytes
    asyncio.run(image_lifecycle.recover_cleanup_operations(env.sessions))
    assert not list(image_lifecycle.OPERATION_DIR.glob("*.json"))
    response = env.client.get(raster_url)
    if committed:
        assert response.status_code == 404, response.text
        assert not raster_path.parent.exists()
    else:
        assert response.status_code == 200, response.text
        assert response.content == raster_bytes


def test_changing_input_bytes_or_image_record_breaks_reuse(inference_env):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    runtime = BinaryContainers()
    worker = consumer(env, runtime)
    first = submit(env, request)
    assert asyncio.run(worker.run_once())

    with rasterio.open(env.source, "r+") as image:
        pixels = image.read()
        pixels[:, 0, 0] = 9
        image.write(pixels)
    changed = submit(env, request)
    assert changed["task_id"] != first["task_id"]
    assert asyncio.run(worker.run_once())
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO images (user_id,image_name,img_path,capture_date) "
            "VALUES (%s,'同内容的新记录',%s,'2025-01-01') RETURNING id",
            (env.user.id, str(env.source)),
        )
        replacement_id = cursor.fetchone()[0]
    replaced = submit(env, {**request, "before_image_id": replacement_id})
    assert replaced["task_id"] not in {first["task_id"], changed["task_id"]}
    assert asyncio.run(worker.run_once())
    assert [run[2] for run in runtime.observed] == [5, 9, 9]


def test_no_common_valid_pixels_reports_reselection_without_success_history(inference_env):
    env = inference_env
    model = register_binary(env)
    request = {**pair(env), "model_id": model["model_id"]}
    task_id = submit(env, request)["task_id"]
    runtime = BinaryContainers()
    runtime.failure = "NO_COMMON_VALID_PIXELS"
    assert asyncio.run(consumer(env, runtime).run_once())
    failed = status(env, task_id)
    assert failed["status"] == "FAILED"
    assert failed["failure"]["code"] == "NO_COMMON_VALID_PIXELS"
    assert "重新选择" in failed["failure"]["message"]
    assert env.client.get(f"{TASKS}/history").json()["data"]["total"] == 0
    assert env.client.delete(f'/api/models/{model["model_id"]}').status_code == 200
    assert status(env, task_id)["failure"] == failed["failure"]


@pytest.mark.parametrize("checks", [["crs", "shape"], ["private/token=do-not-log"], None])
def test_binary_alignment_diagnostic_survives_worker_cleanup_without_reaching_task_api(
    inference_env, monkeypatch, caplog, checks,
):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime

    env = inference_env
    model = register_binary(env)
    request = {**pair(env), "model_id": model["model_id"]}
    task_id = submit(env, request)["task_id"]
    env.user.is_admin = False
    profile = gpu_config()["profiles"][0]
    profile.update(framework={"name": "pytorch", "version": "2.5"}, cuda=None)
    runtime = DockerRuntime(WorkerConfig.model_validate({"profiles": [profile]}))
    code = "ALIGNMENT_VALIDATION_FAILED"
    legacy_message = "private/token=do-not-log"
    diagnostic = {"code": code, "message": legacy_message}
    if checks is not None:
        diagnostic.update(source="after", checks=checks, internal_path="/private/input.tif")

    def docker(arguments, **kwargs):
        command = arguments[1:3]
        if command == ["image", "inspect"]:
            stdout, stderr = json.dumps([{"Id": GPU_IMAGE}]), ""
        elif command[0] == "inspect":
            stdout = '[{"State":{"Running":false,"OOMKilled":false,"ExitCode":5}}]'
            stderr = ""
        elif command[0] == "logs":
            preceding = json.dumps({"code": code, "source": "before", "checks": ["transform"]})
            stdout, stderr = preceding + "\n" + legacy_message, json.dumps(diagnostic)
        else:
            assert command[0] in {"create", "start", "container", "rm"}, arguments
            stdout, stderr = "", ""
        return subprocess.CompletedProcess(arguments, 0, stdout, stderr)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", docker)
        assert asyncio.run(consumer(env, runtime).run_once())
    public_failure = {"code": code, "message": "两期影像对齐校验失败，请联系管理员"}
    expected = {"source": "after", "checks": ["crs", "shape"]} if checks == ["crs", "shape"] else None
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT id, failure FROM inference_jobs WHERE binary_result_id=%s", (task_id,))
        job_id, failure = cursor.fetchone()
        assert failure == {**public_failure, "alignment": expected}
        # Older stored text must also pass through the same public message mapping.
        legacy = {**failure, "message": legacy_message}
        cursor.execute("UPDATE inference_jobs SET failure=%s WHERE id=%s", (Json(legacy), job_id))
    assert not list((env.root / "jobs").iterdir())
    assert status(env, task_id)["failure"] == public_failure
    records = [record.getMessage() for record in caplog.records if record.name == "inference_worker.worker"]
    assert len(records) == 1
    assert json.loads(records[0].removeprefix("二值对齐校验失败 ")) == {
        "job_id": job_id, "code": code, "alignment": expected,
    }
    retry = submit(env, request)
    assert retry["task_id"] == task_id and retry["failure"] is None


@pytest.mark.parametrize("code", ["ENVIRONMENT_NOT_APPROVED", "IMAGE_MISSING", "IMAGE_CHANGED"])
def test_binary_status_explains_unavailable_deployment_while_protecting_old_messages(inference_env, code):
    from model_worker.runtime import RuntimeFailure

    env = inference_env
    model = register_binary(env)
    task_id = submit(env, {**pair(env), "model_id": model["model_id"]})["task_id"]
    env.user.is_admin = False

    class MissingRuntime(BinaryContainers):
        def prepare_inference(self, manifest, dependency_sha256, image_digest):
            raise RuntimeFailure(code, "内部镜像及批准项标识")

    assert asyncio.run(consumer(env, MissingRuntime()).run_once())
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT failure FROM inference_jobs WHERE binary_result_id=%s", (task_id,))
        failure = cursor.fetchone()[0]
        cursor.execute("UPDATE inference_jobs SET failure=%s WHERE binary_result_id=%s",
                       (Json({"code": code, "message": "旧版内部镜像及批准项标识"}), task_id))
    message = {
        "ENVIRONMENT_NOT_APPROVED": "当前服务未配置该模型所需运行环境，请联系管理员",
        "IMAGE_MISSING": "当前服务缺少该模型所需运行镜像，请联系管理员",
        "IMAGE_CHANGED": "当前服务的模型运行镜像与已验证版本不一致，请联系管理员",
    }[code]
    assert failure == status(env, task_id)["failure"] == {"code": code, "message": message}


@pytest.mark.parametrize("other_success", [False, True])
def test_timed_out_task_protects_model_until_worker_confirms_cleanup(inference_env, other_success):
    from model_worker.runtime import RuntimeFailure

    env = inference_env
    model = register_binary(env)
    request = {**pair(env), "model_id": model["model_id"]}
    runtime = BinaryContainers()
    worker = consumer(env, runtime)
    if other_success:
        reversed_request = {**request, "before_image_id": request["after_image_id"], "after_image_id": request["before_image_id"]}
        other_id = submit(env, reversed_request)["task_id"]
        assert asyncio.run(worker.run_once())

    task_id = submit(env, request)["task_id"]
    model_url = f'/api/models/{model["model_id"]}'
    runtime.failure = "TIMEOUT"
    runtime.fail_cleanup = True
    try:
        asyncio.run(worker.run_once())
    except RuntimeFailure as error:
        assert error.code == "CLEANUP_FAILED"
    failed = status(env, task_id)
    assert failed["status"] == "TIMEOUT"
    assert failed["failure"]["code"] == "TIMEOUT"
    assert failed["cleanup_pending"]
    assert submit(env, request, 200)["task_id"] == task_id
    blocked = env.client.delete(model_url)
    assert blocked.status_code == 409, blocked.text
    expected = [{"record_type": "binary_change_cleanup_pending", "count": 1}]
    if other_success:
        expected.append({"record_type": "binary_change_history", "count": 1})
    assert blocked.json()["data"]["versions"] == [{
        "version_id": model["version_id"], "version": "1.0.0",
        "accounts": [{"scope": "self", "records": expected}],
        "system_records": [],
    }]
    assert env.client.get(f"{TASKS}/history").json()["data"]["total"] == int(other_success)

    runtime.fail_cleanup = False
    asyncio.run(worker.recover())
    recovered = status(env, task_id)
    assert recovered["failure"] == failed["failure"]
    assert not recovered["cleanup_pending"]
    deletion = env.client.delete(model_url)
    assert deletion.status_code == (409 if other_success else 200), deletion.text
    assert status(env, task_id)["failure"] == failed["failure"]
    if other_success:
        assert deletion.json()["data"]["versions"][0]["accounts"] == [{
            "scope": "self", "records": [{"record_type": "binary_change_history", "count": 1}],
        }]
        assert result(env, other_id)["source"]["model"]["version_id"] == model["version_id"]
        retry = submit(env, request)
        assert retry["task_id"] == task_id
        assert retry["status"] == "QUEUED"
        assert retry["failure"] is None
        assert retry["started_at"] is None
        assert retry["finished_at"] is None
        runtime.failure = None
        assert asyncio.run(worker.run_once())
        assert result(env, task_id)["source"]["model"]["version_id"] == model["version_id"]


def test_account_closure_keeps_version_protected_until_failed_container_is_cleaned(inference_env, monkeypatch):
    from model_worker.runtime import RuntimeFailure
    from router.image import image_lifecycle

    env = inference_env
    model = register_binary(env)
    request = {**pair(env), "model_id": model["model_id"]}
    operations = env.root / "operations"
    operations.mkdir()
    monkeypatch.setattr(image_lifecycle, "IMAGE_DIR", env.root)
    monkeypatch.setattr(image_lifecycle, "OPERATION_DIR", operations)
    task_id = submit(env, request)["task_id"]
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    runtime.fail_cleanup = True
    worker = consumer(env, runtime)
    try:
        asyncio.run(worker.run_once())
    except RuntimeFailure as error:
        assert error.code == "CLEANUP_FAILED"
    assert status(env, task_id)["cleanup_pending"]

    closed = env.client.delete("/api/users/deleteUser")
    assert closed.status_code == 409, closed.text
    assert env.source.is_file()
    assert env.client.delete(f'/api/models/{model["model_id"]}').status_code == 409

    runtime.fail_cleanup = False
    asyncio.run(worker.recover())
    assert status(env, task_id)["status"] == "TIMEOUT"
    closed = env.client.delete("/api/users/deleteUser")
    assert closed.status_code == 200, closed.text
    assert env.client.get(f"{TASKS}/{task_id}").status_code == 404


def test_restart_after_account_closure_cleans_only_its_saved_binary_results(inference_env, monkeypatch):
    from router.image import image_lifecycle

    env = inference_env
    model = register_binary(env)
    owner_id = env.user.id
    request = {**pair(env), "model_id": model["model_id"]}
    owned_task = submit(env, request)["task_id"]
    runtime = BinaryContainers()
    worker = consumer(env, runtime)
    assert asyncio.run(worker.run_once())
    owned_result = env.binary_root / owned_task / "binary.tif"

    switch_owner(env)
    other_user_id = env.user.id
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO images (user_id,image_name,img_path) "
            "SELECT %s,image_name,img_path FROM images WHERE user_id=%s ORDER BY id RETURNING id",
            (other_user_id, owner_id),
        )
        before_id, after_id = (row[0] for row in cursor.fetchall())
    other_task = submit(env, {**request, "before_image_id": before_id, "after_image_id": after_id})["task_id"]
    assert asyncio.run(worker.run_once())
    other_result = env.binary_root / other_task / "binary.tif"

    operations = env.root / "operations"
    operations.mkdir()
    monkeypatch.setattr(image_lifecycle, "OPERATION_DIR", operations)
    monkeypatch.setattr(image_lifecycle.upload_sessions, "TMP_UPLOAD_DIR", env.root / "isolated-tmp-uploads")

    async def interrupted_cleanup(operation_id):
        raise OSError("模拟注销事务提交后进程退出")

    env.user.id = owner_id
    with env.connection.cursor() as cursor:
        cursor.execute("DELETE FROM images WHERE user_id=%s", (owner_id,))
    with monkeypatch.context() as failure:
        failure.setattr(image_lifecycle, "finish_cleanup", interrupted_cleanup)
        closed = env.client.delete("/api/users/deleteUser")
    assert closed.status_code == 200, closed.text
    assert env.client.get(f"{TASKS}/{owned_task}/result").status_code == 404
    assert owned_result.is_file()
    assert list(operations.glob("*.json"))

    asyncio.run(image_lifecycle.recover_cleanup_operations(env.sessions))
    assert not owned_result.parent.exists()
    assert not list(operations.glob("*.json"))
    assert other_result.is_file()
    env.user.id = other_user_id
    assert result(env, other_task)["status"] == "SUCCEEDED"
