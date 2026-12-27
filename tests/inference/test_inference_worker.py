"""HTTP business contract and durable worker with a controlled container boundary."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import os
import shutil
import json
import subprocess
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import numpy as np
import psycopg2
import pytest
import rasterio
from rasterio.transform import from_origin
from sqlalchemy.ext.asyncio import async_sessionmaker
from fastapi.testclient import TestClient

from tests.support.inference import Containers, register, run_standalone_cli, submit, worker
from tests.support.worker_fixtures import GPU_IMAGE, gpu_package
from tests.support.postgres import POSTGRES_MARKS

pytestmark = POSTGRES_MARKS


def test_history_keeps_complete_production_identity_and_hides_private_hashes(inference_env):
    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    assert asyncio.run(worker(env, Containers()).run_once())
    detail = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    identity = detail["source"]["model"]
    assert identity["version_id"] == model["version_id"]
    assert identity["version"] == "1.0.0"
    assert identity["image_digest"] == GPU_IMAGE
    assert len(identity["code_config_sha256"]) == 64
    assert len(identity["weight_sha256"]) == 64
    assert detail["grid"]["width"] == 9
    assert detail["completed_at"] is not None
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='OFFLINE' WHERE id=%s", (model["version_id"],))
        cursor.execute("UPDATE system_models SET production_version_id=NULL WHERE id=%s", (model["model_id"],))
    env.user.is_admin = False
    for path in (f"/{result_id}", f"/history/{result_id}", "/history"):
        response = env.client.get("/api/identification-results" + path)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        item = data["items"][0] if path == "/history" else data
        assert item["model_available"] is False
        assert item["source"]["model"] == {"id": model["model_id"], "name": identity["name"],
                                           "version_id": model["version_id"], "version": "1.0.0"}
        serialized = json.dumps(item)
        for secret in (identity["code_config_sha256"], identity["weight_sha256"], GPU_IMAGE):
            assert secret not in serialized
        assert "package_sha256" not in serialized
    env.user.is_admin = True
    restored = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    assert restored["source"]["model"] == identity


def test_completed_history_already_contains_six_areas_excluding_nodata(inference_env):
    env = inference_env
    with rasterio.open(env.source, "w", driver="GTiff", width=9, height=1, count=3,
                       dtype="uint8", crs="EPSG:4326", transform=from_origin(110, 30, .01, .01), nodata=0) as ds:
        pixels = np.full((3, 1, 9), 5, dtype=np.uint8)
        pixels[:, 0, [1, 7, 8]] = 0
        ds.write(pixels)

    class SixClasses(Containers):
        def validate(self, *args, **kwargs):
            report, logs = super().validate(*args, **kwargs)
            workspace = args[2]
            with rasterio.open(workspace / "output" / "mask.tif", "r+") as ds:
                ds.write(np.array([[0, 255, 1, 2, 3, 4, 5, 255, 255]], dtype=np.uint8), 1)
            return report, logs

    result_id = submit(env, register(env))
    assert asyncio.run(worker(env, SixClasses()).run_once())
    detail = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    assert detail["area_status"] == "SUCCEEDED"
    # WGS84 geodesic area of a 0.01° cell at 29.99–30°N, independently
    # recorded by the existing geographic-area worked example.
    assert detail["class_area_m2"] == pytest.approx([1069626.783188343] * 6, rel=1e-10)
    assert detail["area_completed_at"] is not None
    assert detail["grid"]["bounds"] == pytest.approx([110, 29.99, 110.09, 30])
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT classes_path, valid_mask_path FROM classification_results WHERE id=%s", (result_id,))
        classes_path, valid_path = cursor.fetchone()
    with rasterio.open(classes_path) as classes, rasterio.open(valid_path) as valid:
        assert classes.crs.to_epsg() == 4326
        assert classes.transform == from_origin(110, 30, .01, .01)
        assert valid.read(1).tolist() == [[1, 0, 1, 1, 1, 1, 1, 0, 0]]


def test_production_switch_keeps_history_pinned_and_never_enqueues_inference(inference_env):
    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    runtime = Containers()
    consumer = worker(env, runtime)
    assert asyncio.run(consumer.run_once())
    before = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    upload = env.client.post("/api/models/upload", data={"model_id": model["model_id"]},
                            files={"file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip")})
    assert upload.status_code == 200, upload.text
    version_id = upload.json()["data"]["version_id"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (GPU_IMAGE, version_id))
        cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s", (version_id, model["model_id"]))
    env.source.unlink()
    after = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    listing = env.client.get("/api/identification-results/history").json()["data"]
    assert after["source"] == before["source"]
    assert after["class_area_m2"] == before["class_area_m2"]
    assert after["completed_at"] == before["completed_at"]
    assert after["model_available"] is False
    assert listing["items"][0]["model_available"] is False
    assert listing["items"][0]["source"] == before["source"]
    assert after["render_status"] == "AVAILABLE"
    assert asyncio.run(consumer.run_once()) is False


def test_legacy_queue_history_resolves_exact_version_without_rewriting_snapshot(inference_env):
    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    assert asyncio.run(worker(env, Containers()).run_once())
    detail = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    snapshot = {"image": detail["source"]["image"], "model": {
        key: value for key, value in detail["source"]["model"].items() if key in ("id", "name", "version_id", "version")
    }}
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE classification_results SET source_snapshot=%s WHERE id=%s", (json.dumps(snapshot), result_id))
        cursor.execute("UPDATE system_model_versions SET status='OFFLINE' WHERE id=%s", (model["version_id"],))
    restored = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    listing = env.client.get("/api/identification-results/history").json()["data"]["items"]
    assert restored["source"] == listing[0]["source"] == detail["source"]
    assert restored["source"]["model"]["image_digest"] == GPU_IMAGE
    assert restored["source"]["model"]["version_id"] == model["version_id"]
    assert restored["model_available"] is False and listing[0]["model_available"] is False
    env.user.is_admin = False
    listing = env.client.get("/api/identification-results/history").json()["data"]["items"]
    restored = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    assert restored["source"] == listing[0]["source"] == snapshot
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT source_snapshot FROM classification_results WHERE id=%s", (result_id,))
        assert cursor.fetchone()[0] == snapshot


def test_pinned_production_job_is_queued_then_succeeds_and_can_render_preview(inference_env):
    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    detail = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert (detail["status"], detail["task_status"]) == ("PROCESSING", "QUEUED")
    assert env.client.delete(f'/api/models/{model["model_id"]}').status_code == 409
    runtime = Containers()
    assert asyncio.run(worker(env, runtime).run_once())
    detail = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert (detail["status"], detail["task_status"]) == ("SUCCEEDED", "SUCCEEDED")
    assert detail["source"]["model"]["version_id"] == model["version_id"]
    preview = env.client.post("/api/segment", json={"image_id": env.image_id, "model_id": model["model_id"],
        "bbox": "500000,3199994.4,500007.2,3200000", "width": 9, "height": 7, "srs": "EPSG:4528"})
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["image"].startswith("data:image/png;base64,")
    assert runtime.cleaned
    assert not list((env.root / "jobs").iterdir())


def test_missing_success_artifacts_are_regenerated_instead_of_reused(inference_env):
    env = inference_env
    model, runtime = register(env), Containers()
    result_id = submit(env, model)
    assert asyncio.run(worker(env, runtime).run_once())
    (env.root / "results" / result_id / "valid_mask.tif").unlink()
    detail = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert detail["status"] == "SUCCEEDED"
    assert detail["artifact_check"]["status"] == "MISSING"
    repair_id = submit(env, model)
    assert repair_id != result_id
    assert asyncio.run(worker(env, runtime).run_once())
    assert env.client.get(f"/api/identification-results/{result_id}").json()["data"]["artifact_check"]["status"] == "AVAILABLE"


@pytest.mark.parametrize("failure", ["TIMEOUT", "OOM", "NONZERO_EXIT", "OUTPUT_MISSING", "CLASS_OUT_OF_RANGE", "SPATIAL_METADATA_MISMATCH"])
def test_failed_container_reports_structured_failure_without_reusable_artifacts(inference_env, failure):
    env = inference_env
    result_id = submit(env, register(env))
    runtime = Containers()
    runtime.failure = failure
    assert asyncio.run(worker(env, runtime).run_once())
    data = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert data["status"] == "FAILED"
    assert data["failure"]["code"] == failure
    assert not (env.root / "results" / result_id).exists()
    assert not list((env.root / "jobs").iterdir())
    runtime.failure = None
    retry_id = submit(env, {"model_id": data["source_model_id"]})
    assert retry_id != result_id
    assert asyncio.run(worker(env, runtime).run_once())
    assert env.client.get(f"/api/identification-results/{retry_id}").json()["data"]["status"] == "SUCCEEDED"
    assert env.client.get(f"/api/identification-results/{result_id}").json()["data"] == data


@pytest.mark.parametrize("failure", ["NONZERO_EXIT", "TIMEOUT"])
def test_failed_identification_releases_model_and_keeps_owner_error_out_of_history(inference_env, failure):
    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    runtime = Containers()
    runtime.failure = failure
    assert asyncio.run(worker(env, runtime).run_once())

    path = f"/api/identification-results/{result_id}"
    before = env.client.get(path).json()["data"]
    assert before["status"] == "FAILED"
    assert before["failure"]["code"] == failure
    history = env.client.get("/api/identification-results/history").json()["data"]
    assert history["total"] == 0

    deleted = env.client.delete(f"/api/models/{model['model_id']}")
    assert deleted.status_code == 200, deleted.text
    after = env.client.get(path).json()["data"]
    assert after["failure"] == before["failure"]
    assert after["failure_detail"] == before["failure_detail"]
    assert after["source"]["model"]["version_id"] == model["version_id"]
    assert after["model_available"] is False
    retry = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": model["model_id"]})
    assert retry.status_code == 404, retry.text


def test_change_models_are_rejected_at_both_business_entrypoints(inference_env):
    env = inference_env
    change = register(env, paired=True)
    payload = {"image_id": env.image_id, "model_id": change["model_id"]}
    assert env.client.post("/api/identification-results", json=payload).status_code == 422
    payload.update(bbox="500000,3199994.4,500007.2,3200000", width=9, height=7, srs="EPSG:4528")
    assert env.client.post("/api/segment", json=payload).status_code == 422
    assert env.client.get("/api/models/list", params={"business": "land-cover"}).json()["data"]["items"] == []


def test_two_gpus_run_concurrently_third_queues_and_new_worker_does_not_recover_live_jobs(inference_env):
    env = inference_env
    results = [submit(env, register(env)) for _ in range(3)]
    first, second, third = Containers(), Containers(), Containers()
    first.release.clear()
    second.release.clear()
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(asyncio.run, worker(env, first).run_once())
        assert first.started.wait(10)
        two = pool.submit(asyncio.run, worker(env, second).run_once())
        assert second.started.wait(10)
        try:
            assert not asyncio.run(worker(env, third).run_once())
            assert not third.cleaned
            assert env.client.get(f"/api/identification-results/{results[2]}").json()["data"]["task_status"] == "QUEUED"
            assert first.used_devices == [["GPU-fixture-0"]]
            assert second.used_devices == [["GPU-fixture-1"]]
        finally:
            first.release.set()
            second.release.set()
        assert one.result(10) and two.result(10)
    assert asyncio.run(worker(env, third).run_once())
    assert third.used_devices == [["GPU-fixture-0"]]


@pytest.mark.parametrize("resume_at", ["replacement-running", "replacement-finished", "before-workspace"])
def test_late_worker_cannot_publish_after_a_new_attempt_replaces_the_interrupted_job(inference_env, monkeypatch, resume_at):
    from sqlalchemy.exc import DBAPIError

    from model_worker.gpu_queue import gpu_lock_key

    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    result_path = f"/api/identification-results/{result_id}"

    class ObservableContainers(Containers):
        def engine_id(self):
            return "fixture-docker-engine"

        def inspect_inference(self, name, image_digest, workspace, devices, *, container_id):
            # The delayed Worker has not created its original Docker container.
            return None

        def validate(self, *args, on_container_created, **kwargs):
            return super().validate(*args, **kwargs)

    class LateContainer(ObservableContainers):
        def validate(self, manifest, digest, workspace, name, *, source_path, cleanup_on_exit,
                     on_inference_started=None, on_container_created):
            original = source_path.read_bytes()
            self.started.set()
            assert self.release.wait(20), "test did not release old container"
            workspace.mkdir(exist_ok=True)
            source_path.write_bytes(original)
            return super().validate(manifest, digest, workspace, name, source_path=source_path,
                                    cleanup_on_exit=cleanup_on_exit, on_inference_started=on_inference_started,
                                    on_container_created=on_container_created)

    old = ObservableContainers() if resume_at == "before-workspace" else LateContainer()
    replacement = ObservableContainers()
    old.release.clear()
    replacement.release.clear()
    old_worker, new_worker = worker(env, old), worker(env, replacement)
    if resume_at == "before-workspace":
        assign_devices = old_worker.assign_devices

        def pause_after_claim(devices):
            assign_devices(devices)
            if devices is not None:
                old.started.set()
                assert old.release.wait(20), "test did not release old worker after claim"

        monkeypatch.setattr(old_worker, "assign_devices", pause_after_claim)

    with ThreadPoolExecutor(max_workers=2) as pool:
        old_run = pool.submit(asyncio.run, old_worker.run_once())
        try:
            assert old.started.wait(10)
            with env.connection.cursor() as cursor:
                cursor.execute("SELECT id, worker_id, container_name FROM inference_jobs WHERE result_id=%s AND status='RUNNING'", (result_id,))
                job_id, old_owner, old_container = cursor.fetchone()
                assert old_owner and old_container
                lock = gpu_lock_key("job:" + job_id)
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", (lock,))
                assert cursor.fetchone() == (False,)
            assert not asyncio.run(new_worker.run_once())
            assert not replacement.cleaned

            # Drop only the job's lock connection while the original Docker
            # thread is still able to return output from the old attempt.
            with env.connection.cursor() as cursor:
                cursor.execute("""
                    SELECT pg_terminate_backend(pid, 5000) FROM pg_locks
                     WHERE locktype='advisory' AND granted AND objsubid=1
                       AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                       AND classid::bigint=%s AND objid::bigint=%s
                """, ((lock >> 32) & 0xFFFFFFFF, lock & 0xFFFFFFFF))
                assert cursor.fetchall() == [(True,)]
            asyncio.run(new_worker.recover())
            assert env.client.get(result_path).json()["data"]["task_status"] == "QUEUED"
            assert not (env.root / "jobs" / old_container).exists()

            replacement_id = submit(env, model)
            assert replacement_id == result_id
            replacement_path = f"/api/identification-results/{replacement_id}"
            saved = env.root / "results" / replacement_id
            new_run = pool.submit(asyncio.run, new_worker.run_once())
            assert replacement.started.wait(10)
            with env.connection.cursor() as cursor:
                cursor.execute("SELECT worker_id, container_name, gpu_devices FROM inference_jobs WHERE result_id=%s", (replacement_id,))
                owner, container, devices = cursor.fetchone()
                assert owner and owner != old_owner and container != old_container
                assert devices == ["GPU-fixture-1"]

            if resume_at != "replacement-running":
                replacement.release.set()
                assert new_run.result(10)
                assert env.client.get(replacement_path).json()["data"]["task_status"] == "SUCCEEDED"
                before = (saved / "classes.tif").read_bytes()

            old.release.set()
            with pytest.raises(DBAPIError):
                old_run.result(10)
            if resume_at == "replacement-running":
                assert env.client.get(replacement_path).json()["data"]["task_status"] == "RUNNING"
                with env.connection.cursor() as cursor:
                    cursor.execute("SELECT execution_stage FROM inference_jobs WHERE result_id=%s", (replacement_id,))
                    assert cursor.fetchone() == ("PREPARING",)
                assert not saved.exists()
            else:
                assert (saved / "classes.tif").read_bytes() == before
            assert not (env.root / "jobs" / old_container).exists()
        finally:
            old.release.set()
            replacement.release.set()
        assert new_run.result(10)

    completed = env.client.get(replacement_path).json()["data"]
    assert (completed["status"], completed["task_status"]) == ("SUCCEEDED", "SUCCEEDED")
    with rasterio.open(saved / "classes.tif") as classes:
        assert classes.read(1).max() == 1
    assert not list((env.root / "jobs").iterdir())


def test_unverifiable_legacy_execution_preserves_files_and_prevents_retry(inference_env):
    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    final = env.root / "results" / result_id
    final.mkdir(parents=True)
    (final / "classes.tif").write_bytes(b"published before lost database transaction")
    temporary = final.parent / f".{result_id}.interrupted.tmp"
    temporary.mkdir()
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE inference_jobs SET status='RUNNING', container_name='rs-infer-orphan', gpu_devices='[\"GPU-fixture-0\"]' WHERE result_id=%s", (result_id,))
    orphan = env.root / "jobs" / "rs-infer-orphan"
    orphan.mkdir(parents=True)
    runtime = Containers()
    asyncio.run(worker(env, runtime).recover())
    assert not runtime.cleaned
    assert final.is_dir() and orphan.is_dir() and temporary.is_dir()
    assert env.client.get(f"/api/identification-results/{result_id}").json()["data"]["task_status"] == "RUNNING"
    retry_id = submit(env, model)
    assert retry_id == result_id
    assert not asyncio.run(worker(env, runtime).run_once())


def test_changed_input_fails_without_running_container(inference_env):
    env = inference_env
    result_id = submit(env, register(env))
    env.source.write_bytes(b"replaced after submission")
    runtime = Containers()
    assert asyncio.run(worker(env, runtime).run_once())
    data = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert data["failure"]["code"] == "INPUT_CHANGED"
    assert not runtime.started.is_set()
    assert not list((env.root / "jobs").iterdir())


@pytest.mark.parametrize("binary", [False, True], ids=["identification", "binary-change"])
@pytest.mark.parametrize("change", ["missing-before-copy", "replaced-during-copy", "deleted-after-validation"])
def test_worker_uses_only_a_verified_input_copy(inference_env, monkeypatch, binary, change):
    from tests.support import binary_change

    env = inference_env
    if binary:
        model = binary_change.register_binary(env)
        task = binary_change.submit(env, {**binary_change.pair(env), "model_id": model["model_id"]})
        endpoint = f"{binary_change.TASKS}/{task['task_id']}"
        runtime = binary_change.BinaryContainers()
        runner = binary_change.consumer(env, runtime)
    else:
        result_id = submit(env, register(env))
        endpoint = f"/api/identification-results/{result_id}"
        runtime = Containers()
        runner = worker(env, runtime)

    if change == "missing-before-copy":
        env.source.unlink()
    elif change == "replaced-during-copy":
        original_copy = shutil.copyfile

        def replace_during_copy(source, target, *args, **kwargs):
            if Path(source) != env.source:
                return original_copy(source, target, *args, **kwargs)
            with Path(source).open("rb", buffering=0) as original, Path(target).open("wb") as copy:
                copy.write(original.read(4))
                # In-place overwrite leaves the copier reading from the same open file.
                Path(source).write_bytes(b"replacement content")
                original.seek(4)
                copy.write(original.read())
            return target

        monkeypatch.setattr(shutil, "copyfile", replace_during_copy)
    else:
        original_validate = runtime.validate

        def remove_source_then_predict(*args, **kwargs):
            env.source.unlink()
            return original_validate(*args, **kwargs)

        monkeypatch.setattr(runtime, "validate", remove_source_then_predict)

    assert asyncio.run(runner.run_once())
    response = env.client.get(endpoint)
    assert response.status_code == 200, response.text
    task = response.json()["data"]
    if change == "deleted-after-validation":
        assert task["status"] == "SUCCEEDED" and runtime.started.is_set()
    else:
        code = "WORKER_ERROR" if not binary and change == "missing-before-copy" else "INPUT_CHANGED"
        assert task["status"] == "FAILED"
        assert task["failure"]["code"] == code
        assert not runtime.started.is_set()
    assert not list((env.root / "jobs").iterdir())


@pytest.mark.parametrize("failure", ["acknowledgement", "cancellation"])
def test_committed_inference_success_survives_lost_acknowledgement(inference_env, failure):
    from sqlalchemy.ext.asyncio import AsyncSession
    from inference_worker.worker import InferenceWorker
    from models.inference_jobs import InferenceJob

    env = inference_env
    result_id = submit(env, register(env))

    class Database(AsyncSession):
        async def commit(self):
            publishing = any(isinstance(item, InferenceJob) and item.status == "SUCCEEDED" for item in self.identity_map.values())
            await super().commit()
            if publishing:
                if failure == "cancellation":
                    raise asyncio.CancelledError
                raise OSError("COMMIT acknowledgement lost")

    sessions = async_sessionmaker(env.sessions.kw["bind"], class_=Database, expire_on_commit=False)
    consumer = InferenceWorker(sessions, env.store, Containers(), env.root / "jobs", env.root / "results")
    if failure == "cancellation":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(consumer.run_once())
    else:
        assert asyncio.run(consumer.run_once())
    data = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert (data["status"], data["task_status"], data["failure"]) == ("SUCCEEDED", "SUCCEEDED", None)
    assert (env.root / "results" / result_id / "classes.tif").is_file()


def test_preview_queue_wait_is_bounded_and_returns_explicit_unavailable(inference_env, monkeypatch):
    from services.inference.queue import get_inference_runtime
    env = inference_env
    model = register(env)
    runtime = get_inference_runtime()
    original = runtime.wait

    async def short_wait(db, result_id):
        return await original(db, result_id, timeout_seconds=.01)

    monkeypatch.setattr(runtime, "wait", short_wait)
    response = env.client.post("/api/segment", json={"image_id": env.image_id, "model_id": model["model_id"],
        "bbox": "500000,3199994.4,500007.2,3200000", "width": 9, "height": 7, "srs": "EPSG:4528"})
    assert response.status_code == 503
    assert response.json()["data"]["error_code"] == "INFERENCE_UNAVAILABLE"


def test_pending_build_container_blocks_its_gpu_until_cleanup_is_confirmed(inference_env):
    env = inference_env
    model = register(env)
    result_id = submit(env, model)

    class SingleGpu(Containers):
        def gpu_candidates(self, manifest, digest):
            return ["GPU-fixture-0"]

    with env.connection.cursor() as cursor:
        cursor.execute("INSERT INTO model_build_attempts (version_id,stage,container_name,result) VALUES (%s,'FAILED','orphan-build','{\"gpu_devices\":[\"GPU-fixture-0\"]}')", (model["version_id"],))
    runtime = SingleGpu()
    assert not asyncio.run(worker(env, runtime).run_once())
    assert env.client.get(f"/api/identification-results/{result_id}").json()["data"]["task_status"] == "QUEUED"
    assert not runtime.started.is_set()
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE model_build_attempts SET finished_at=now() WHERE container_name='orphan-build'")
    assert asyncio.run(worker(env, runtime).run_once())


@pytest.mark.parametrize("signal_on", [None, 2, 3], ids=["no-predict", "predicting", "quick-exit"])
def test_docker_progress_requires_runner_confirmation(inference_env, monkeypatch, signal_on):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime
    from tests.support.worker_fixtures import gpu_config

    env = inference_env
    result_id = submit(env, register(env))
    inspections = 0

    def current_stage():
        with env.connection.cursor() as cursor:
            cursor.execute("SELECT status, execution_stage FROM inference_jobs WHERE result_id=%s", (result_id,))
            return cursor.fetchone()

    def docker(arguments, **kwargs):
        nonlocal inspections
        stdout = ""
        if arguments[0] == "nvidia-smi":
            stdout = "GPU-fixture-0, 8.6, 580.0, 8192"
        elif arguments[1] == "info":
            stdout = "fixture-docker-engine"
        elif arguments[1:3] == ["image", "inspect"]:
            stdout = json.dumps([{"Id": GPU_IMAGE}])
        elif arguments[1] == "create":
            assert "RS_REPORT_INFERENCE_STARTED=1" in arguments
            stdout = arguments[3].removeprefix("rs-infer-") * 2
        elif arguments[1] == "start":
            assert current_stage() == ("RUNNING", "PREPARING")
        elif arguments[1] == "inspect":
            inspections += 1
            stage = "INFERENCING" if signal_on is not None and inspections > signal_on else "PREPARING"
            assert current_stage() == ("RUNNING", stage)
            if inspections == signal_on:
                (env.root / "jobs" / arguments[2] / "output" / ".rs-inference-started").touch()
            running = inspections < 3
            stdout = json.dumps([{"State": {"Running": running, "OOMKilled": False, "ExitCode": 2}}])
        elif arguments[1] == "logs":
            assert current_stage() == ("RUNNING", "INFERENCING" if signal_on else "PREPARING")
        else:
            assert arguments[1] in {"container", "rm"}, arguments
        return subprocess.CompletedProcess(arguments, 0, stdout, "")

    assert current_stage() == ("QUEUED", None)
    monkeypatch.setattr(subprocess, "run", docker)
    consumer = worker(env, DockerRuntime(WorkerConfig.model_validate(gpu_config())))
    assert asyncio.run(consumer.run_once())
    assert inspections == 3
    assert current_stage() == ("FAILED", None)
    assert not list((env.root / "jobs").iterdir())


@pytest.mark.parametrize("inference_env", ["migration"], indirect=True)
def test_execution_stage_migration_rolls_back_without_rewriting_legacy_jobs(inference_env):
    env = inference_env
    result_id = submit(env, register(env))
    upgrade = Path("migrations/019_inference_job_execution_stage.sql").read_text(encoding="utf-8")
    rollback = Path("migrations/rollback/019_inference_job_execution_stage.sql").read_text(encoding="utf-8")
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE inference_jobs SET status='RUNNING', worker_id='old-worker' WHERE result_id=%s", (result_id,))
        cursor.execute("SELECT id, version_id, status, worker_id FROM inference_jobs WHERE result_id=%s", (result_id,))
        legacy_job = cursor.fetchone()
        cursor.execute(rollback)
        with pytest.raises(psycopg2.errors.UndefinedColumn):
            cursor.execute("SELECT execution_stage FROM inference_jobs")
        cursor.execute("SELECT id, version_id, status, worker_id FROM inference_jobs WHERE result_id=%s", (result_id,))
        assert cursor.fetchone() == legacy_job

        cursor.execute(upgrade)
        cursor.execute(upgrade)
        cursor.execute("SELECT id, version_id, status, worker_id, execution_stage FROM inference_jobs WHERE result_id=%s", (result_id,))
        assert cursor.fetchone() == (*legacy_job, None)
        with pytest.raises(psycopg2.errors.CheckViolation):
            cursor.execute("UPDATE inference_jobs SET execution_stage='Docker started' WHERE result_id=%s", (result_id,))


@pytest.mark.parametrize("failed_cleanup", ["container", "workspace"])
def test_cleanup_failure_prevents_delete_and_retry_until_recovered(inference_env, monkeypatch, failed_cleanup):
    from model_worker import runtime as docker_runtime
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, RuntimeFailure
    from tests.support.worker_cli import ControlledDocker
    from tests.support.worker_fixtures import gpu_config

    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    model_path = f"/api/models/{model['model_id']}"
    result_path = f"/api/identification-results/{result_id}"
    request = {"image_id": env.image_id, "model_id": model["model_id"]}
    cleanup_unavailable = True
    remove_workspace = shutil.rmtree
    engine = ControlledDocker("success")

    def docker(arguments, **kwargs):
        command = arguments[1:3]
        if command[0] == "start":
            engine.states[arguments[2]].update(Status="running", Running=True)
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if command[0] == "rm" and cleanup_unavailable and failed_cleanup == "container":
            return subprocess.CompletedProcess(arguments, 1, "", "engine unavailable")
        if command == ["container", "inspect"] and arguments[3] not in engine.containers:
            return subprocess.CompletedProcess(arguments, 1, "", "No such container")
        return engine(arguments)

    def rmtree(path, *args, **kwargs):
        if Path(path).parent == env.root / "jobs" and cleanup_unavailable and failed_cleanup == "workspace":
            raise PermissionError("workspace is still busy")
        return remove_workspace(path, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", docker)
    monkeypatch.setattr(docker_runtime, "time", SimpleNamespace(monotonic=iter((0, 1000)).__next__))
    monkeypatch.setattr(shutil, "rmtree", rmtree)
    consumer = worker(env, DockerRuntime(WorkerConfig.model_validate(gpu_config())))
    with pytest.raises(RuntimeFailure, match="停止消费"):
        asyncio.run(consumer.run_once())
    before = env.client.get(result_path).json()["data"]
    assert before["status"] == "FAILED"
    assert before["task_status"] == "TIMEOUT"
    assert before["failure"]["code"] == "TIMEOUT"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT execution_stage FROM inference_jobs WHERE result_id=%s", (result_id,))
        assert cursor.fetchone() == (None,)
    assert env.client.get("/api/identification-results/history").json()["data"]["total"] == 0
    assert env.client.post("/api/identification-results", json=request).status_code == 409
    blocked = env.client.delete(model_path)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["versions"][0]["accounts"][0]["records"] == [
        {"record_type": "identification_cleanup_pending", "count": 1},
    ]

    cleanup_unavailable = False
    asyncio.run(consumer.recover())
    assert not list((env.root / "jobs").iterdir())
    after = env.client.get(result_path).json()["data"]
    assert after["task_status"] == "TIMEOUT"
    assert after["failure"] == before["failure"]
    assert after["failure_detail"] == before["failure_detail"]
    assert env.client.delete(model_path).status_code == 200


def test_queue_constraints_reject_invalid_state_and_unknown_version(inference_env):
    env = inference_env
    result_id = submit(env, register(env))
    with env.connection.cursor() as cursor:
        with pytest.raises(psycopg2.errors.CheckViolation):
            cursor.execute("UPDATE inference_jobs SET status='UNKNOWN' WHERE result_id=%s", (result_id,))
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            cursor.execute("UPDATE inference_jobs SET version_id=-1 WHERE result_id=%s", (result_id,))
        with pytest.raises(psycopg2.errors.CheckViolation):
            cursor.execute("UPDATE inference_jobs SET version_id=NULL WHERE result_id=%s", (result_id,))
        with pytest.raises(psycopg2.errors.CheckViolation):
            cursor.execute("UPDATE inference_jobs SET status='TIMEOUT', version_id=NULL WHERE result_id=%s", (result_id,))


def test_recovery_rechecks_a_retry_queued_after_its_initial_scan(inference_env):
    from inference_worker.worker import InferenceWorker

    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    runtime = Containers()
    runtime.failure = "TIMEOUT"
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
            if not await asyncio.to_thread(resume.wait, 20):
                raise RuntimeError("test did not resume recovery")

    recovery_runtime = Containers()
    recovering = InferenceWorker(paused_sessions, env.store, recovery_runtime, env.root / "jobs", env.root / "results")
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(asyncio.run, worker(env, runtime).run_once())
        assert runtime.started.wait(10)
        recovery = pool.submit(asyncio.run, recovering.recover())
        try:
            assert scanned.wait(10)
            runtime.release.set()
            assert running.result(10)
            assert env.client.get(f"/api/identification-results/{result_id}").json()["data"]["task_status"] == "TIMEOUT"
            retry_id = submit(env, model)
            assert retry_id != result_id
        finally:
            runtime.release.set()
            resume.set()
        recovery.result(10)
    assert not recovery_runtime.cleaned
    assert env.client.get(f"/api/identification-results/{retry_id}").json()["data"]["task_status"] == "QUEUED"
    assert asyncio.run(worker(env, Containers()).run_once())
    assert env.client.get(f"/api/identification-results/{retry_id}").json()["data"]["status"] == "SUCCEEDED"


@pytest.mark.parametrize("first_outcome", ["TIMEOUT", "SUCCEEDED"])
def test_requeued_identity_uses_reuploaded_identical_image_after_original_is_deleted(inference_env, first_outcome):
    env = inference_env
    model = register(env)
    result_id = submit(env, model)
    runtime = Containers()
    runtime.failure = "TIMEOUT" if first_outcome == "TIMEOUT" else None
    assert asyncio.run(worker(env, runtime).run_once())
    if first_outcome == "SUCCEEDED":
        (env.root / "results" / result_id / "valid_mask.tif").unlink()
    replacement = env.root / "replacement.tif"
    shutil.copyfile(env.source, replacement)
    env.source.unlink()
    with env.connection.cursor() as cursor:
        cursor.execute("DELETE FROM images WHERE id=%s", (env.image_id,))
        cursor.execute("INSERT INTO images (user_id,image_name,img_path) VALUES (%s,'重传同内容影像',%s) RETURNING id", (env.user.id, str(replacement)))
        env.image_id = cursor.fetchone()[0]
    retry_id = submit(env, model)
    assert retry_id != result_id
    runtime.failure = None
    assert asyncio.run(worker(env, runtime).run_once())
    assert env.client.get(f"/api/identification-results/{retry_id}").json()["data"]["status"] == "SUCCEEDED"


@pytest.mark.parametrize("command", ["--once", "--recover-only"])
def test_standalone_cli_persists_failure_without_web_model_registration(inference_env, command):
    from tests.support.worker_fixtures import gpu_config

    env = inference_env
    model = register(env, image_digest="sha256:" + "f" * 64)
    result_id = submit(env, model)
    if command == "--recover-only":
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE inference_jobs SET status='RUNNING' WHERE result_id=%s", (result_id,))
    result = run_standalone_cli(env, gpu_config(), command)
    assert result.returncode == 0, result.stdout + result.stderr
    data = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    if command == "--recover-only":
        assert (data["status"], data["task_status"], data["failure"]) == ("PROCESSING", "RUNNING", None)
        with env.connection.cursor() as cursor:
            cursor.execute("SELECT execution_stage FROM inference_jobs WHERE result_id=%s", (result_id,))
            assert cursor.fetchone() == ("RECOVERING",)
    else:
        assert (data["status"], data["task_status"]) == ("FAILED", "FAILED")
        assert data["failure"]["code"] in ("IMAGE_MISSING", "WORKER_ERROR")


@pytest.fixture
def production_env(inference_env):
    # A supported geographic grid also verifies preserved, nonempty areas.
    with rasterio.open(inference_env.source, "r+") as image:
        image.crs = "EPSG:4326"
        image.transform = from_origin(110, 30, .01, .01)
    return inference_env


def test_repeat_submission_reuses_result_without_loading_web_router(production_env):
    env = production_env
    model = register(env)
    result_id = submit(env, model)
    assert asyncio.run(worker(env, Containers()).run_once())
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]

    code = '''import asyncio
import os
import sys

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.support.postgres import require_isolated_postgres

target = require_isolated_postgres(os.environ)
from services.inference.queue import get_inference_runtime


async def repeat_submission():
    schema, image_id, model_id, user_id, result_id = sys.argv[1:]
    engine = create_async_engine(
        target,
        connect_args={"server_settings": {"search_path": schema + ",public"}},
    )
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            row, job = await get_inference_runtime().submit(db, int(image_id), int(model_id), int(user_id))
            assert (row.id, row.status, job.status) == (result_id, "SUCCEEDED", "SUCCEEDED")
    finally:
        await engine.dispose()


asyncio.run(repeat_submission())
assert not any(name.startswith("router.") for name in sys.modules), "repeat submission loaded a Web router"
'''
    result = subprocess.run(
        [sys.executable, "-c", code, schema, str(env.image_id), str(model["model_id"]), str(env.user.id), result_id],
        cwd=Path(__file__).resolve().parents[2],
        env=dict(os.environ, PYTHONUTF8="1"),
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_admin_switches_production_and_offlines_without_changing_history(production_env):
    env = production_env
    first = register(env)
    old_result = submit(env, first)
    consumer = worker(env, Containers())
    assert asyncio.run(consumer.run_once())
    before = env.client.get(f"/api/identification-results/history/{old_result}").json()["data"]
    assert before["area_status"] == "SUCCEEDED"
    second = env.client.post("/api/models/upload", data={"model_id": first["model_id"]},
                             files={"file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip")}).json()["data"]
    base = f'/api/models/{first["model_id"]}/versions'
    production = f'{base}/{second["version_id"]}/production'
    offline = f'{base}/{first["version_id"]}/offline'
    env.user.is_admin = False
    assert env.client.post(production).status_code == 403
    assert env.client.post(offline).status_code == 403
    env.user.is_admin = True
    assert env.client.post(production).status_code == 409
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (GPU_IMAGE, second["version_id"]))
    response = env.client.post(production)
    assert response.status_code == 200, response.text
    versions = env.client.get(base).json()["data"]
    assert versions["production_version_id"] == second["version_id"]
    assert env.client.post(offline).status_code == 200
    assert {item["id"]: item["status"] for item in env.client.get(base).json()["data"]["items"]}[first["version_id"]] == "OFFLINE"
    assert env.client.post(f'{base}/{first["version_id"]}/production').status_code == 409
    next_result = submit(env, first)
    assert next_result != old_result
    assert asyncio.run(consumer.run_once())
    assert env.client.get(f"/api/identification-results/{next_result}").json()["data"]["source"]["model"]["version_id"] == second["version_id"]
    after = env.client.get(f"/api/identification-results/history/{old_result}").json()["data"]
    for key in ("source", "class_area_m2", "completed_at", "grid"):
        assert after[key] == before[key]
    assert after["model_available"] is False
    listing = env.client.get("/api/identification-results/history").json()["data"]["items"]
    assert {
        item["result_id"]: (item["source"]["model"]["version_id"], item["model_available"])
        for item in listing
    } == {next_result: (second["version_id"], True), old_result: (first["version_id"], False)}
    model_path = f'/api/models/{first["model_id"]}'
    blocked = env.client.delete(model_path)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["versions"] == [
        {
            "version_id": version["version_id"], "version": number,
            "accounts": [{"scope": "self", "records": [{"record_type": "identification_history", "count": 1}]}],
            "system_records": [],
        }
        for version, number in ((first, "1.0.0"), (second, "2.0.0"))
    ]
    assert len(list(env.store.root.iterdir())) == 2
    assert env.client.post(f'{base}/{second["version_id"]}/offline').status_code == 200
    assert env.client.get(base).json()["data"]["production_version_id"] is None
    assert env.client.get("/api/models/list", params={"business": "land-cover"}).json()["data"]["items"] == []
    rejected = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": first["model_id"]})
    assert rejected.status_code == 409
    assert rejected.json()["data"]["error_code"] == "MODEL_NO_CURRENT_VERSION"
    assert not asyncio.run(consumer.run_once())
    history = "/api/identification-results/history"
    preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [old_result, next_result]})
    assert preview.status_code == 200, preview.text
    confirmation = env.client.post(f"{history}/delete-confirm", json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert confirmation.status_code == 200, confirmation.text
    assert confirmation.json()["data"] == {"deleted_ids": [old_result, next_result], "skipped": []}
    deleted = env.client.delete(model_path)
    assert deleted.status_code == 200, deleted.text
    assert env.client.get(base).status_code == 404
    assert env.source.is_file()


@pytest.mark.parametrize("asset,damage", [
    ("classes.tif", "missing"), ("valid_mask.tif", "missing"),
    ("classes.tif", "invalid_pixels"), ("valid_mask.tif", "invalid_pixels"),
    ("classes.tif", "unreadable"),
    ("classes.tif", "uncompressed"), ("valid_mask.tif", "uncompressed"),
])
def test_repeat_submission_reuses_only_complete_valid_outputs(production_env, asset, damage):
    env = production_env
    model = register(env)
    result_id = submit(env, model)
    consumer = worker(env, Containers())
    assert asyncio.run(consumer.run_once())
    before = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    hit = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": model["model_id"]})
    assert hit.status_code == 200, hit.text
    assert hit.json()["data"]["result_id"] == result_id
    assert not asyncio.run(consumer.run_once())
    assert env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]["completed_at"] == before["completed_at"]
    path = env.root / "results" / result_id / asset
    if damage == "missing":
        path.unlink()
    elif damage == "unreadable":
        path.write_bytes(b"invalid geotiff")
    elif damage == "uncompressed":
        with rasterio.open(path) as ds:
            values, profile = ds.read(), ds.profile.copy()
        profile.pop("compress")
        with rasterio.open(path, "w", **profile) as ds:
            ds.write(values)
    else:
        with rasterio.open(path, "r+") as ds:
            values = ds.read(1)
            values[0, 0] = 99
            ds.write(values, 1)
        # Viewing checks file metadata and leaves the pixel scan to repeat submission.
        detail = env.client.get(f"/api/identification-results/{result_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["status"] == "SUCCEEDED"
    with TestClient(env.client.app, raise_server_exceptions=False) as client:
        retry = client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": model["model_id"]})
    assert retry.status_code == 202, retry.text
    repair_id = retry.json()["data"]["result_id"]
    assert repair_id != result_id
    assert asyncio.run(consumer.run_once())
    repaired = env.client.get(f"/api/identification-results/{repair_id}").json()["data"]
    assert repaired["status"] == "SUCCEEDED"
    assert repaired["artifact_check"]["status"] == "AVAILABLE"
    original = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert original["artifact_check"]["status"] == "AVAILABLE"
    assert original["completed_at"] == before["completed_at"]


@pytest.mark.parametrize("change", ["input_contract", "spatial_parameters", "image_content", "image_grid"])
def test_reuse_miss_on_changed_input_contract_spatial_parameters_or_image(production_env, change):
    from io import BytesIO
    from zipfile import ZipFile
    import yaml
    from tests.support.worker_fixtures import zipped

    env = production_env
    first = register(env)
    old_result = submit(env, first)
    consumer = worker(env, Containers())
    assert asyncio.run(consumer.run_once())
    before = env.client.get(f"/api/identification-results/history/{old_result}").json()["data"]
    if change in ("input_contract", "spatial_parameters"):
        with ZipFile(BytesIO(gpu_package())) as archive:
            manifest = yaml.safe_load(archive.read("manifest.yml"))
            files = {name: archive.read(name) for name in archive.namelist() if name not in ("manifest.yml", "environment.yml")}
        manifest["version"] = "2.0.0"
        if change == "input_contract":
            manifest["normalization"] = {"scale": 0.5, "offset": 1.0}
        else:
            manifest["tile_size"] = 64
            manifest["overlap"] = 16
        new = env.client.post("/api/models/upload", data={"model_id": first["model_id"]},
                              files={"file": ("v2.zip", zipped(manifest, files), "application/zip")}).json()["data"]
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (GPU_IMAGE, new["version_id"]))
        assert env.client.post(f'/api/models/{first["model_id"]}/versions/{new["version_id"]}/production').status_code == 200
    else:
        with rasterio.open(env.source, "r+") as image:
            if change == "image_content":
                pixels = image.read()
                pixels[:, 0, 0] = 8
                image.write(pixels)
            else:
                image.transform = from_origin(110.1, 30, .01, .01)
    new_result = submit(env, first)
    assert new_result != old_result
    assert asyncio.run(consumer.run_once())
    after = env.client.get(f"/api/identification-results/history/{old_result}").json()["data"]
    for key in ("source", "class_area_m2", "completed_at", "grid"):
        assert after[key] == before[key]
    hit = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": first["model_id"]})
    assert hit.status_code == 200
    assert hit.json()["data"]["result_id"] == new_result
    assert not asyncio.run(consumer.run_once())


def test_switch_back_reuses_original_identity_and_metadata_edits_keep_cache(production_env):
    env = production_env
    first = register(env)
    result_id = submit(env, first)
    consumer = worker(env, Containers())
    assert asyncio.run(consumer.run_once())
    assert env.client.put(f'/api/models/{first["model_id"]}', json={"model_name": "更改目录名称", "description": "只改目录", "tags": ["生产"]}).status_code == 200
    second = env.client.post("/api/models/upload", data={"model_id": first["model_id"]},
                             files={"file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip")}).json()["data"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (GPU_IMAGE, second["version_id"]))
    base = f'/api/models/{first["model_id"]}/versions'
    assert env.client.post(f'{base}/{second["version_id"]}/production').status_code == 200
    assert env.client.post(f'{base}/{first["version_id"]}/production').status_code == 200
    hit = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": first["model_id"]})
    assert hit.status_code == 200
    assert hit.json()["data"]["result_id"] == result_id
    assert not asyncio.run(consumer.run_once())


def test_offline_preserves_already_queued_job_and_rejects_other_models_version(production_env):
    env = production_env
    first = register(env)
    other = register(env)
    result_id = submit(env, first)
    base = f'/api/models/{first["model_id"]}/versions'
    for action in ("production", "offline", "restore"):
        assert env.client.post(f'{base}/{other["version_id"]}/{action}').status_code == 404
    assert env.client.post(f'{base}/{first["version_id"]}/offline').status_code == 200
    assert env.client.post(f'{base}/{first["version_id"]}/offline').status_code == 200
    rejected = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": first["model_id"]})
    assert rejected.status_code == 409
    assert rejected.json()["data"]["error_code"] == "MODEL_NO_CURRENT_VERSION"
    assert asyncio.run(worker(env, Containers()).run_once())
    detail = env.client.get(f"/api/identification-results/history/{result_id}").json()["data"]
    assert detail["status"] == "SUCCEEDED"
    assert detail["source"]["model"]["version_id"] == first["version_id"]
    assert env.client.delete(f'/api/models/{first["model_id"]}').status_code == 409


def test_concurrent_production_switches_leave_exactly_one_callable_version(production_env):
    env = production_env
    first = register(env)
    second = env.client.post("/api/models/upload", data={"model_id": first["model_id"]},
                             files={"file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip")}).json()["data"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (GPU_IMAGE, second["version_id"]))
    base = f'/api/models/{first["model_id"]}/versions'
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda version: env.client.post(f'{base}/{version}/production'), [first["version_id"], second["version_id"]]))
    assert [response.status_code for response in responses] == [200, 200]
    versions = env.client.get(base).json()["data"]
    assert versions["production_version_id"] in (first["version_id"], second["version_id"])
    catalog = env.client.get("/api/models/list", params={"business": "land-cover"}).json()["data"]
    assert len(catalog["items"]) == 1
    assert catalog["items"][0]["version"]["id"] == versions["production_version_id"]
    result_id = submit(env, first)
    assert env.client.get(f"/api/identification-results/{result_id}").json()["data"]["source"]["model"]["version_id"] == versions["production_version_id"]


def test_catalog_and_identification_reject_same_size_changes_to_current_weights(production_env):
    env = production_env
    model = register(env)
    catalog_url = "/api/models/list"
    env.user.is_admin = False
    intact = env.client.get(catalog_url).json()["data"]["items"][0]
    assert intact["availability"] == "AVAILABLE"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT storage_key, asset_index FROM system_model_versions WHERE id=%s", (model["version_id"],))
        key, assets = cursor.fetchone()
    weight = env.store.asset_path(key, next(asset["sha256"] for asset in assets if asset["kind"] == "weight"))
    original = weight.read_bytes()
    weight.write_bytes(bytes([original[0] ^ 1]) + original[1:])

    damaged = env.client.get(catalog_url).json()["data"]["items"][0]
    assert damaged["availability"] == "UNAVAILABLE"
    response = env.client.post("/api/identification-results", json={"model_id": model["model_id"], "image_id": env.image_id})
    assert response.status_code == 409, response.text
    assert response.json()["data"]["error_code"] == "MODEL_VERSION_UNAVAILABLE"
    assert not asyncio.run(worker(env, Containers()).run_once())
