"""Classification comparison through the production queue and saved-history APIs."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier
import time
from uuid import uuid4
from zipfile import ZipFile

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from inference_worker.worker import InferenceWorker
from services.change import orchestration as change_orchestration
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import Containers, register
from tests.support.worker_fixtures import GPU_IMAGE, gpu_package
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS
RESULTS = "/api/change-results"


class ComparisonContainers(Containers):
    def validate(self, manifest, image_digest, workspace, name, *, source_path, cleanup_on_exit):
        report, message = super().validate(manifest, image_digest, workspace, name,
                                           source_path=source_path, cleanup_on_exit=cleanup_on_exit)
        with rasterio.open(source_path) as source, rasterio.open(workspace / "output" / "mask.tif", "r+") as output:
            pixels = output.read(1)
            source_pixels = source.read(1)
            pixels[0, :2] = (0, 1) if source_pixels[0, 0] == 5 else (1, 0)
            output.write(pixels, 1)
        return report, message


def _result(env, request_id, *, status_code=200):
    deadline = time.monotonic() + 8
    while True:
        response = env.client.get(f"{RESULTS}/{request_id}")
        if response.status_code == status_code:
            return response.json()["data"]
        assert response.status_code == 202, response.text
        assert time.monotonic() < deadline, response.text
        time.sleep(0.05)


@pytest.fixture
def comparison_env(inference_env, monkeypatch):
    env = inference_env
    monkeypatch.setattr(change_orchestration, "AsyncSessionLocal", env.sessions)
    monkeypatch.setattr(change_orchestration, "ARTIFACT_ROOT", env.binary_root.parent)
    monkeypatch.setattr(change_orchestration, "SNAPSHOT_ROOT", env.root / "snapshots")
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = from_origin(121, 32, 0.00001, 0.00001)
    return env


def test_model_delete_waits_for_active_comparison_after_failed_source_jobs_release_version(comparison_env, monkeypatch):
    from router.change import routes as change_results

    env = comparison_env
    scheduled = []
    monkeypatch.setattr(change_results, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    model = register(env)
    request_id = str(uuid4())
    request = {"request_id": request_id, "model_id": model["model_id"], **pair(env)}
    created = env.client.post(RESULTS, json=request)
    assert created.status_code == 202, created.text

    runtime = Containers()
    runtime.failure = "NONZERO_EXIT"
    worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    assert asyncio.run(worker.run_once())
    assert asyncio.run(worker.run_once())
    assert not asyncio.run(worker.run_once())
    pending = env.client.get(f"{RESULTS}/{request_id}")
    assert pending.status_code == 202, pending.text

    model_path = f"/api/models/{model['model_id']}"
    blocked = env.client.delete(model_path)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["versions"] == [{
        "version_id": model["version_id"], "version": "1.0.0",
        "accounts": [{"scope": "self", "records": [
            {"record_type": "classification_comparison_task", "status": "PROCESSING", "count": 1},
        ]}],
        "system_records": [],
    }]

    [orchestration] = scheduled
    asyncio.run(change_orchestration.run_change_orchestration(*orchestration))
    failed = env.client.get(f"{RESULTS}/{request_id}")
    assert failed.json()["data"]["status"] == "FAILED", failed.text
    deleted = env.client.delete(model_path)
    assert deleted.status_code == 200, deleted.text


def test_comparison_reuses_production_classification_and_saves_spatial_swap_and_zero_result(comparison_env):
    env = comparison_env
    model = register(env)
    model_id = model["model_id"]
    images = pair(env)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET resolution=0.8 WHERE id=%s", (images["before_image_id"],))
    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    cached = env.client.post("/api/identification-results", json={"image_id": images["before_image_id"], "model_id": model_id})
    assert cached.status_code == 202, cached.text
    assert asyncio.run(worker.run_once())

    request = {"request_id": str(uuid4()), "model_id": model_id, **images}
    rejected = env.client.post(RESULTS, json={**request, "after_image_id": images["before_image_id"]})
    assert rejected.status_code == 422 and "不同的影像记录" in rejected.text
    created = env.client.post(RESULTS, json=request)
    assert created.status_code == 202, created.text
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE images SET image_name='修改后的影像名称', resolution=2 WHERE id=%s",
            (images["before_image_id"],),
        )
    deadline = time.monotonic() + 8
    while True:
        pending = env.client.get(f"{RESULTS}/{request['request_id']}")
        assert pending.status_code == 202, pending.text
        if pending.json()["data"]["phase"] == "ENSURING_AFTER":
            break
        assert time.monotonic() < deadline, pending.text
        time.sleep(0.01)
    time.sleep(0.3)
    still_queued = env.client.get(f"{RESULTS}/{request['request_id']}")
    assert still_queued.status_code == 202, still_queued.text
    assert asyncio.run(worker.run_once())
    assert not asyncio.run(worker.run_once())
    env.user.is_admin = False
    saved = _result(env, request["request_id"])
    assert saved["periods"]["before"]["result_id"] == cached.json()["data"]["result_id"]
    assert saved["before"]["source"]["model"]["version_id"] == model["version_id"]
    assert saved["before"]["source"]["image"]["name"] == "真实影像"
    assert saved["before"]["source"]["image"]["capture_date"] == "2025-01-01"
    assert saved["before"]["source"]["image"]["resolution"] == "0.8000"
    assert saved["after"]["source"]["image"]["capture_date"] == "2025-01-01"
    matrix = np.asarray(saved["matrix_m2"])
    assert matrix.shape == (6, 6)
    assert matrix[0, 1] > 0 and matrix[1, 0] > 0
    assert matrix.sum(axis=0) == pytest.approx(matrix.sum(axis=1))
    assert env.client.get(f"{RESULTS}/history/{saved['result_id']}/download.zip").status_code == 200

    with env.connection.cursor() as cursor:
        cursor.execute("INSERT INTO images (user_id,image_name,img_path,capture_date) "
                       "VALUES (%s,'同内容另一条记录',%s,'2025-01-01') RETURNING id", (env.user.id, str(env.source)))
        distinct_id = cursor.fetchone()[0]
    zero_request = {**request, "request_id": str(uuid4()), "after_image_id": distinct_id}
    zero_created = env.client.post(RESULTS, json=zero_request)
    assert zero_created.status_code == 202, zero_created.text
    zero = _result(env, zero_request["request_id"])
    assert not asyncio.run(worker.run_once())
    assert not np.count_nonzero(np.triu(zero["matrix_m2"], 1))
    assert not np.count_nonzero(np.tril(zero["matrix_m2"], -1))
    assert zero["after"]["source"]["image"]["name"] == "同内容另一条记录"
    assert zero["after"]["source_image_id"] == distinct_id
    history = env.client.get(f"{RESULTS}/history/unified", params={"mode": "classification"}).json()["data"]
    assert {item["result_id"] for item in history["items"]} == {saved["result_id"], zero["result_id"]}
    assert all(item["model_available"] for item in history["items"])
    old_list = env.client.get(f"{RESULTS}/history").json()["data"]["items"]
    assert all(item["model_available"] for item in old_list)
    detail = env.client.get(f"{RESULTS}/history/{saved['result_id']}").json()["data"]
    for row in (saved, detail, *old_list):
        for period in ("before", "after"):
            snapshot = row[period]
            assert snapshot["source_model_id"] == model_id
            assert set(snapshot["source"]["model"]) == {"id", "name", "version", "version_id"}
            assert "weight_content_sha256" not in snapshot
            assert "package_sha256" not in snapshot["inference_parameters"]

    replay = env.client.post(RESULTS, json=request)
    assert replay.status_code == 202, replay.text
    assert replay.json()["data"] == saved
    conflict = env.client.post(RESULTS, json={**request, "after_image_id": images["before_image_id"]})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"

    env.user.id += 1_000_000
    assert env.client.get(f"{RESULTS}/{request['request_id']}").status_code == 404
    assert env.client.get(f"{RESULTS}/history/{saved['result_id']}").status_code == 404


def test_postgres_concurrent_submission_claims_once_at_application_boundary(comparison_env, monkeypatch):
    from router.change import routes as change_results

    env = comparison_env
    scheduled = []
    monkeypatch.setattr(change_results, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    request_ids = [str(uuid4()), str(uuid4())]
    payload = {"model_id": register(env)["model_id"], **pair(env)}
    start = Barrier(2, timeout=10)

    def submit_concurrently(request_id):
        start.wait()
        return env.client.post(RESULTS, json={**payload, "request_id": request_id})

    with ThreadPoolExecutor(max_workers=2) as callers:
        first, second = callers.map(submit_concurrently, request_ids)
    assert [first.status_code, second.status_code] == [202, 202], (first.text, second.text)
    assert len(scheduled) == 1
    result_ids = [env.client.get(f"{RESULTS}/{request_id}").json()["data"]["result_id"]
                  for request_id in request_ids]
    assert result_ids[0] == result_ids[1] == scheduled[0][0]


def test_history_deletion_removes_only_the_confirmed_records_files_and_job(comparison_env):
    env = comparison_env
    model = register(env)
    images = pair(env)
    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    request = {"request_id": str(uuid4()), "model_id": model["model_id"], **images}
    assert env.client.post(RESULTS, json=request).status_code == 202
    assert asyncio.run(worker.run_once())
    assert asyncio.run(worker.run_once())
    saved = _result(env, request["request_id"])
    reverse = {**request, "request_id": str(uuid4()), "before_image_id": images["after_image_id"],
               "after_image_id": images["before_image_id"]}
    assert env.client.post(RESULTS, json=reverse).status_code == 202
    shared = _result(env, reverse["request_id"])

    comparison_history = f"{RESULTS}/history"
    identification_history = "/api/identification-results/history"
    result_ids = {period: saved["periods"][period]["result_id"] for period in ("before", "after")}
    assert shared["periods"]["before"]["result_id"] == result_ids["after"]
    assert shared["periods"]["after"]["result_id"] == result_ids["before"]
    result_dirs = {period: env.root / "results" / value for period, value in result_ids.items()}
    original_files = [env.source, env.root / "after.tif"]
    result_files = [path / name for path in result_dirs.values() for name in ("classes.tif", "valid_mask.tif")]
    expected = {path: path.read_bytes() for path in [*original_files, *result_files]}
    artifact_root = env.binary_root.parent
    saved_artifacts = artifact_root / str(saved["result_id"])
    shared_artifacts = artifact_root / str(shared["result_id"])
    shared_transition = (shared_artifacts / "transition.tif").read_bytes()
    assert (saved_artifacts / "transition.tif").is_file()
    binary_request = {**images, "model_id": register_binary(env)["model_id"]}
    binary_worker = consumer(env, BinaryContainers())
    chosen_binary = submit(env, binary_request)["task_id"]
    for malformed_id in (True, str(saved["result_id"]), chosen_binary, "binary:abc", "binary:../" + chosen_binary):
        response = env.client.post(f"{comparison_history}/delete-preview", json={"result_ids": [malformed_id]})
        assert response.status_code == 422, response.text
    reverse_binary = {**binary_request, "before_image_id": images["after_image_id"],
                      "after_image_id": images["before_image_id"]}
    kept_binary = submit(env, reverse_binary)["task_id"]
    assert asyncio.run(binary_worker.run_once())
    assert asyncio.run(binary_worker.run_once())
    kept_raster_url = f"{TASKS}/{kept_binary}/result/raster"
    retained_raster = env.client.get(kept_raster_url)
    assert retained_raster.status_code == 200, retained_raster.text

    def delete(history, *result_ids):
        preview = env.client.post(f"{history}/delete-preview", json={"result_ids": list(result_ids)})
        assert preview.status_code == 200, preview.text
        assert preview.json()["data"]["deletable_ids"] == list(result_ids)
        response = env.client.post(f"{history}/delete-confirm", json={
            "confirmation_token": preview.json()["data"]["confirmation_token"],
        })
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {"deleted_ids": list(result_ids), "skipped": []}

    delete(comparison_history, f"binary:{chosen_binary}", saved["result_id"])
    assert not saved_artifacts.exists()
    assert not (env.binary_root / chosen_binary).exists()
    assert env.client.get(f"{TASKS}/{chosen_binary}/result").status_code == 404
    assert env.client.get(kept_raster_url).content == retained_raster.content
    assert env.client.get(f"{comparison_history}/{saved['result_id']}").status_code == 404
    assert env.client.get(f"{RESULTS}/{request['request_id']}").status_code == 404
    assert (shared_artifacts / "transition.tif").read_bytes() == shared_transition
    assert {path: path.read_bytes() for path in expected} == expected
    for result_id in result_ids.values():
        assert env.client.get(f"{identification_history}/{result_id}").status_code == 200

    delete(comparison_history, shared["result_id"])
    delete(identification_history, result_ids["before"])
    assert not result_dirs["before"].exists()
    remaining = {path: content for path, content in expected.items() if path.parent != result_dirs["before"]}
    assert {path: path.read_bytes() for path in remaining} == remaining
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT result_id FROM inference_jobs WHERE result_id = ANY(%s)", (list(result_ids.values()),))
        assert cursor.fetchall() == [(result_ids["after"],)]


def test_comparison_preserves_a_hole_in_only_one_period_in_saved_transition(comparison_env):
    env = comparison_env

    class HoleContainers(Containers):
        def validate(self, manifest, image_digest, workspace, name, *, source_path, cleanup_on_exit):
            report, message = super().validate(manifest, image_digest, workspace, name,
                                               source_path=source_path, cleanup_on_exit=cleanup_on_exit)
            with rasterio.open(source_path) as source:
                is_after = source.read(1)[0, 0] == 7
            if is_after:
                with rasterio.open(workspace / "output" / "mask.tif", "r+") as output:
                    values = output.read(1)
                    region = values[2:5, 3:6]
                    region[region != 255] = 3
                    output.write(values, 1)
            return report, message

    model = register(env)
    request_id = str(uuid4())
    created = env.client.post(RESULTS, json={"request_id": request_id, "model_id": model["model_id"], **pair(env)})
    assert created.status_code == 202, created.text
    worker = InferenceWorker(env.sessions, env.store, HoleContainers(), env.root / "jobs", env.root / "results")
    deadline = time.monotonic() + 8
    completed_jobs = 0
    while completed_jobs < 2:
        assert time.monotonic() < deadline
        if asyncio.run(worker.run_once()):
            completed_jobs += 1
        else:
            time.sleep(0.05)

    saved = _result(env, request_id)
    downloaded = env.client.get(f"{RESULTS}/history/{saved['result_id']}/download.zip")
    assert downloaded.status_code == 200, downloaded.text
    with ZipFile(BytesIO(downloaded.content)) as archive:
        with rasterio.MemoryFile(archive.read("transition.tif")) as memory, memory.open() as transition:
            assert transition.crs.to_epsg() == 4326
            assert transition.transform == from_origin(121, 32, 0.00001, 0.00001)
            assert (transition.height, transition.width) == (7, 9)
            assert transition.nodata == 255
            assert np.count_nonzero(transition.read_masks(1)) == 8
            np.testing.assert_array_equal(transition.read(1)[2:5, 3:6], [[9, 9, 9], [9, 255, 9], [9, 9, 9]])


def test_comparison_matrix_failure_retries_with_both_existing_classifications(comparison_env, monkeypatch):
    env = comparison_env
    model_id = register(env)["model_id"]
    images = pair(env)
    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    expected = {}
    for period in ("before", "after"):
        submitted = env.client.post("/api/identification-results", json={
            "image_id": images[f"{period}_image_id"], "model_id": model_id,
        })
        assert submitted.status_code == 202, submitted.text
        result_id = submitted.json()["data"]["result_id"]
        assert asyncio.run(worker.run_once())
        result = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
        assert (result["status"], result["task_status"]) == ("SUCCEEDED", "SUCCEEDED")
        expected[period] = (result_id, result["identity_sha256"])

    def fail_matrix(*args):
        raise RuntimeError("受控矩阵计算失败")

    request_id = str(uuid4())
    with monkeypatch.context() as faults:
        faults.setattr(change_orchestration, "compute_transition_matrix_m2", fail_matrix)
        created = env.client.post(RESULTS, json={"request_id": request_id, "model_id": model_id, **images})
        assert created.status_code == 202, created.text
        failed = _result(env, request_id, status_code=500)
        assert failed["error_code"] == "CHANGE_RESULT_FAILED"
        assert failed["retryable"] is True

    retry_id = str(uuid4())
    retried = env.client.post(f"{RESULTS}/{request_id}/retry", json={"request_id": retry_id})
    assert retried.status_code == 202, retried.text
    saved = _result(env, retry_id)
    assert saved["request_id"] == retry_id
    for period, identity in expected.items():
        assert (saved[period]["result_id"], saved[period]["identity_sha256"]) == identity
    assert not asyncio.run(worker.run_once())


@pytest.mark.parametrize("change_image", [False, True], ids=["pinned-version", "changed-image"])
def test_comparison_retry_keeps_the_original_version_after_a_production_switch(comparison_env, change_image):
    env = comparison_env
    model = register(env)
    model_id = model["model_id"]
    images = pair(env)
    runtime = ComparisonContainers()
    worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    cached = env.client.post("/api/identification-results", json={"image_id": images["before_image_id"], "model_id": model_id})
    assert cached.status_code == 202, cached.text
    assert asyncio.run(worker.run_once())
    request = {"request_id": str(uuid4()), "model_id": model_id, **images}
    created = env.client.post(RESULTS, json=request)
    assert created.status_code == 202, created.text
    runtime.failure = "INFERENCE_FAILED"
    assert asyncio.run(worker.run_once())
    deadline = time.monotonic() + 8
    while True:
        response = env.client.get(f"{RESULTS}/{request['request_id']}")
        if response.status_code == 422:
            assert response.json()["data"]["error_code"] == "IDENTIFICATION_EXECUTION_FAILED"
            break
        assert response.status_code == 202 and time.monotonic() < deadline, response.text
        time.sleep(0.05)

    upgraded = env.client.post("/api/models/upload", data={"model_id": model_id},
                               files={"file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip")})
    assert upgraded.status_code == 200, upgraded.text
    version_id = upgraded.json()["data"]["version_id"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s",
                       (GPU_IMAGE, version_id))
    switched = env.client.post(f"/api/models/{model_id}/versions/{version_id}/production")
    assert switched.status_code == 200, switched.text
    runtime.failure = None
    retry_id = str(uuid4())
    if change_image:
        with rasterio.open(env.source, "r+") as source:
            pixels = source.read(1)
            pixels[0, 0] += 1
            source.write(pixels, 1)
    retried = env.client.post(f"{RESULTS}/{request['request_id']}/retry", json={"request_id": retry_id})
    if change_image:
        assert retried.status_code == 409, retried.text
        assert retried.json()["message"] == "原任务的影像内容已变化，请重新提交"
        assert not asyncio.run(worker.run_once())
        return
    assert retried.status_code == 202, retried.text
    assert asyncio.run(worker.run_once())
    assert not asyncio.run(worker.run_once())
    saved = _result(env, retry_id)
    assert saved["periods"]["before"]["result_id"] == cached.json()["data"]["result_id"]
    assert saved["before"]["source"]["model"]["version_id"] == model["version_id"]
    assert saved["after"]["source"]["model"]["version_id"] == model["version_id"]
    env.user.is_admin = False
    for path in (f"{RESULTS}/history", f"{RESULTS}/history/unified"):
        item, = env.client.get(path).json()["data"]["items"]
        assert item["model_available"] is False
    detail = env.client.get(f"{RESULTS}/history/{saved['result_id']}").json()["data"]
    assert detail["model_available"] is False
    assert detail["after"]["source"]["model"]["version_id"] == model["version_id"]
