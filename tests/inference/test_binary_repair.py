"""Verify binary repair through its file publication and inference entry points."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from model_worker import runtime as docker_runtime
from model_worker.config import WorkerConfig
from model_worker.runtime import DockerRuntime
from models.inference_jobs import InferenceJob
from services.binary_change.artifacts import binary_artifact_path, persist_binary_artifact
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import register, worker
from tests.support.worker_cli import ControlledDocker
from tests.support.worker_fixtures import gpu_config


@pytest.fixture
def damaged_binary_raster(tmp_path):
    source = tmp_path / "mask.tif"
    transform = from_origin(120, 32, 0.01, 0.01)
    with rasterio.open(source, "w", driver="GTiff", width=2, height=2, count=1, dtype="uint8",
                       crs="EPSG:4326", transform=transform, nodata=255) as raster:
        raster.write(np.array([[0, 0], [0, 255]], dtype=np.uint8), 1)
    report = {"shape": [2, 2], "crs": "EPSG:4326", "transform": list(tuple(transform)[:6]), "valid_pixels": 3}
    root, result_id = tmp_path / "results", uuid4().hex
    metadata = persist_binary_artifact(source, root, result_id, report=report)
    target = binary_artifact_path(root, result_id)
    other_file = target.parent / "existing-report.pdf"
    other_file.write_bytes(b"existing PDF")
    target.write_bytes(b"damaged raster")
    return source, target, metadata, report, other_file


def test_binary_repair_stages_a_verified_zero_change_raster_before_replacing_only_the_damage(damaged_binary_raster):
    from services.binary_change.repair_artifacts import prepare_binary_repair

    source, target, metadata, report, other_file = damaged_binary_raster
    prepared = prepare_binary_repair(source, target, attempt_name="rs-infer-" + uuid4().hex,
                                     expected=metadata, report=report)
    try:
        assert target.read_bytes() == b"damaged raster"
        assert prepared.comparison["bytes_match"] is True
        assert prepared.comparison["spatial_match"] is True
        assert prepared.comparison["statistics_match"] is True
        assert metadata["areas"]["changed_pixels"] == 0
        assert prepared.publish()
        assert target.read_bytes() == source.read_bytes()
        assert other_file.read_bytes() == b"existing PDF"
    finally:
        prepared.cleanup()
    assert list(target.parent.parent.iterdir()) == [target.parent]


def test_binary_repair_rejects_equal_area_with_a_different_validity_footprint(damaged_binary_raster):
    from services.binary_change.repair_artifacts import BinaryRepairArtifactError, prepare_binary_repair

    source, target, metadata, report, other_file = damaged_binary_raster
    with rasterio.open(source, "r+") as raster:
        raster.write(np.array([[0, 0], [255, 0]], dtype=np.uint8), 1)

    with pytest.raises(BinaryRepairArtifactError) as failure:
        prepare_binary_repair(source, target, attempt_name="rs-infer-" + uuid4().hex,
                              expected=metadata, report=report)
    comparison = failure.value.comparison
    assert failure.value.code == "BINARY_REPAIR_MISMATCH"
    assert comparison["bytes_match"] is False
    assert comparison["spatial_match"] is True
    assert comparison["statistics_match"] is True
    assert target.read_bytes() == b"damaged raster"
    assert other_file.read_bytes() == b"existing PDF"
    assert list(target.parent.parent.iterdir()) == [target.parent]


def test_binary_repair_preserves_a_valid_raster_restored_during_staging(damaged_binary_raster):
    from services.binary_change.repair_artifacts import BinaryRepairArtifactError, prepare_binary_repair

    source, target, metadata, _, _ = damaged_binary_raster
    prepared = prepare_binary_repair(source, target, attempt_name="copy-" + uuid4().hex, expected=metadata)
    try:
        replacement = target.with_suffix(".recovered")
        replacement.write_bytes(source.read_bytes())
        replacement.replace(target)
        with pytest.raises(BinaryRepairArtifactError) as failure:
            prepared.publish()
        assert failure.value.code == "BINARY_REPAIR_RECHECK"
        assert target.read_bytes() == source.read_bytes()
    finally:
        prepared.cleanup()


def test_same_source_copy_reports_unsaved_statistics_as_unavailable(damaged_binary_raster):
    from services.binary_change.repair_artifacts import prepare_binary_repair

    source, target, metadata, _, _ = damaged_binary_raster
    del metadata["areas"]
    prepared = prepare_binary_repair(source, target, attempt_name="copy-" + uuid4().hex, expected=metadata)
    try:
        assert prepared.comparison["statistics_match"] is None
        assert prepared.comparison["bytes_match"] is True
        assert prepared.publish()
        assert target.read_bytes() == source.read_bytes()
    finally:
        prepared.cleanup()


@pytest.fixture
def admitted_binary_repair(inference_env):
    env = inference_env
    first = register_binary(env, threshold=0.9)
    task = submit(env, {**pair(env), "model_id": first["model_id"]})
    runtime = BinaryContainers()
    assert asyncio.run(consumer(env, runtime).run_once())
    task_id = task["task_id"]
    url = f"{TASKS}/{task_id}/result"
    original = env.client.get(url).json()["data"]
    assert original["changed_pixels"] == 0
    target = binary_artifact_path(env.binary_root, task_id)
    original_bytes = target.read_bytes()
    target.unlink()
    replacement = register_binary(env, version="1.0.1", threshold=0.25, weight=b"second", model_id=first["model_id"])
    switched = env.client.post(f'/api/models/{first["model_id"]}/versions/{replacement["version_id"]}/production')
    assert switched.is_success, switched.text
    sequence = str(uuid4())
    accepted = env.client.post(f"{url}/repairs", json={"request_id": sequence})
    assert accepted.status_code == 202, accepted.text
    repair_id = accepted.json()["data"]["id"]
    return env, url, f"{url}/repairs/requests/{sequence}", repair_id, target, original, original_bytes, runtime.observed[0]


@pytest.mark.parametrize("mismatch", [False, True], ids=["same", "mismatch"])
@pytest.mark.usefixtures("isolated_postgres")
@pytest.mark.postgres
def test_worker_restores_only_a_binary_raster_matching_its_original_bytes(admitted_binary_repair, mismatch):
    env, url, receipt_url, repair_id, target, original, original_bytes, observed = admitted_binary_repair

    class RepairRuntime(BinaryContainers):
        def validate(self, manifest, image_digest, workspace, name, **kwargs):
            report, output = super().validate(manifest, image_digest, workspace, name, **kwargs)
            if mismatch:
                with rasterio.open(workspace / "output" / "mask.tif", "r+") as raster:
                    # This changes bytes while preserving every pixel, grid and statistic.
                    raster.update_tags(repair_fixture="different")
            return report, output

    runtime = RepairRuntime()
    assert asyncio.run(consumer(env, runtime).run_once())
    assert runtime.observed == [observed]
    receipt = env.client.get(receipt_url)
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["data"]["status"] == ("FAILED" if mismatch else "SUCCEEDED")
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT comparison FROM binary_change_repairs WHERE id=%s", (repair_id,))
        (comparison,) = cursor.fetchone()
    assert comparison["bytes_match"] is not mismatch
    assert comparison["spatial_match"] is True
    assert comparison["statistics_match"] is True
    if mismatch:
        assert not target.exists()
    else:
        assert target.read_bytes() == original_bytes
    saved = env.client.get(url).json()["data"]
    for key in ("changed_pixels", "changed_area_m2", "valid_area_m2", "change_ratio", "status"):
        assert saved[key] == original[key]
    assert env.client.get(f"{TASKS}/history").json()["data"]["total"] == 1
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    repair_messages = [message for message in messages if message["operation_type"] == "binary_repair"]
    assert [message["outcome"] for message in repair_messages] == ["failed" if mismatch else "success"]
    assert list((env.root / "jobs").iterdir()) == []
    assert list(env.binary_root.glob(".*.binary-repair")) == []


@pytest.mark.postgres
def test_repair_restart_confirms_the_already_published_identical_raster_without_replacing_it(inference_env, monkeypatch):
    from inference_worker.worker import InferenceWorker

    class WorkerInterrupted(BaseException):
        pass

    class Docker(ControlledDocker):
        starts = 0

        def __call__(self, arguments, **kwargs):
            if arguments[1] == "start":
                self.starts += 1
            return super().__call__(arguments, **kwargs)

    env = inference_env
    docker = Docker("success")
    monkeypatch.setattr(docker_runtime, "_command", docker)
    config = WorkerConfig.model_validate(gpu_config())
    model = register(env, paired=True)
    result_id = submit(env, {**pair(env), "model_id": model["model_id"]})["task_id"]
    assert asyncio.run(worker(env, DockerRuntime(config)).run_once())
    target = binary_artifact_path(env.binary_root, result_id)
    original = target.read_bytes()
    target.unlink()
    url, request_id = f"{TASKS}/{result_id}/result/repairs", str(uuid4())
    accepted = env.client.post(url, json={"request_id": request_id})
    assert accepted.status_code == 202, accepted.text
    repair_id = accepted.json()["data"]["id"]

    class BeforeCommit(AsyncSession):
        async def commit(self):
            if any(isinstance(row, InferenceJob) and row.binary_repair_id == repair_id and row.status == "SUCCEEDED"
                   for row in self.identity_map.values()):
                assert target.read_bytes() == original
                raise WorkerInterrupted
            await super().commit()

    sessions = async_sessionmaker(env.sessions.kw["bind"], class_=BeforeCommit, expire_on_commit=False)
    interrupted = InferenceWorker(sessions, env.store, DockerRuntime(config), env.root / "jobs", env.root / "results")
    with pytest.raises(WorkerInterrupted):
        asyncio.run(interrupted.run_once())
    restored_mtime = target.stat().st_mtime_ns
    assert target.read_bytes() == original
    assert env.client.get(f"{url}/requests/{request_id}").json()["data"]["status"] == "RUNNING"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT outcome FROM operation_notifications WHERE operation_type='binary_repair'")
        assert cursor.fetchall() == []

    restarted = worker(env, DockerRuntime(config))
    asyncio.run(restarted.recover())
    assert target.read_bytes() == original
    assert target.stat().st_mtime_ns == restored_mtime
    assert docker.starts == 2
    assert not docker.containers
    assert env.client.get(f"{url}/requests/{request_id}").json()["data"]["status"] == "SUCCEEDED"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT comparison FROM binary_change_repairs WHERE id=%s", (repair_id,))
        (comparison,) = cursor.fetchone()
        cursor.execute("SELECT outcome FROM operation_notifications WHERE operation_type='binary_repair'")
        assert cursor.fetchall() == [("success",)]
    assert comparison["expected_sha256"] == comparison["actual_sha256"]
    assert comparison["published"] is False
    assert not list((env.root / "jobs").iterdir())
    assert not list(env.binary_root.glob(".*.binary-repair"))


@pytest.mark.postgres
def test_deleting_the_history_while_a_verified_repair_is_staged_prevents_late_publication(admitted_binary_repair,
                                                                                          monkeypatch):
    env, url, receipt_url, repair_id, target, _, _, _ = admitted_binary_repair
    worker = consumer(env, BinaryContainers())
    staged, release = Event(), Event()
    prepare = worker.prepare_binary_repair

    async def prepare_before_deletion(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        staged.set()
        assert await asyncio.to_thread(release.wait, 10), "测试未释放暂存修复"
        return result

    monkeypatch.setattr(worker, "prepare_binary_repair", prepare_before_deletion)
    history = "/api/change-results/history"
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(asyncio.run, worker.run_once())
        try:
            assert staged.wait(10), "Worker 未暂存已核实的修复栅格"
            preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [f"binary:{target.parent.name}"]})
            assert preview.is_success, preview.text
            token = preview.json()["data"]["confirmation_token"]
            deleted = env.client.post(f"{history}/delete-confirm", json={"confirmation_token": token})
            assert deleted.is_success, deleted.text
            assert env.client.get(url).status_code == 404
            with env.connection.cursor() as cursor:
                cursor.execute("SELECT status FROM inference_jobs WHERE binary_repair_id=%s", (repair_id,))
                assert cursor.fetchone() == ("STOPPING",)
        finally:
            release.set()
        assert running.result(timeout=10)
    assert not target.exists()
    assert env.client.get(receipt_url).status_code == 410
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT status FROM inference_jobs WHERE binary_repair_id=%s", (repair_id,))
        assert cursor.fetchone() == ("STOPPED",)
        cursor.execute("SELECT outcome FROM operation_notifications WHERE operation_type='binary_repair'")
        assert cursor.fetchall() == [("stopped",)]
    assert not list((env.root / "jobs").iterdir())
    assert not list(env.binary_root.glob(".*.binary-repair"))
