"""Classification comparison through the production queue and saved-history APIs."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event
import time
from uuid import uuid4
from zipfile import ZipFile

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from inference_worker.worker import InferenceWorker
from services.change import mapping_execution
from services.change import orchestration as change_orchestration
from tests.support.accounts import confirm_account_closure
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import Containers, pause_input_preparation, register, switch_owner, wait_for_blocked_request
from tests.support.worker_fixtures import GPU_IMAGE, gpu_package
from tests.support.postgres import POSTGRES_MARKS
from utils.gis.classification_result_lock import classification_result_lock


pytestmark = POSTGRES_MARKS
RESULTS = "/api/change-results"
ZIP = "/api/exports/change-zip"


class ComparisonContainers(Containers):
    def validate(self, manifest, image_digest, workspace, name, *, source_path, cleanup_on_exit,
                 on_inference_started=None):
        report, message = super().validate(manifest, image_digest, workspace, name,
                                           source_path=source_path, cleanup_on_exit=cleanup_on_exit,
                                           on_inference_started=on_inference_started)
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


def _download_zip(env, result_id):
    submitted = env.client.post(ZIP, json={"result_id": str(result_id)})
    assert submitted.status_code == 202, submitted.text
    export_id = submitted.json()["data"]["id"]
    assert env.client.portal.call(env.client.app.state.change_zip.process_next)
    detail = env.client.get(f"{ZIP}/{export_id}")
    assert detail.json()["data"]["status"] == "ready", detail.text
    grant = env.client.post(f"{ZIP}/{export_id}/download")
    assert grant.status_code == 200, grant.text
    return env.client.get(grant.json()["data"]["url"])


def _stored_weight(env, version_id):
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT storage_key, asset_index FROM system_model_versions WHERE id=%s", (version_id,))
        storage_key, assets = cursor.fetchone()
    weight = next(asset for asset in assets if asset["kind"] == "weight")
    return env.store.asset_path(storage_key, weight["sha256"])


@pytest.fixture
def comparison_env(inference_env, monkeypatch):
    env = inference_env
    monkeypatch.setattr(change_orchestration, "AsyncSessionLocal", env.sessions)
    monkeypatch.setenv("CHANGE_INPUT_SNAPSHOT_DIR", str(env.root / "snapshots"))
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = from_origin(121, 32, 0.00001, 0.00001)
    try:
        yield env
    finally:
        env.client.portal.call(change_orchestration.stop_change_orchestration)


def test_comparison_progress_reports_wait_reasons_per_period(comparison_env, monkeypatch):
    from services.change import submissions

    env = comparison_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    images = pair(env)
    request_id = str(uuid4())
    request = {**images, "request_id": request_id, "model_id": register(env)["model_id"]}
    created = env.client.post(RESULTS, json=request)
    assert created.status_code == 202, created.text
    url = f"{RESULTS}/{request_id}"
    response = env.client.get(url)
    assert response.status_code == 202, response.text
    periods = response.json()["data"]["periods"]
    assert [periods[key]["wait_reason"] for key in ("before", "after")] == ["WORKER_OFFLINE"] * 2

    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO inference_worker_status (worker_id, heartbeat_at, stopped) "
            "VALUES ('worker-in-recovery', clock_timestamp(), false)"
        )
        cursor.execute(
            "UPDATE inference_jobs SET status='RUNNING', execution_stage='RECOVERING', "
            "worker_id='worker-in-recovery', started_at=clock_timestamp() "
            "WHERE result_id=(SELECT id FROM classification_results WHERE source_image_id=%s)",
            (images["before_image_id"],),
        )
    response = env.client.get(url)
    assert response.status_code == 202, response.text
    periods = response.json()["data"]["periods"]
    assert periods["before"]["wait_reason"] == "VERIFYING"
    assert periods["after"]["wait_reason"] == "QUEUED"


def test_model_delete_waits_for_active_comparison_after_failed_source_jobs_release_version(comparison_env, monkeypatch):
    from services.change import submissions

    env = comparison_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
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

    env.user.is_admin = False
    rejected = env.client.post(f"{RESULTS}/{request_id}/retry", json={"request_id": str(uuid4())})
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["data"]["error_code"] == "MODEL_VERSION_NOT_FOUND"
    assert rejected.json()["data"]["submission_status"] == "not_accepted"
    assert not asyncio.run(worker.run_once())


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
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE images SET resolution=NULL, resolution_x=0.8, resolution_y=1.2 WHERE id=%s",
            (images["before_image_id"],),
        )

    request = {"request_id": str(uuid4()), "model_id": model_id, **images}
    for invalid, status, reason in (
        ({"after_image_id": images["before_image_id"]}, 422, "不同的影像记录"),
        ({"model_id": model_id + 1}, 404, "未找到所选模型"),
    ):
        rejected_id = str(uuid4())
        rejected = env.client.post(RESULTS, json={**request, **invalid, "request_id": rejected_id})
        assert rejected.status_code == status and reason in rejected.text
        checked = env.client.get(f"{RESULTS}/{rejected_id}")
        assert checked.status_code == 409
        assert checked.json()["data"]["submission_status"] == "not_accepted"
        assert checked.json()["data"]["can_resubmit"] is False
        conflict = env.client.post(RESULTS, json={**request, "request_id": rejected_id})
        assert conflict.status_code == 409 and conflict.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"

    invalid_id = str(uuid4())
    invalid_schema = env.client.post(RESULTS, json={**request, "request_id": invalid_id, "model_id": 0})
    assert invalid_schema.status_code == 422
    assert env.client.get(f"{RESULTS}/{invalid_id}").status_code == 404

    created = env.client.post(RESULTS, json=request)
    assert created.status_code == 202, created.text
    initial_periods = created.json()["data"]["periods"]
    assert initial_periods["before"]["source"] == "REUSED"
    assert initial_periods["before"]["task_status"] == "SUCCEEDED"
    assert initial_periods["after"]["source"] == "CREATED"
    assert initial_periods["after"]["task_status"] == "QUEUED"
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE images SET image_name='修改后的影像名称', resolution=2, resolution_x=2, resolution_y=2 WHERE id=%s",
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
    before_progress = still_queued.json()["data"]["periods"]["before"]["result_source"]["image"]
    assert (before_progress["resolution_x"], before_progress["resolution_y"]) == ("0.8000", "1.2000")
    assert asyncio.run(worker.run_once())
    assert not asyncio.run(worker.run_once())
    env.user.is_admin = False
    saved = _result(env, request["request_id"])
    assert saved["periods"]["before"]["result_id"] == cached.json()["data"]["result_id"]
    assert saved["before"]["source"]["model"]["version_id"] == model["version_id"]
    assert saved["before"]["source"]["image"]["name"] == "真实影像"
    assert saved["before"]["source"]["image"]["capture_date"] == "2025-01-01"
    before = saved["before"]["source"]["image"]
    assert (before["resolution"], before["resolution_x"], before["resolution_y"]) == (None, "0.8000", "1.2000")
    assert saved["after"]["source"]["image"]["capture_date"] == "2025-01-01"
    matrix = np.asarray(saved["matrix_m2"])
    assert matrix.shape == (6, 6)
    assert matrix[0, 1] > 0 and matrix[1, 0] > 0
    assert matrix.sum(axis=0) == pytest.approx(matrix.sum(axis=1))
    assert _download_zip(env, saved["result_id"]).status_code == 200

    with env.connection.cursor() as cursor:
        cursor.execute("INSERT INTO images (user_id,image_name,img_path,capture_date) "
                       "VALUES (%s,'同内容另一条记录',%s,'2024-01-01') RETURNING id", (env.user.id, str(env.source)))
        distinct_id = cursor.fetchone()[0]
    zero_request = {**request, "request_id": str(uuid4()), "after_image_id": distinct_id}
    zero_created = env.client.post(RESULTS, json=zero_request)
    assert zero_created.status_code == 202, zero_created.text
    assert all(period["source"] == "REUSED" and period["task_status"] == "SUCCEEDED"
               for period in zero_created.json()["data"]["periods"].values())
    zero = _result(env, zero_request["request_id"])
    assert not asyncio.run(worker.run_once())
    assert not np.count_nonzero(np.triu(zero["matrix_m2"], 1))
    assert not np.count_nonzero(np.tril(zero["matrix_m2"], -1))
    assert zero["after"]["source"]["image"]["name"] == "同内容另一条记录"
    assert zero["after"]["source_image_id"] == distinct_id
    assert zero["before"]["result_id"] != zero["after"]["result_id"]
    assert zero["before"]["source"]["image"]["capture_date"] == "2025-01-01"
    assert zero["after"]["source"]["image"]["capture_date"] == "2024-01-01"
    with classification_result_lock(env.root / "results" / zero["before"]["result_id"]):
        busy = _result(env, zero_request["request_id"])
    for period in ("before", "after"):
        assert busy[period]["artifact_check"]["status"] == "BUSY"
        assert busy[period]["class_area_m2"] == zero[period]["class_area_m2"]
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
    conflict = env.client.post(RESULTS, json={
        **request, "before_image_id": images["after_image_id"], "after_image_id": images["before_image_id"],
    })
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"

    switch_owner(env)
    assert env.client.get(f"{RESULTS}/{request['request_id']}").status_code == 404
    assert env.client.get(f"{RESULTS}/history/{saved['result_id']}").status_code == 404
    with env.connection.cursor() as cursor:
        other_images = {}
        for key, image_id in images.items():
            cursor.execute("INSERT INTO images (user_id,image_name,img_path) "
                           "SELECT %s,image_name,img_path FROM images WHERE id=%s RETURNING id", (env.user.id, image_id))
            other_images[key] = cursor.fetchone()[0]
    accepted = env.client.post(RESULTS, json={**request, **other_images})
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["data"]["result_id"] != saved["result_id"]
    assert asyncio.run(worker.run_once())
    assert asyncio.run(worker.run_once())
    assert _result(env, request["request_id"])["status"] == "SUCCEEDED"


@pytest.mark.parametrize("same_number", [True, False], ids=["same-number", "merged-numbers"])
def test_postgres_concurrent_submission_claims_once_at_application_boundary(comparison_env, monkeypatch, same_number):
    from services.change import submissions

    env = comparison_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    request_ids = [str(uuid4()), str(uuid4())]
    if same_number:
        request_ids[1] = request_ids[0]
    payload = {"model_id": register(env)["model_id"], **pair(env)}
    start = Barrier(2, timeout=10)

    def submit_concurrently(request_id):
        start.wait()
        return env.client.post(RESULTS, json={**payload, "request_id": request_id})

    with ThreadPoolExecutor(max_workers=2) as callers:
        first, second = callers.map(submit_concurrently, request_ids)
    assert [first.status_code, second.status_code] == [202, 202], (first.text, second.text)
    assert len(scheduled) == 1
    submitted = [response.json()["data"]["periods"] for response in (first, second)]
    expected_sources = {("CREATED", "CREATED")} if same_number else {("CREATED", "CREATED"), ("WAITING", "WAITING")}
    assert {tuple(item[period]["source"] for period in ("before", "after")) for item in submitted} == expected_sources
    result_ids = []
    for request_id, accepted in zip(request_ids, submitted):
        result = env.client.get(f"{RESULTS}/{request_id}")
        assert result.status_code == 202, result.text
        data = result.json()["data"]
        assert data["periods"] == accepted
        assert all(item["task_status"] == "QUEUED" for item in accepted.values())
        result_ids.append(data["result_id"])
        replayed = env.client.post(RESULTS, json={**payload, "request_id": request_id})
        assert replayed.status_code == 202 and replayed.json()["data"]["result_id"] == data["result_id"]
    assert result_ids[0] == result_ids[1] == scheduled[0][0]
    assert len(scheduled) == 1
    conflict = env.client.post(RESULTS, json={
        **payload, "request_id": request_ids[0],
        "before_image_id": payload["after_image_id"], "after_image_id": payload["before_image_id"],
    })
    assert conflict.status_code == 409 and conflict.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"
    switch_owner(env)
    assert env.client.get(f"{RESULTS}/{request_ids[0]}").status_code == 404


def test_comparison_reports_after_ready_while_before_prepares_and_then_infers(comparison_env):
    env = comparison_env
    begin, confirmed, finish = Event(), Event(), Event()

    class DelayedBefore(ComparisonContainers):
        def validate(self, manifest, image_digest, workspace, name, *, source_path, cleanup_on_exit,
                     on_inference_started=None):
            self.started.set()
            assert begin.wait(10)
            on_inference_started()
            confirmed.set()
            assert finish.wait(10)
            return super().validate(manifest, image_digest, workspace, name, source_path=source_path,
                                    cleanup_on_exit=cleanup_on_exit)

    images = pair(env)
    model_id = register(env)["model_id"]
    request_id = str(uuid4())
    before = env.client.post("/api/identification-results", json={
        "image_id": images["before_image_id"], "model_id": model_id,
    })
    assert before.status_code == 202, before.text
    request = {"request_id": request_id, "model_id": model_id, **images}
    accepted = env.client.post(RESULTS, json=request)
    assert accepted.status_code == 202, accepted.text
    periods = accepted.json()["data"]["periods"]
    assert periods["before"]["source"] == "WAITING"
    assert periods["after"]["source"] == "CREATED"
    runtime = DelayedBefore()
    before_worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    after_worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    with ThreadPoolExecutor(max_workers=1) as running:
        processing = running.submit(asyncio.run, before_worker.run_once())
        try:
            assert runtime.started.wait(10)
            assert asyncio.run(after_worker.run_once())
            preparing = _result(env, request_id, status_code=202)["periods"]
            assert preparing["before"]["task_status"] == "RUNNING"
            assert preparing["before"]["execution_stage"] == "PREPARING"
            assert preparing["after"]["status"] == "SUCCEEDED"
            assert preparing["after"]["task_status"] == "SUCCEEDED"
            assert preparing["after"]["result_id"] != before.json()["data"]["result_id"]
            begin.set()
            assert confirmed.wait(10)
            inferencing = _result(env, request_id, status_code=202)["periods"]
            assert inferencing["before"]["execution_stage"] == "INFERENCING"
            assert inferencing["after"] == preparing["after"]
        finally:
            begin.set()
            finish.set()
        assert processing.result(timeout=10)
    result = _result(env, request_id)
    assert result["periods"]["before"]["source"] == "WAITING"
    assert result["periods"]["after"]["source"] == "CREATED"


def test_comparison_restart_recovers_fresh_admission_and_keeps_running_job(comparison_env, monkeypatch):
    from services.change import submissions

    env = comparison_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_args: None)
    request_id = str(uuid4())
    payload = {"model_id": register(env)["model_id"], **pair(env), "request_id": request_id}
    accepted = env.client.post(RESULTS, json=payload)
    assert accepted.status_code == 202, accepted.text
    result_id = accepted.json()["data"]["result_id"]
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM inference_jobs ORDER BY id")
        original_jobs = cursor.fetchall()

    async def start():
        await asyncio.gather(*[change_orchestration.scan_stale_changes(include_recent=True) for _ in range(2)])

    runtime = ComparisonContainers()
    runtime.release.clear()
    worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    with ThreadPoolExecutor(max_workers=1) as running:
        first = running.submit(asyncio.run, worker.run_once())
        try:
            assert runtime.started.wait(10)
            env.client.portal.call(start)
            env.client.portal.call(change_orchestration.stop_change_orchestration)
            progress = _result(env, request_id, status_code=202)
            assert progress["result_id"] == result_id
            assert {p["task_status"] for p in progress["periods"].values()} == {"RUNNING", "QUEUED"}
            async def restart_and_retry():
                _, response = await asyncio.gather(start(), asyncio.to_thread(
                    env.client.post, f"{RESULTS}/{request_id}/retry", json={"request_id": str(uuid4())},
                ))
                return response

            rejected = env.client.portal.call(restart_and_retry)
            assert rejected.status_code == 409, rejected.text
            assert rejected.json()["data"]["error_code"] == "CHANGE_RESULT_NOT_RETRYABLE"
        finally:
            runtime.release.set()
        assert first.result(timeout=10)
    assert asyncio.run(worker.run_once())
    assert _result(env, request_id)["result_id"] == result_id
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM inference_jobs ORDER BY id")
        assert cursor.fetchall() == original_jobs
        cursor.execute("SELECT count(*) FROM change_results WHERE status = 'SUCCEEDED'")
        assert cursor.fetchone() == (1,)


def test_comparison_restart_associates_saved_files_when_publication_was_unconfirmed(comparison_env, monkeypatch):
    from sqlalchemy.exc import TimeoutError as DatabaseTimeout

    env = comparison_env
    failed_publication_attempts = Event()
    attempts = []

    async def unavailable_database(*args, **kwargs):
        attempts.append(None)
        if len(attempts) == 1:
            raise ConnectionError("隔离测试连接中断")
        failed_publication_attempts.set()
        raise DatabaseTimeout("隔离测试连接池暂不可用")

    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    payload = {"model_id": register(env)["model_id"], **pair(env), "request_id": str(uuid4())}
    request_id = payload["request_id"]
    with monkeypatch.context() as interrupted:
        interrupted.setattr(mapping_execution, "_finish", unavailable_database)
        interrupted.setattr(mapping_execution, "_RETRY_SECONDS", 0.01)
        accepted = env.client.post(RESULTS, json=payload)
        assert accepted.status_code == 202, accepted.text
        result_id = accepted.json()["data"]["result_id"]
        assert asyncio.run(worker.run_once())
        assert asyncio.run(worker.run_once())
        assert failed_publication_attempts.wait(10)
        env.client.portal.call(change_orchestration.stop_change_orchestration)

    generated = env.root / "artifacts" / str(result_id)
    paths = tuple(generated / name for name in ("transition.tif", "visualization.png", "legend.json"))
    before = [(path.stat().st_mtime_ns, path.read_bytes()) for path in paths]
    checked = _result(env, request_id, status_code=202)
    assert checked["phase"] == "GENERATING_ARTIFACTS"

    async def start():
        await change_orchestration.scan_stale_changes(include_recent=True)

    env.client.portal.call(start)
    assert _result(env, request_id)["result_id"] == result_id
    assert [(path.stat().st_mtime_ns, path.read_bytes()) for path in paths] == before
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM inference_jobs")
        assert cursor.fetchone() == (2,)


def test_comparison_exposes_one_complete_matrix_before_and_after_mapping_failure(comparison_env, monkeypatch):
    env = comparison_env
    mapping_started = Event()
    release_mapping = Event()

    def disk_write_failure(*args, **kwargs):
        mapping_started.set()
        assert release_mapping.wait(15)
        raise OSError("受控制图写入失败")

    monkeypatch.setattr(mapping_execution, "_prepare", disk_write_failure)
    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    payload = {"model_id": register(env)["model_id"], **pair(env), "request_id": str(uuid4())}
    request_id = payload["request_id"]
    accepted = env.client.post(RESULTS, json=payload)
    assert accepted.status_code == 202, accepted.text
    result_id = accepted.json()["data"]["result_id"]
    try:
        assert asyncio.run(worker.run_once())
        assert asyncio.run(worker.run_once())
        assert mapping_started.wait(8)
        current = _result(env, request_id, status_code=202)
        assert current["matrix_status"] == "READY"
        assert current["mapping_status"] == "RUNNING"
        assert len(current["matrix_m2"]) == 6
        assert all(len(line) == 6 for line in current["matrix_m2"])
        history = env.client.get(f"{RESULTS}/history/{result_id}")
        assert history.status_code == 200, history.text
        assert history.json()["data"]["matrix_m2"] == current["matrix_m2"]
        assert history.json()["data"]["calculated_at"] == current["calculated_at"]
        vector = env.client.post("/api/exports/vector", json={
            "source": "classification_change", "result_id": str(result_id), "format": "gpkg",
        })
        assert vector.status_code == 409, vector.text
        assert vector.json()["data"]["error_code"] == "CHANGE_MAPPING_PENDING"
        duplicate = env.client.post(RESULTS, json={**payload, "request_id": str(uuid4())})
        assert duplicate.status_code == 202, duplicate.text
        assert duplicate.json()["data"]["result_id"] == result_id
        messages = env.client.get("/api/notifications").json()["data"]["items"]
        assert not any(item["operation_type"] == "classification_change" for item in messages)
    finally:
        release_mapping.set()
    partial = _result(env, request_id)
    assert partial["mapping_status"] == "FAILED"
    assert partial["retryable"] is False
    assert partial["matrix_m2"] == current["matrix_m2"]
    duplicate = env.client.post(RESULTS, json={**payload, "request_id": str(uuid4())})
    assert duplicate.status_code == 202, duplicate.text
    assert duplicate.json()["data"]["result_id"] == result_id
    assert duplicate.json()["data"]["mapping_status"] == "FAILED"
    retry = env.client.post(f"{RESULTS}/{request_id}/retry", json={"request_id": str(uuid4())})
    assert retry.status_code == 409, retry.text
    assert env.client.get(f"{RESULTS}/history").json()["data"]["total"] == 1
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert len([item for item in messages if item["operation_type"] == "classification_change"]) == 1


def test_comparison_restart_without_map_resumes_from_the_saved_matrix(comparison_env, monkeypatch):
    env = comparison_env
    matrix_persisted = Event()
    save = change_orchestration._save_matrix

    async def interrupt_after_matrix_commit(*args):
        saved = await save(*args)
        if saved:
            matrix_persisted.set()
            raise asyncio.CancelledError
        return saved

    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    payload = {"model_id": register(env)["model_id"], **pair(env), "request_id": str(uuid4())}
    with monkeypatch.context() as interrupted:
        interrupted.setattr(change_orchestration, "_save_matrix", interrupt_after_matrix_commit)
        accepted = env.client.post(RESULTS, json=payload)
        assert accepted.status_code == 202, accepted.text
        assert asyncio.run(worker.run_once())
        assert asyncio.run(worker.run_once())
        assert matrix_persisted.wait(8)
        env.client.portal.call(change_orchestration.stop_change_orchestration)
    original = _result(env, payload["request_id"], status_code=202)
    row_id = original["result_id"]
    assert original["matrix_status"] == "READY"

    def unexpected_work(*args, **kwargs):
        raise AssertionError("已保存矩阵的重启不能重算矩阵")

    monkeypatch.setattr(change_orchestration, "compute_transition_matrix_m2", unexpected_work)
    env.client.portal.call(lambda: change_orchestration.scan_stale_changes(include_recent=True))
    recovered = _result(env, payload["request_id"])
    assert recovered["mapping_status"] == "SUCCEEDED"
    assert recovered["matrix_m2"] == original["matrix_m2"]
    assert recovered["calculated_at"] == original["calculated_at"]
    duplicate = env.client.post(RESULTS, json={**payload, "request_id": str(uuid4())})
    assert duplicate.status_code == 202, duplicate.text
    assert duplicate.json()["data"]["result_id"] == row_id
    assert duplicate.json()["data"]["mapping_status"] == "SUCCEEDED"
    history = env.client.get(f"{RESULTS}/history").json()["data"]
    assert [item["result_id"] for item in history["items"]] == [row_id]
    assert history["items"][0]["mapping_status"] == "SUCCEEDED"
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert [item["outcome"] for item in messages if item["operation_type"] == "classification_change"] == ["success"]


def test_comparison_shutdown_preserves_staged_files_for_restart(comparison_env, monkeypatch):
    env = comparison_env
    staging_complete = Event()

    async def pause_before_publish(*_args):
        staging_complete.set()
        await asyncio.Future()

    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    payload = {"model_id": register(env)["model_id"], **pair(env), "request_id": str(uuid4())}
    with monkeypatch.context() as interrupted:
        interrupted.setattr(mapping_execution, "_publish", pause_before_publish)
        accepted = env.client.post(RESULTS, json=payload)
        assert accepted.status_code == 202, accepted.text
        result_id = accepted.json()["data"]["result_id"]
        assert asyncio.run(worker.run_once())
        assert asyncio.run(worker.run_once())
        assert staging_complete.wait(8)
        [stage] = (env.root / "artifacts").glob(f".{result_id}.*.tmp")
        raster = stage / "transition.tif"
        staged = raster.stat()
        env.client.portal.call(change_orchestration.stop_change_orchestration)

    assert raster.stat().st_mtime_ns == staged.st_mtime_ns
    env.client.portal.call(lambda: change_orchestration.scan_stale_changes(include_recent=True))
    recovered = _result(env, payload["request_id"])
    assert recovered["mapping_status"] == "SUCCEEDED"
    published = (env.root / "artifacts" / str(result_id) / "transition.tif").stat()
    assert (published.st_ino, published.st_mtime_ns) == (staged.st_ino, staged.st_mtime_ns)
    assert not stage.exists()


def test_stop_preserves_matrix_and_two_pages_share_one_manual_regeneration(comparison_env, monkeypatch):
    env = comparison_env
    started, release = Event(), Event()
    prepare = mapping_execution._prepare

    def gated_preparation(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(mapping_execution, "_prepare", gated_preparation)
    model = register(env)
    request_id = str(uuid4())
    payload = {"model_id": model["model_id"], **pair(env), "request_id": request_id}
    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    accepted = env.client.post(RESULTS, json=payload)
    assert accepted.status_code == 202, accepted.text
    history_url = f"{RESULTS}/history/{accepted.json()['data']['result_id']}"
    try:
        assert asyncio.run(worker.run_once())
        assert asyncio.run(worker.run_once())
        assert started.wait(8)
        pending = _result(env, request_id, status_code=202)
        assert pending["matrix_status"] == "READY" and pending["mapping_can_stop"]
        confirmation = {"expected_mapping_attempt_id": pending["mapping_attempt_id"]}
        stop = env.client.post(f"{history_url}/mapping/stop", json=confirmation)
        assert stop.status_code == 202, stop.text
        assert stop.json()["data"]["mapping_status"] == "STOPPING"
        assert env.client.get(history_url).json()["data"]["mapping_status"] == "STOPPING"
        assert env.client.delete("/api/users/deleteUser").status_code == 409
    finally:
        release.set()

    stopped = _result(env, request_id)
    assert stopped["mapping_status"] == "STOPPED" and stopped["mapping_can_regenerate"]
    assert stopped["matrix_m2"] == pending["matrix_m2"]
    assert stopped["calculated_at"] == pending["calculated_at"]
    replay = env.client.post(RESULTS, json={**payload, "request_id": str(uuid4())})
    assert replay.status_code == 202 and replay.json()["data"]["mapping_status"] == "STOPPED"
    env.client.portal.call(lambda: change_orchestration.scan_stale_changes(include_recent=True))
    assert _result(env, request_id)["mapping_status"] == "STOPPED"
    model_url = f"/api/models/{model['model_id']}/versions/{model['version_id']}/offline"
    assert env.client.post(model_url).status_code == 200
    started.clear()
    release.clear()
    url = f"{history_url}/mapping/regenerate"
    operations = [{**confirmation, "request_id": str(uuid4())} for _ in range(2)]
    try:
        with ThreadPoolExecutor(max_workers=2) as clients:
            responses = list(clients.map(lambda operation: env.client.post(url, json=operation), operations))
        assert all(response.status_code == 202 for response in responses)
        assert started.wait(8)
        first, second = [response.json()["data"] for response in responses]
        assert {first["mapping_request_disposition"], second["mapping_request_disposition"]} == {"ACCEPTED", "MERGED"}
        assert first["mapping_request_attempt_id"] == second["mapping_request_attempt_id"]
        task = env.client.get(f"/api/tasks/{accepted.json()['data']['task_id']}").json()["data"]
        assert task["status"] == "RUNNING" and task["target"]["mapping_can_stop"]
        assert env.client.delete("/api/users/deleteUser").status_code == 409
    finally:
        release.set()

    done = _result(env, request_id)
    assert done["mapping_status"] == "SUCCEEDED"
    for key in ("result_id", "calculated_at", "matrix_m2", "transition", "before", "after"):
        assert done[key] == stopped[key]
    assert not asyncio.run(worker.run_once())
    assert env.client.get(f"/api/tasks/{accepted.json()['data']['task_id']}").json()["data"]["status"] == "SUCCEEDED"
    for operation in operations:
        replay = env.client.post(url, json=operation)
        assert replay.json()["data"]["mapping_request_disposition"] == "REPLAYED"
        assert replay.json()["data"]["mapping_status"] == "SUCCEEDED"
    notifications = env.client.get("/api/notifications").json()["data"]["items"]
    assert [(item["operation_type"], item["outcome"]) for item in notifications
            if item["operation_type"] in ("classification_change", "change_mapping")] == [
        ("change_mapping", "success"), ("classification_change", "partial"),
    ]
    [notice] = [item for item in notifications if item["operation_type"] == "change_mapping"]
    opened = env.client.post(f"/api/notifications/{notice['id']}/open")
    assert opened.json()["data"]["target"] == {"status": "available", "change_result_id": done["result_id"]}
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM inference_jobs")
        assert cursor.fetchone() == (2,)
        cursor.execute("SELECT lease_owner FROM change_results WHERE id=%s", (done["result_id"],))
        [former_owner] = cursor.fetchone()

    preview = env.client.post(f"{RESULTS}/history/delete-preview", json={"result_ids": [done["result_id"]]})
    deleted = env.client.post(f"{RESULTS}/history/delete-confirm", json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert deleted.json()["data"]["deleted_ids"] == [done["result_id"]]
    env.client.portal.call(change_orchestration.run_change_orchestration, done["result_id"], env.user.id, former_owner)
    env.client.portal.call(lambda: change_orchestration.scan_stale_changes(include_recent=True))
    reread = env.client.post(f"/api/notifications/{notice['id']}/open")
    assert reread.json()["data"]["target"]["status"] == "deleted"
    assert env.client.post(url, json=operations[0]).status_code == 404
    assert not (env.root / "artifacts" / str(done["result_id"])).exists()


def test_replaced_mapping_source_does_not_publish_or_requeue_after_failure(comparison_env):
    env = comparison_env
    payload, result_id = _complete_comparison(env)
    initial = _result(env, payload["request_id"])
    directory = env.root / "artifacts" / str(result_id)
    raster = directory / "transition.tif"
    original = raster.read_bytes()
    (directory / "legend.json").unlink()
    classes = env.root / "results" / initial["before"]["result_id"] / "classes.tif"
    replacement = classes.with_suffix(".replacement")
    replacement.write_bytes(classes.read_bytes())
    replacement.replace(classes)

    history_url = f"{RESULTS}/history/{result_id}"
    damaged = env.client.get(history_url).json()["data"]
    assert damaged["mapping_can_regenerate"] and "legend.json" in damaged["mapping_message"]
    duplicate = env.client.post(RESULTS, json={**payload, "request_id": str(uuid4())})
    assert duplicate.status_code == 202 and duplicate.json()["data"]["result_id"] == result_id
    regenerate = env.client.post(f"{history_url}/mapping/regenerate", json={
        "request_id": str(uuid4()), "expected_mapping_attempt_id": damaged["mapping_attempt_id"],
    })
    assert regenerate.status_code in (200, 202), regenerate.text
    failed = _result(env, payload["request_id"])
    assert failed["mapping_status"] == "FAILED" and "文件已变更" in failed["mapping_message"]
    assert failed["matrix_m2"] == initial["matrix_m2"]
    assert raster.read_bytes() == original and not (directory / "legend.json").exists()
    env.client.portal.call(lambda: change_orchestration.scan_stale_changes(include_recent=True))
    assert _result(env, payload["request_id"])["mapping_attempt_id"] == failed["mapping_attempt_id"]


def test_account_closure_winning_admission_blocks_regeneration(comparison_env, monkeypatch):
    from services.change import mapping_actions
    from services.image import storage

    env = comparison_env
    _, result_id = _complete_comparison(env)
    directory = env.root / "artifacts" / str(result_id)
    (directory / "legend.json").unlink()
    history = f"{RESULTS}/history/{result_id}"
    damaged = env.client.get(history).json()["data"]
    operation = str(uuid4())
    observed, resume = Event(), Event()
    lock_history = mapping_actions._lock_owned_history

    async def pause_before_admission(*args):
        observed.set()
        assert await asyncio.to_thread(resume.wait, 10)
        return await lock_history(*args)

    monkeypatch.setattr(mapping_actions, "_lock_owned_history", pause_before_admission)
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    with ThreadPoolExecutor(max_workers=2) as clients:
        queued = clients.submit(env.client.post, f"{history}/mapping/regenerate", json={
            "request_id": operation, "expected_mapping_attempt_id": damaged["mapping_attempt_id"],
        })
        try:
            assert observed.wait(8)
            closure = clients.submit(confirm_account_closure, env.client).result(timeout=5)
            assert closure.status_code == 200, closure.text
        finally:
            resume.set()
        rejected = queued.result(timeout=8)
    assert rejected.status_code == 404, rejected.text
    assert not directory.exists()
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM change_mapping_requests WHERE request_id=%s", (operation,))
        assert cursor.fetchone() == (0,)


@pytest.mark.parametrize("interrupt_after_verification", [False, True])
def test_first_legacy_zip_submission_verifies_and_records_the_artifacts_without_replacing_them(
    comparison_env, monkeypatch, interrupt_after_verification,
):
    from services.exports import change_zip_lifecycle

    env = comparison_env
    payload, result_id = _complete_comparison(env)
    directory = env.root / "artifacts" / str(result_id)
    files = sorted(directory.iterdir())
    signatures = [(path.stat().st_mtime_ns, path.read_bytes()) for path in files]
    with env.connection.cursor() as cursor:
        cursor.execute("""
            UPDATE change_results
            SET mapping_status = NULL,
                analysis_metadata = (analysis_metadata::jsonb - 'source_file_signatures')::json,
                artifact_metadata = (artifact_metadata::jsonb - ARRAY[
                    'artifact_version', 'verification_version', 'source_version', 'transition_pixel_counts'
                ])::json
            WHERE id=%s
        """, (result_id,))
    history = f"{RESULTS}/history/{result_id}"
    observed = env.client.get(history)
    assert observed.json()["data"]["mapping_status"] == "UNVERIFIED"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT artifact_metadata->>'verification_version' FROM change_results WHERE id=%s", (result_id,))
        assert cursor.fetchone() == (None,)

    assert env.client.get(f"{history}/download.zip").status_code == 409
    requested = {"result_id": str(result_id)}
    legend = directory / "legend.json"
    aside = legend.with_suffix(".aside")
    legend.rename(aside)
    try:
        missing = env.client.post(ZIP, json=requested)
        assert missing.status_code == 404 and missing.json()["data"]["missing_items"] == ["legend.json"]
    finally:
        aside.rename(legend)
    submitted = env.client.post(ZIP, json=requested)
    assert submitted.status_code == 202, submitted.text
    queued = submitted.json()["data"]
    assert queued["status"] == "queued"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT artifact_metadata->>'verification_version' FROM change_results WHERE id=%s", (result_id,))
        assert cursor.fetchone() == (None,)
    repeated = env.client.post(ZIP, json=requested)
    assert repeated.status_code == 200 and repeated.json()["data"]["id"] == queued["id"]
    (task,) = env.client.get("/api/tasks?kind=change_zip&status=active").json()["data"]["items"]
    assert task["zip_item"]["id"] == queued["id"]
    assert env.client.post(f"{ZIP}/{queued['id']}/download").status_code == 409
    worker = env.client.app.state.change_zip
    if interrupt_after_verification:
        verify = change_zip_lifecycle.verify_legacy_artifact_metadata

        async def die_before_packaging(db, result):
            await verify(db, result)
            raise RuntimeError("worker interrupted after verifying the legacy source")

        with monkeypatch.context() as crash:
            crash.setattr(change_zip_lifecycle, "verify_legacy_artifact_metadata", die_before_packaging)
            with pytest.raises(RuntimeError, match="worker interrupted after verifying the legacy source"):
                env.client.portal.call(worker.process_next)
        repeated = env.client.post(ZIP, json=requested)
        assert repeated.status_code == 200 and repeated.json()["data"]["id"] == queued["id"]
        assert env.client.post(f"{ZIP}/{queued['id']}/download").status_code == 409
        worker = change_zip_lifecycle.ChangeZipLifecycle(env.sessions)
        env.client.portal.call(worker.recover)
    assert env.client.portal.call(worker.process_next)
    granted = env.client.post(f"{ZIP}/{queued['id']}/download")
    assert granted.status_code == 200, granted.text
    archive = env.client.get(granted.json()["data"]["url"])
    assert archive.status_code == 200, archive.text
    with ZipFile(BytesIO(archive.content)) as zipped:
        assert set(zipped.namelist()) == {"transition.tif", "visualization.png", "legend.json"}
        for path, (_, content) in zip(files, signatures, strict=True):
            assert zipped.read(path.name) == content
    assert [(path.stat().st_mtime_ns, path.read_bytes()) for path in files] == signatures
    verified = _result(env, payload["request_id"])
    assert verified["mapping_status"] == "SUCCEEDED"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT artifact_metadata FROM change_results WHERE id=%s", (result_id,))
        [metadata] = cursor.fetchone()
    assert metadata["source_version"]["before"]["result_id"] == verified["before"]["result_id"]
    assert metadata["source_version"]["after"]["result_id"] == verified["after"]["result_id"]
    for kind in ("transition_geotiff", "visualization_png", "legend"):
        assert metadata[kind]["sha256"]


def test_comparison_keeps_stale_progress_until_original_execution_resources_can_be_verified(comparison_env, monkeypatch):
    env = comparison_env
    monkeypatch.setattr(change_orchestration, "STALE_SCAN_INTERVAL_SECONDS", 0.05)
    request_id = str(uuid4())
    payload = {"model_id": register(env)["model_id"], **pair(env), "request_id": request_id}
    accepted = env.client.post(RESULTS, json=payload)
    assert accepted.status_code == 202, accepted.text

    def wait_for_processing(*, phase, checking):
        deadline = time.monotonic() + 8
        while True:
            current = _result(env, request_id, status_code=202)
            if (current["phase"], current["checking"]) == (phase, checking):
                return current
            assert time.monotonic() < deadline, current
            time.sleep(0.05)

    runtime = ComparisonContainers()
    runtime.release.clear()
    worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    with ThreadPoolExecutor(max_workers=1) as running:
        first = running.submit(asyncio.run, worker.run_once())
        try:
            assert runtime.started.wait(10)
            wait_for_processing(phase="ENSURING_BEFORE", checking=False)
            env.client.portal.call(change_orchestration.stop_change_orchestration)
            with env.connection.cursor() as cursor:
                cursor.execute("SELECT id, gpu_devices FROM inference_jobs WHERE status='RUNNING'")
                job_id, devices = cursor.fetchone()
                cursor.execute("UPDATE inference_jobs SET gpu_devices='[]' WHERE id=%s", (job_id,))
                cursor.execute("UPDATE change_results SET heartbeat_at=NOW() - INTERVAL '3 minutes' WHERE request_id=%s", (request_id,))
            previous = _result(env, request_id, status_code=202)
            env.client.portal.call(change_orchestration.scan_stale_changes)
            pending = wait_for_processing(phase="ENSURING_BEFORE", checking=True)
            assert pending["heartbeat_at"] == previous["heartbeat_at"]
            assert pending["periods"] == previous["periods"]
            retry = env.client.post(f"{RESULTS}/{request_id}/retry", json={"request_id": str(uuid4())})
            assert retry.status_code == 409, retry.text
            with env.connection.cursor() as cursor:
                from psycopg2.extras import Json

                cursor.execute("UPDATE inference_jobs SET gpu_devices=%s WHERE id=%s", (Json(devices), job_id))
            verified = wait_for_processing(phase="ENSURING_BEFORE", checking=False)
            assert verified["heartbeat_at"] == previous["heartbeat_at"]
            assert verified["periods"] == previous["periods"]
        finally:
            runtime.release.set()
        assert first.result(timeout=10)
    assert asyncio.run(worker.run_once())
    assert _result(env, request_id)["result_id"] == accepted.json()["data"]["result_id"]


@pytest.mark.parametrize(("code", "status", "message"), [
    ("NONZERO_EXIT", "FAILED", "模型运行中断，未完成识别。请稍后重新识别，若仍失败可换用其他模型"),
    ("TIMEOUT", "TIMEOUT", "地物识别超时，请稍后重新识别"),
])
def test_comparison_retry_preserves_both_original_periods(comparison_env, code, status, message):
    env = comparison_env
    model_id = register(env)["model_id"]
    images = pair(env)
    after = env.client.post("/api/identification-results", json={
        "image_id": images["after_image_id"], "model_id": model_id,
    })
    assert after.status_code == 202, after.text
    runtime = ComparisonContainers()
    worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    assert asyncio.run(worker.run_once())
    request_id = str(uuid4())
    request = {"request_id": request_id, "model_id": model_id, **images}
    accepted = env.client.post(RESULTS, json=request)
    assert accepted.status_code == 202, accepted.text
    runtime.failure = code
    assert asyncio.run(worker.run_once())
    failed = _result(env, request_id, status_code=422)
    assert failed["retryable"] is True
    assert failed["periods"]["before"]["task_status"] == status
    assert failed["periods"]["before"]["failure"] == {"code": code, "message": message}
    assert failed["periods"]["before"]["status"] == status
    assert failed["periods"]["before"]["source"] == "CREATED"
    assert failed["periods"]["after"]["source"] == "REUSED"
    assert failed["periods"]["after"]["task_status"] == "SUCCEEDED"
    assert failed["periods"]["after"]["result_id"] == after.json()["data"]["result_id"]
    assert "受控容器失败" not in str(failed)

    retry_id = str(uuid4())
    retry = env.client.post(f"{RESULTS}/{request_id}/retry", json={"request_id": retry_id})
    assert retry.status_code == 202, retry.text
    assert retry.json()["data"]["periods"]["before"]["task_status"] == "QUEUED"
    assert retry.json()["data"]["periods"]["before"]["source"] == "CREATED"
    assert retry.json()["data"]["periods"]["after"]["source"] == "REUSED"
    replay = env.client.post(RESULTS, json=request)
    assert replay.status_code == 202, replay.text
    assert replay.json()["data"]["periods"]["before"]["task_status"] == status
    assert replay.json()["data"]["periods"]["after"] == failed["periods"]["after"]
    assert replay.json()["data"]["error_data"]["periods"]["before"]["status"] == status
    assert _result(env, request_id, status_code=422) == {**failed, "latest_request_id": retry_id}
    runtime.failure = None
    assert asyncio.run(worker.run_once())
    assert _result(env, retry_id)["status"] == "SUCCEEDED"
    assert _result(env, request_id, status_code=422) == {**failed, "latest_request_id": retry_id}


def test_comparison_period_migration_rolls_back_without_losing_legacy_binding(comparison_env):
    env = comparison_env
    request_id = str(uuid4())
    request = {"request_id": request_id, "model_id": register(env)["model_id"], **pair(env)}
    assert env.client.post(RESULTS, json=request).status_code == 202
    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    assert asyncio.run(worker.run_once())
    assert asyncio.run(worker.run_once())
    saved = _result(env, request_id)
    assert saved["periods"]["before"]["source"] == "CREATED"
    assert saved["periods"]["after"]["source"] == "CREATED"

    migration = Path("migrations/020_change_request_period_progress.sql").read_text(encoding="utf-8")
    rollback = Path("migrations/rollback/020_change_request_period_progress.sql").read_text(encoding="utf-8")
    with env.connection.cursor() as cursor:
        cursor.execute(rollback)
        cursor.execute(rollback)
        cursor.execute("SELECT request_fingerprint, change_result_id FROM change_requests WHERE request_id = %s",
                       (request_id,))
        fingerprint, result_id = cursor.fetchone()
        assert len(fingerprint) == 64 and result_id == saved["result_id"]
        cursor.execute(migration)
        cursor.execute(migration)

    legacy = _result(env, request_id)
    assert legacy["result_id"] == saved["result_id"]
    for period in ("before", "after"):
        assert legacy["periods"][period] == {
            "status": "SUCCEEDED", "result_id": saved["periods"][period]["result_id"],
            "identity_sha256": saved["periods"][period]["identity_sha256"],
        }
    replay = env.client.post(RESULTS, json=request)
    assert replay.status_code == 202, replay.text
    assert replay.json()["data"] == legacy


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
    checked = env.client.get(f"{RESULTS}/{request['request_id']}")
    assert checked.status_code == 410 and checked.json()["data"]["error_code"] == "CHANGE_RESULT_DELETED"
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
        def validate(self, manifest, image_digest, workspace, name, *, source_path, cleanup_on_exit,
                     on_inference_started=None):
            report, message = super().validate(manifest, image_digest, workspace, name,
                                               source_path=source_path, cleanup_on_exit=cleanup_on_exit,
                                               on_inference_started=on_inference_started)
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
    downloaded = _download_zip(env, saved["result_id"])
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
    request = {"request_id": str(uuid4()), "model_id": model_id, "selected_model_version_id": model["version_id"], **images}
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
    if not change_image:
        weight = _stored_weight(env, model["version_id"])
        original = weight.read_bytes()
        stamp = weight.stat()
        weight.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        os.utime(weight, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        unavailable = env.client.get(f"{RESULTS}/{request['request_id']}").json()["data"]
        assert unavailable["model"]["status"] == "UNAVAILABLE"
        assert unavailable["retry_unavailable_reason"]
        with_corrupt_weight = env.client.post(f"{RESULTS}/{request['request_id']}/retry", json={"request_id": str(uuid4())})
        assert with_corrupt_weight.status_code == 409, with_corrupt_weight.text
        assert with_corrupt_weight.json()["data"]["error_code"] == "MODEL_VERSION_UNAVAILABLE"
        assert not asyncio.run(worker.run_once())
        weight.write_bytes(original)
        path = f"/api/models/{model_id}/versions/{model['version_id']}"
        assert env.client.post(f"{path}/offline").status_code == 200
        rejected = env.client.post(f"{RESULTS}/{request['request_id']}/retry", json={"request_id": str(uuid4())})
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["data"]["error_code"] == "MODEL_VERSION_OFFLINE"
        assert not asyncio.run(worker.run_once())
        assert env.client.post(f"{path}/restore").status_code == 200
        assert env.client.post(f"/api/models/{model_id}/versions/{version_id}/production").status_code == 200
        assert not asyncio.run(worker.run_once())
    retry_id = str(uuid4())
    if change_image:
        with rasterio.open(env.source, "r+") as source:
            pixels = source.read(1)
            pixels[0, 0] += 1
            source.write(pixels, 1)
    retried = env.client.post(f"{RESULTS}/{request['request_id']}/retry", json={"request_id": retry_id})
    if change_image:
        assert retried.status_code == 409, retried.text
        assert retried.json()["message"] == "原任务使用的影像已更新。请核对更新后的影像，再开始新的检测。"
        assert not asyncio.run(worker.run_once())
        return
    assert retried.status_code == 202, retried.text
    original_receipt = env.client.get(f"{RESULTS}/{request['request_id']}").json()["data"]
    assert original_receipt["status"] == "FAILED"
    assert original_receipt["latest_request_id"] == retry_id
    assert original_receipt["task_id"] == retried.json()["data"]["task_id"]
    assert original_receipt["model"]["status"] == "RETAINED"
    assert original_receipt["current_model"]["version_id"] == version_id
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
        assert item["model"]["status"] == "RETAINED"
    detail = env.client.get(f"{RESULTS}/history/{saved['result_id']}").json()["data"]
    assert detail["model_available"] is False
    assert detail["model"]["status"] == "RETAINED"
    assert detail["after"]["source"]["model"]["version_id"] == model["version_id"]

    with rasterio.open(env.source, "r+") as source:
        pixels = source.read(1)
        pixels[0, 0] += 1
        source.write(pixels, 1)
    replayed = env.client.post(f"{RESULTS}/{request['request_id']}/retry", json={"request_id": retry_id})
    assert replayed.status_code == 202, replayed.text
    assert replayed.json()["data"] == saved
    assert not asyncio.run(worker.run_once())

    env.user.is_admin = True
    retired = env.client.post(f"/api/models/{model_id}/versions/{model['version_id']}/offline")
    assert retired.status_code == 200, retired.text
    env.user.is_admin = False
    stale_retry_id = str(uuid4())
    rejected = env.client.post(f"{RESULTS}/{request['request_id']}/retry", json={"request_id": stale_retry_id})
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["data"]["error_code"] == "CHANGE_RESULT_NOT_RETRYABLE"
    assert rejected.json()["data"]["latest_request_id"] == retry_id
    assert rejected.json()["data"]["submission_status"] == "not_accepted"
    assert env.client.get(f"{RESULTS}/{stale_retry_id}").json()["data"] == rejected.json()["data"]
    assert not asyncio.run(worker.run_once())

    env.user.is_admin = True
    retired = env.client.post(f"/api/models/{model_id}/versions/{version_id}/offline")
    assert retired.status_code == 200, retired.text
    env.user.is_admin = False
    unavailable = env.client.post(RESULTS, json={**request, "request_id": str(uuid4())})
    assert unavailable.status_code == 409, unavailable.text
    assert unavailable.json()["data"]["error_code"] == "MODEL_NO_CURRENT_VERSION"
    assert not asyncio.run(worker.run_once())
    assert env.client.get(f"{RESULTS}/history/{saved['result_id']}").json()["data"]["after"]["source"]["model"]["version_id"] == model["version_id"]


@pytest.mark.parametrize("damage", ["missing", "same-size-change"])
def test_comparison_admission_rejects_unreadable_model_assets(comparison_env, damage):
    env = comparison_env
    model = register(env)
    weight = _stored_weight(env, model["version_id"])
    if damage == "missing":
        weight.unlink()
    else:
        original = weight.read_bytes()
        weight.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    env.user.is_admin = False

    item, = env.client.get("/api/models/list").json()["data"]["items"]
    assert item["availability"] == "UNAVAILABLE"
    assert item["business_capabilities"] == []
    rejected = env.client.post(RESULTS, json={**pair(env), "model_id": model["model_id"], "request_id": str(uuid4())})
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["data"]["error_code"] == "MODEL_VERSION_UNAVAILABLE"
    assert rejected.json()["data"]["submission_status"] == "not_accepted"
    worker = InferenceWorker(env.sessions, env.store, Containers(), env.root / "jobs", env.root / "results")
    assert not asyncio.run(worker.run_once())


def test_failed_comparison_replay_does_not_requeue_and_retry_respects_closure(comparison_env, monkeypatch):
    from services.change import submissions
    from services.image import storage

    env = comparison_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    request_id = str(uuid4())
    request = {"request_id": request_id, "model_id": register(env)["model_id"], **pair(env)}
    hashed, resume = pause_input_preparation(monkeypatch, env.source)
    runtime = Containers()
    runtime.failure = "NONZERO_EXIT"
    worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    with ThreadPoolExecutor(max_workers=2) as requests:
        waiting = requests.submit(env.client.post, RESULTS, json=request)
        try:
            assert hashed.wait(10)
            accepted = requests.submit(env.client.post, RESULTS, json=request).result(timeout=5)
            assert accepted.status_code == 202, accepted.text
            assert asyncio.run(worker.run_once())
            assert asyncio.run(worker.run_once())
            [orchestration] = scheduled
            asyncio.run(change_orchestration.run_change_orchestration(*orchestration))
            failure = _result(env, request_id, status_code=422)
            assert failure["error_code"] == "IDENTIFICATION_EXECUTION_FAILED"
        finally:
            resume.set()
        replayed = waiting.result(timeout=10)

    assert replayed.status_code == 202, replayed.text
    assert replayed.json()["data"]["result_id"] == accepted.json()["data"]["result_id"]
    assert replayed.json()["data"]["status"] == "FAILED"
    assert len(scheduled) == 1
    assert not asyncio.run(worker.run_once())

    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    hashed, resume = pause_input_preparation(monkeypatch, env.source)
    retry_id = str(uuid4())
    with ThreadPoolExecutor(max_workers=2) as requests:
        retry = requests.submit(env.client.post, f"{RESULTS}/{request_id}/retry", json={"request_id": retry_id})
        try:
            assert hashed.wait(10)
            closure = requests.submit(confirm_account_closure, env.client).result(timeout=5)
            assert closure.status_code == 200, closure.text
        finally:
            resume.set()
        rejected = retry.result(timeout=10)

    assert rejected.status_code == 404, rejected.text
    assert rejected.json()["message"] == "未找到当前账号，无法提交检测任务，请重新登录"
    assert rejected.json()["data"]["can_resubmit"] is False
    assert env.client.get(f"{RESULTS}/{retry_id}").status_code == 404
    assert not asyncio.run(worker.run_once())


def test_comparison_rollback_does_not_bind_request_to_old_production_version(comparison_env, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    env = comparison_env
    model_id = register(env)["model_id"]
    request_id = str(uuid4())
    request = {"request_id": request_id, "model_id": model_id, **pair(env)}

    async def fail_commit(db):
        raise RuntimeError("受控的受理提交失败")

    with monkeypatch.context() as faults:
        faults.setattr(AsyncSession, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="受控的受理提交失败"):
            env.client.post(RESULTS, json=request)

    assert env.client.get(f"{RESULTS}/{request_id}").status_code == 404
    worker = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    assert not asyncio.run(worker.run_once())

    upgraded = env.client.post("/api/models/upload", data={"model_id": model_id},
                               files={"file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip")})
    assert upgraded.status_code == 200, upgraded.text
    version_id = upgraded.json()["data"]["version_id"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s",
                       (GPU_IMAGE, version_id))
    hashed, resume = pause_input_preparation(monkeypatch, env.source)
    with ThreadPoolExecutor(max_workers=2) as requests:
        waiting = requests.submit(env.client.post, RESULTS, json=request)
        try:
            assert hashed.wait(10)
            switch = requests.submit(env.client.post, f"/api/models/{model_id}/versions/{version_id}/production")
            assert switch.result(timeout=5).status_code == 200
        finally:
            resume.set()
        accepted = waiting.result(timeout=10)
    assert accepted.status_code == 202, accepted.text
    assert asyncio.run(worker.run_once())
    assert asyncio.run(worker.run_once())
    saved = _result(env, request_id)
    assert all(saved[period]["source"]["model"]["version_id"] == version_id for period in ("before", "after"))


@pytest.mark.parametrize("change", [None, "image", "version", "missing", "cleanup"])
def test_comparison_can_resubmit_original_inputs_after_the_in_flight_candidate_fails(comparison_env, monkeypatch, change):
    from crud.change import results as crud_results
    from services.change import submissions

    env = comparison_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    first_id, second_id = str(uuid4()), str(uuid4())
    payload = {"model_id": register(env)["model_id"], **pair(env)}
    first = env.client.post(RESULTS, json={**payload, "request_id": first_id})
    assert first.status_code == 202, first.text
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE change_results SET heartbeat_at=NOW() - INTERVAL '3 minutes' WHERE request_id=%s", (first_id,))

    get_processing_result = crud_results.get_processing_result
    async def fail_before_lookup(*args):
        # The comparison independently reaches a confirmed terminal state
        # before the competing submission can attach its request number.
        with env.connection.cursor() as cursor:
            cursor.execute(
                "UPDATE change_results SET status='FAILED', phase='FAILED', completed_at=NOW() WHERE request_id=%s",
                (first_id,),
            )
        return await get_processing_result(*args)

    request = {**payload, "request_id": second_id}
    with monkeypatch.context() as racing:
        racing.setattr(crud_results, "get_processing_result", fail_before_lookup)
        second = env.client.post(RESULTS, json=request)
    checked = env.client.get(f"{RESULTS}/{second_id}")
    for response in (second, checked):
        assert response.status_code == 409
        assert response.json()["data"] == {
            "request_id": second_id, "error_code": "CHANGE_SUBMISSION_TEMPORARILY_REJECTED",
            "submission_status": "not_accepted", "can_resubmit": True,
        }
    assert len(scheduled) == 1
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT (SELECT count(*) FROM change_results), (SELECT count(*) FROM inference_jobs)")
        assert cursor.fetchone() == (1, 2)

    if change == "image":
        with rasterio.open(env.source, "r+") as image:
            pixels = image.read(1)
            pixels[0, 0] += 1
            image.write(pixels, 1)
    elif change == "missing":
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE images SET img_path=%s WHERE id=%s",
                           (str(env.root / "missing.tif"), payload["before_image_id"]))
    elif change == "version":
        upload = env.client.post("/api/models/upload", data={"model_id": payload["model_id"]}, files={
            "file": ("new-version.zip", gpu_package("success", version="2.0.0"), "application/zip"),
        })
        assert upload.status_code == 200, upload.text
        version_id = upload.json()["data"]["version_id"]
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s",
                           (GPU_IMAGE, version_id))
            cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s",
                           (version_id, payload["model_id"]))
    elif change == "cleanup":
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE inference_jobs SET status='FAILED' WHERE image_path=%s", (str(env.source),))
            assert cursor.rowcount == 1
        blocked = env.client.post(RESULTS, json=request)
        assert blocked.status_code == 409 and "临时文件尚未清理" in blocked.text, blocked.text
        assert blocked.json()["data"]["can_resubmit"] is False
        checked = env.client.get(f"{RESULTS}/{second_id}")
        assert checked.status_code == 409 and checked.json()["data"]["can_resubmit"] is True
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE inference_jobs SET finished_at=NOW(), version_id=NULL WHERE image_path=%s",
                           (str(env.source),))

    resent = env.client.post(RESULTS, json=request)
    if change in (None, "cleanup"):
        assert resent.status_code == 202, resent.text
        assert resent.json()["data"]["result_id"] != first.json()["data"]["result_id"]
        replay = env.client.get(f"{RESULTS}/{second_id}")
        assert replay.json()["data"]["result_id"] == resent.json()["data"]["result_id"]
        assert len(scheduled) == 2
    else:
        assert resent.status_code == (422 if change == "missing" else 409), resent.text
        assert resent.json()["data"]["error_code"] == "INPUT_VERSION_UNAVAILABLE"
        assert resent.json()["data"]["can_resubmit"] is False
        checked = env.client.get(f"{RESULTS}/{second_id}")
        assert checked.status_code == 409 and checked.json()["data"]["can_resubmit"] is False
        assert len(scheduled) == 1
        with env.connection.cursor() as cursor:
            cursor.execute("SELECT (SELECT count(*) FROM change_results), (SELECT count(*) FROM inference_jobs)")
            assert cursor.fetchone() == (1, 2)


def _complete_comparison(env):
    payload = {"model_id": register(env)["model_id"], **pair(env), "request_id": str(uuid4())}
    response = env.client.post(RESULTS, json=payload)
    assert response.status_code == 202, response.text
    runner = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    assert asyncio.run(runner.run_once())
    assert asyncio.run(runner.run_once())
    return payload, _result(env, payload["request_id"])["result_id"]


def test_comparison_pdf_reports_keep_the_saved_matrix_and_require_the_original_legend(comparison_env):
    from pypdf import PdfReader

    from services.exports import pdf_artifacts

    env = comparison_env
    client = env.client
    comparison, result_id = _complete_comparison(env)
    saved = _result(env, comparison["request_id"])
    lifecycle = client.app.state.pdf_reports
    url = "/api/exports/pdf"
    report = {"source": "classification_change", "result_id": str(result_id), "unit": "ha"}
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET capture_date='2025-02-01' WHERE id=%s", (comparison["before_image_id"],))
    original = client.post(url, json=report)
    assert original.status_code == 202, original.text
    original_id = original.json()["data"]["id"]
    assert client.portal.call(lifecycle.process_next)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET capture_date='2025-03-01' WHERE id=%s", (comparison["before_image_id"],))
    detail = client.get(f"{url}/{original_id}").json()["data"]
    revised = client.post(url, json={**report, "operation": "update", "base_export_id": original_id,
                                    "materials_revision": detail["materials_revision"]})
    assert revised.status_code == 202, revised.text
    revised_id = revised.json()["data"]["id"]
    assert client.portal.call(lifecycle.process_next)
    original_content = client.get(f"{url}/{original_id}/preview").content
    revised_content = client.get(f"{url}/{revised_id}/preview").content
    assert "2025-02-01" in PdfReader(BytesIO(original_content)).pages[0].extract_text()
    assert "2025-03-01" in PdfReader(BytesIO(revised_content)).pages[0].extract_text()

    pdf_artifacts.product(original_id).unlink()
    legend = env.root / "artifacts" / str(result_id) / "legend.json"
    held_legend = legend.with_suffix(".aside")
    legend.rename(held_legend)
    rebuild = {**report, "operation": "rebuild", "base_export_id": original_id}
    blocked = client.post(url, json=rebuild)
    assert blocked.status_code == 409 and "转移图例" in blocked.json()["message"]
    assert blocked.json()["data"]["missing_items"] == [{"resource": "transition_artifact"}]
    assert client.get(f"{url}/{revised_id}/preview").content == revised_content
    held_legend.rename(legend)

    before_image_id = comparison["before_image_id"]
    classification_id = saved["before"]["result_id"]
    with env.connection.cursor() as cursor:
        cursor.execute("INSERT INTO user_info (username,phone,password) VALUES ('other','13900000077','fixture') RETURNING id")
        other_id = cursor.fetchone()[0]
        cursor.execute("UPDATE classification_results SET user_id=%s WHERE id=%s", (other_id, classification_id))
    blocked = client.post(url, json=rebuild)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["missing_items"] == [{"period": "before", "resource": "classification"}]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE classification_results SET user_id=%s WHERE id=%s", (env.user.id, classification_id))
        cursor.execute("UPDATE images SET user_id=%s WHERE id=%s", (other_id, before_image_id))
    blocked = client.post(url, json=rebuild)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["missing_items"] == [{"period": "before", "resource": "original"}]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET user_id=%s WHERE id=%s", (env.user.id, before_image_id))

    rebuilt = client.post(url, json=rebuild)
    assert rebuilt.status_code == 202, rebuilt.text
    assert client.portal.call(lifecycle.process_next)
    rebuilt_id = rebuilt.json()["data"]["id"]
    rebuilt_content = client.get(f"{url}/{rebuilt_id}/preview").content
    assert "2025-02-01" in PdfReader(BytesIO(rebuilt_content)).pages[0].extract_text()
    persisted = _result(env, comparison["request_id"])
    assert persisted["matrix_m2"] == saved["matrix_m2"]
    assert persisted["mapping_attempt_id"] == saved["mapping_attempt_id"]


def test_complete_comparison_is_reused_in_the_acceptance_response(comparison_env):
    env = comparison_env
    payload, saved_id = _complete_comparison(env)
    duplicate = {**payload, "request_id": str(uuid4())}
    accepted = env.client.post(RESULTS, json=duplicate)
    assert accepted.status_code == 202, accepted.text
    result = accepted.json()["data"]
    assert result["status"] == "SUCCEEDED"
    assert result["disposition"] == "REUSED"
    assert result["canonical_request_id"] == payload["request_id"]
    assert result["result_id"] == saved_id
    assert result["periods"]["before"]["source"] == "REUSED"
    assert result["periods"]["after"]["source"] == "REUSED"
    assert env.client.get(f"{RESULTS}/{duplicate['request_id']}").json()["data"] == result
    tasks = env.client.get("/api/tasks?kind=classification_change").json()["data"]
    assert tasks["total"] == 1
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert len([item for item in messages if item["operation_type"] == "classification_change"]) == 1


def test_comparison_selection_upgrade_preserves_bindings_and_rollback_preserves_results(comparison_env, monkeypatch):
    from services.change import submissions

    env = comparison_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    model = register(env)
    payload = {**pair(env), "model_id": model["model_id"], "request_id": str(uuid4())}
    original = env.client.post(RESULTS, json=payload)
    assert original.status_code == 202, original.text
    rollback = Path("migrations/rollback/037_change_request_selection.sql").read_text(encoding="utf-8")
    upgrade = Path("migrations/037_change_request_selection.sql").read_text(encoding="utf-8")
    with env.connection.cursor() as cursor:
        cursor.execute(rollback)
        cursor.execute("SELECT request_id, change_result_id FROM change_requests WHERE request_id=%s", (payload["request_id"],))
        assert cursor.fetchone() == (payload["request_id"], original.json()["data"]["result_id"])
        cursor.execute(upgrade)
    alias = {**payload, "request_id": str(uuid4()), "selected_model_version_id": model["version_id"]}
    merged = env.client.post(RESULTS, json=alias)
    assert merged.status_code == 202, merged.text
    assert merged.json()["data"]["result_id"] == original.json()["data"]["result_id"]
    receipt = env.client.get(f"{RESULTS}/{alias['request_id']}").json()["data"]
    assert receipt["inputs"]["selected_model_version_id"] == model["version_id"]
    assert "selected_model_version_id" not in env.client.get(f"{RESULTS}/{payload['request_id']}").json()["data"]["inputs"]
    conflict = env.client.post(RESULTS, json={**alias, "selected_model_version_id": model["version_id"] + 1})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"


def test_reusing_completed_comparison_keeps_the_original_failed_task_separate(comparison_env):
    env = comparison_env
    payload = {**pair(env), "model_id": register(env)["model_id"], "request_id": str(uuid4())}
    failed_id = payload["request_id"]
    first = env.client.post(RESULTS, json=payload)
    assert first.status_code == 202, first.text
    runtime = ComparisonContainers()
    worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    assert asyncio.run(worker.run_once())
    runtime.failure = "NONZERO_EXIT"
    assert asyncio.run(worker.run_once())
    failed = _result(env, failed_id, status_code=422)

    winning_id = str(uuid4())
    second = env.client.post(RESULTS, json={**payload, "request_id": winning_id})
    assert second.status_code == 202, second.text
    assert second.json()["data"]["task_id"] != failed["task_id"]
    runtime.failure = None
    assert asyncio.run(worker.run_once())
    assert not asyncio.run(worker.run_once())
    winning = _result(env, winning_id)

    retry_id = str(uuid4())
    retry_path = f"{RESULTS}/{failed_id}/retry"
    reused = env.client.post(retry_path, json={"request_id": retry_id})
    assert reused.status_code == 202, reused.text
    receipt = reused.json()["data"]
    assert (receipt["disposition"], receipt["task_id"], receipt["canonical_request_id"]) == (
        "REUSED", winning["task_id"], winning_id,
    )
    assert env.client.post(retry_path, json={"request_id": retry_id}).json()["data"] == receipt
    tasks = env.client.get("/api/tasks?kind=classification_change").json()["data"]
    assert {task["id"]: task["status"] for task in tasks["items"]} == {
        failed["task_id"]: "FAILED", winning["task_id"]: "SUCCEEDED",
    }
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert len([item for item in messages if item["operation_type"] == "classification_change"]) == 2

    preview = env.client.post(f"{RESULTS}/history/delete-preview", json={"result_ids": [winning["result_id"]]})
    assert preview.status_code == 200, preview.text
    removed = env.client.post(f"{RESULTS}/history/delete-confirm", json={"confirmation_token": preview.json()["data"]["confirmation_token"]})
    assert removed.status_code == 200, removed.text
    assert env.client.get(f"{RESULTS}/{winning_id}").status_code == 410
    assert env.client.get(f"{RESULTS}/{retry_id}").status_code == 410
    assert _result(env, failed_id, status_code=422)["task_id"] == failed["task_id"]


def test_comparison_waits_for_rebuilding_a_missing_classification_before_reusing_history(comparison_env):
    env = comparison_env
    payload, saved_id = _complete_comparison(env)
    original = _result(env, payload["request_id"])
    before_id = original["periods"]["before"]["result_id"]
    (env.root / "results" / before_id / "classes.tif").unlink()

    request_id = str(uuid4())
    submitted = env.client.post(RESULTS, json={**payload, "request_id": request_id})
    assert submitted.status_code == 202, submitted.text
    deadline = time.monotonic() + 8
    while True:
        pending = env.client.get(f"{RESULTS}/{request_id}")
        assert pending.status_code == 202, pending.text
        data = pending.json()["data"]
        if data["phase"] == "ENSURING_BEFORE":
            break
        assert time.monotonic() < deadline, pending.text
        time.sleep(0.02)
    assert data["result_id"] != saved_id
    assert data["periods"]["before"]["source"] == "CREATED"
    assert data["periods"]["before"]["task_status"] == "QUEUED"
    assert data["periods"]["after"]["source"] == "REUSED"

    runtime = ComparisonContainers()
    worker = InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")
    runtime.failure = "NONZERO_EXIT"
    assert asyncio.run(worker.run_once())
    failed = _result(env, request_id, status_code=422)
    assert failed["periods"]["before"]["task_status"] == "FAILED"
    assert failed["periods"]["after"]["task_status"] == "SUCCEEDED"

    retry_id = str(uuid4())
    accepted = env.client.post(f"{RESULTS}/{request_id}/retry", json={"request_id": retry_id})
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["data"]["periods"]["before"]["task_status"] == "QUEUED"
    runtime.failure = None
    assert asyncio.run(worker.run_once())
    saved = _result(env, retry_id)
    assert saved["result_id"] == saved_id
    assert saved["periods"]["before"]["source"] == "CREATED"
    assert saved["periods"]["before"]["result_id"] == before_id
    assert _result(env, request_id, status_code=422) == failed
    assert _result(env, payload["request_id"]) == original


def test_comparison_request_cannot_bind_to_row_being_merged(comparison_env, monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.dml import Update

    from services.change import submissions

    env = comparison_env
    payload, saved_id = _complete_comparison(env)
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    merging_id, arriving_id = str(uuid4()), str(uuid4())
    async def candidate_not_yet_verified(*args):
        return None

    with monkeypatch.context() as unavailable:
        unavailable.setattr(submissions, "prepare_saved_reuse", candidate_not_yet_verified)
        accepted = env.client.post(RESULTS, json={**payload, "request_id": merging_id})
    assert accepted.status_code == 202, accepted.text
    [orchestration] = scheduled

    rebound, resume = Event(), Event()
    blocker_pid = None
    execute = AsyncSession.execute

    async def pause_merge(db, statement, *args, **kwargs):
        nonlocal blocker_pid
        result = await execute(db, statement, *args, **kwargs)
        if isinstance(statement, Update) and statement.table.name == "change_requests":
            if not rebound.is_set():
                blocker_pid = await db.scalar(text("SELECT pg_backend_pid()"))
                rebound.set()
                assert await asyncio.to_thread(resume.wait, 10)
        return result

    def run_merge():
        asyncio.run(change_orchestration.run_change_orchestration(*orchestration))

    with monkeypatch.context() as held:
        held.setattr(AsyncSession, "execute", pause_merge)
        with ThreadPoolExecutor(max_workers=2) as tasks:
            merging = tasks.submit(run_merge)
            try:
                assert rebound.wait(5)
                arriving = tasks.submit(env.client.post, RESULTS, json={**payload, "request_id": arriving_id})
                wait_for_blocked_request(env, blocker_pid, arriving)
            finally:
                resume.set()
            merging.result(timeout=10)
            response = arriving.result(timeout=10)

    assert response.status_code == 202, response.text
    for work in scheduled[1:]:
        asyncio.run(change_orchestration.run_change_orchestration(*work))
    assert _result(env, merging_id)["result_id"] == saved_id
    assert _result(env, arriving_id)["result_id"] == saved_id


def test_comparison_replay_of_deleted_merge_binding_requires_new_request_id(comparison_env):
    env = comparison_env
    payload, saved_id = _complete_comparison(env)
    replay_payload = {**payload, "request_id": str(uuid4())}
    accepted = env.client.post(RESULTS, json=replay_payload)
    assert accepted.status_code == 202, accepted.text
    assert _result(env, replay_payload["request_id"])["result_id"] == saved_id

    preview = env.client.post(f"{RESULTS}/history/delete-preview", json={"result_ids": [saved_id]})
    assert preview.status_code == 200, preview.text
    deleted = env.client.post(f"{RESULTS}/history/delete-confirm", json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert deleted.status_code == 200, deleted.text

    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET img_path = 'replaced.tif' WHERE id=%s", (payload["before_image_id"],))
        cursor.execute("UPDATE system_models SET production_version_id=NULL WHERE id=%s", (payload["model_id"],))
        cursor.execute("SELECT (SELECT count(*) FROM change_results), (SELECT count(*) FROM inference_jobs)")
        before = cursor.fetchone()

    for old in (payload, replay_payload):
        replayed = env.client.post(RESULTS, json=old)
        assert replayed.status_code == 410, replayed.text
        assert replayed.json()["data"]["error_code"] == "CHANGE_RESULT_DELETED"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT (SELECT count(*) FROM change_results), (SELECT count(*) FROM inference_jobs)")
        assert cursor.fetchone() == before
        cursor.execute("UPDATE images SET img_path=%s WHERE id=%s", (str(env.source), payload["before_image_id"]))
        cursor.execute("""UPDATE system_models SET production_version_id=(
            SELECT id FROM system_model_versions WHERE model_id=%s
        ) WHERE id=%s""", (payload["model_id"], payload["model_id"]))
    new = env.client.post(RESULTS, json={**payload, "request_id": str(uuid4())})
    assert new.status_code == 202, new.text
    assert new.json()["data"]["result_id"] != saved_id
