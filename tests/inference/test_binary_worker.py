"""Binary business inference through the runtime and durable Worker entrypoints."""
import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
from io import BytesIO
import json
import subprocess
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
from psycopg2.extras import Json
import pytest
import rasterio
from rasterio.transform import from_origin
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from model_worker import runtime as docker_runtime
from model_worker.config import WorkerConfig
from model_worker.runtime import DockerRuntime, RuntimeFailure
from models.inference_jobs import InferenceJob
from rs_runner import run
from rs_runner.alignment import NoCommonValidPixelsError
from services.model.packages import parse_model_package
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import register, run_standalone_cli
from tests.support.worker_fixtures import DEPENDENCY_HASH, GPU_IMAGE, gpu_config, gpu_package
from utils.content_hash import resolve_content_sha256


def write_source(path, *, west=0):
    with rasterio.open(path, "w", driver="GTiff", width=4, height=3, count=3,
                       dtype="uint8", crs="EPSG:3857", transform=from_origin(west, 10, 1, 1)) as image:
        image.write(np.ones((3, 3, 4), dtype=np.uint8))


def test_binary_runtime_reports_timeout_even_while_docker_logs_are_unavailable(tmp_path, monkeypatch):
    before, after = tmp_path / "before.tif", tmp_path / "after.tif"
    write_source(before)
    write_source(after)
    commands = []

    def docker(arguments, **kwargs):
        commands.append(arguments[1:3])
        if arguments[1:3] == ["image", "inspect"]:
            stdout = json.dumps([{"Id": GPU_IMAGE}])
        elif arguments[1] == "inspect":
            stdout = '[{"State":{"Running":true}}]'
        elif arguments[1] == "logs":
            raise subprocess.TimeoutExpired(arguments, kwargs["timeout"])
        else:
            assert arguments[1] in {"create", "start"}, arguments
            stdout = ""
        return subprocess.CompletedProcess(arguments, 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", docker)
    monkeypatch.setattr(docker_runtime, "time", SimpleNamespace(monotonic=iter((0, 1000)).__next__))
    runtime = DockerRuntime(WorkerConfig.model_validate(gpu_config()))
    runtime.assigned_devices = ["GPU-fixture"]
    with parse_model_package(BytesIO(gpu_package(paired=True))) as package:
        manifest = package.manifest
        digest, _ = runtime.prepare_inference(manifest, DEPENDENCY_HASH, GPU_IMAGE)
        with pytest.raises(RuntimeFailure) as failure:
            runtime.validate(manifest, digest, tmp_path, "rs-test-binary", source_paths=(before, after),
                             cleanup_on_exit=False)
    assert failure.value.code == "TIMEOUT"
    assert not any(command[0] in {"rm", "container"} for command in commands)


def test_same_grid_binary_runner_rejects_disjoint_validity_before_loading_model(tmp_path):
    before, after = tmp_path / "before.tif", tmp_path / "after.tif"
    for source, left_is_valid in [(before, True), (after, False)]:
        write_source(source)
        with rasterio.open(source, "r+") as image:
            mask = np.broadcast_to([left_is_valid, left_is_valid, not left_is_valid, not left_is_valid], (3, 4))
            image.write_mask(mask)
    output = tmp_path / "mask.tif"

    class UnneededWeights:
        def load(self):
            pytest.fail("共同有效区域为空时不应加载模型")

    with parse_model_package(BytesIO(gpu_package(paired=True))) as package:
        with pytest.raises(NoCommonValidPixelsError, match="请选择重叠处都有有效数据的影像"):
            run(package.manifest, [before, after], output, UnneededWeights())
    assert not output.exists()


@pytest.fixture
def queued_binary(inference_env):
    env = inference_env
    version = register(env, paired=True)
    after = env.root / "after.tif"
    write_source(after, west=10)
    inputs = [
        {"id": index, "path": str(path), "sha256": resolve_content_sha256(path).sha256, "mask_sha256": None}
        for index, path in enumerate((env.source, after), start=1)
    ]
    result_id, job_id = uuid4().hex, uuid4().hex
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO binary_change_results (id,user_id,identity_sha256,inputs,model) VALUES (%s,%s,%s,%s,%s)",
            (result_id, env.user.id, "0" * 64, Json(inputs),
             Json({"version": "1.0.0", "version_id": version["version_id"], "threshold": 0.5})),
        )
        cursor.execute(
            "INSERT INTO inference_jobs (id,binary_result_id,version_id,image_path,status) VALUES (%s,%s,%s,%s,'QUEUED')",
            (job_id, result_id, version["version_id"], str(env.source)),
        )
    return env, job_id, version["version_id"]


@pytest.mark.postgres
@pytest.mark.usefixtures("isolated_postgres")
def test_binary_worker_retains_timeout_and_version_until_cleanup_succeeds(queued_binary):
    from inference_worker.worker import InferenceWorker

    env, job_id, version_id = queued_binary

    class InterruptedDocker:
        cleanup_available = False

        def prepare_inference(self, manifest, dependency_sha256, image_digest):
            return image_digest, "approved"

        def gpu_candidates(self, manifest, digest):
            return ["GPU-fixture"]

        def validate(self, manifest, digest, workspace, name, *, source_paths, cleanup_on_exit):
            assert not cleanup_on_exit
            assert [source.read_bytes() for source in source_paths] == [env.source.read_bytes(), (env.root / "after.tif").read_bytes()]
            raise RuntimeFailure("TIMEOUT", "docker exceeded deadline")

        def cleanup(self, name):
            if not self.cleanup_available:
                raise RuntimeFailure("CLEANUP_FAILED", "docker unavailable")

    runtime = InterruptedDocker()
    work_root = env.root / "jobs"
    worker = InferenceWorker(env.sessions, env.store, runtime, work_root, env.root / "results",
                             binary_storage_root=env.root / "binary-results")
    with pytest.raises(RuntimeFailure, match="停止消费") as cleanup:
        asyncio.run(worker.run_once())
    assert cleanup.value.code == "CLEANUP_FAILED"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT status, failure->>'code', version_id, finished_at FROM inference_jobs WHERE id=%s", (job_id,))
        assert cursor.fetchone() == ("TIMEOUT", "TIMEOUT", version_id, None)
    assert list(work_root.iterdir())

    runtime.cleanup_available = True
    asyncio.run(worker.recover())
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT status, failure->>'code', version_id, finished_at IS NOT NULL FROM inference_jobs WHERE id=%s", (job_id,))
        assert cursor.fetchone() == ("TIMEOUT", "TIMEOUT", None, True)
    assert not list(work_root.iterdir())


@pytest.mark.postgres
@pytest.mark.usefixtures("isolated_postgres")
def test_worker_orders_legacy_binary_publication_with_a_concurrent_shared_retry(inference_env):
    from inference_worker.worker import InferenceWorker

    env = inference_env
    model = register_binary(env)
    failed = submit(env, {**pair(env), "model_id": model["model_id"], "request_id": str(uuid4())})
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    assert asyncio.run(consumer(env, runtime).run_once())

    legacy_result, legacy_job = uuid4().hex, uuid4().hex
    with env.connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO binary_change_results (id,user_id,identity_sha256,inputs,model)
            SELECT %s,user_id,identity_sha256,inputs,model FROM binary_change_results WHERE id=%s
        """, (legacy_result, failed["task_id"]))
        cursor.execute("""
            INSERT INTO inference_jobs (id,binary_result_id,version_id,image_path,status)
            SELECT %s,%s,%s,image_path,'QUEUED' FROM inference_jobs WHERE binary_result_id=%s
        """, (legacy_job, legacy_result, model["version_id"], failed["task_id"]))

    publishing, resume = Event(), Event()

    class Database(AsyncSession):
        async def commit(self):
            if any(isinstance(job, InferenceJob) and job.id == legacy_job and job.status == "SUCCEEDED"
                   and job.finished_at is None for job in self.identity_map.values()):
                publishing.set()
                assert await asyncio.to_thread(resume.wait, 10), "测试未释放成果提交"
            await super().commit()

    sessions = async_sessionmaker(env.sessions.kw["bind"], class_=Database, expire_on_commit=False)
    worker = InferenceWorker(sessions, env.store, BinaryContainers(), env.root / "jobs", env.root / "results",
                             binary_storage_root=env.binary_root)
    request = {"request_id": str(uuid4()), "personal_task_id": failed["personal_task_id"], "expected_attempt_no": 1}
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(asyncio.run, worker.run_once())
        try:
            assert publishing.wait(10), "旧作业未开始保存成果"
            retry = pool.submit(env.client.post, f"{TASKS}/{failed['task_id']}/retry", json=request)
            wait((retry,), timeout=2)
        finally:
            resume.set()
        assert running.result(timeout=10)
        response = retry.result(timeout=10)
    assert response.is_success, response.text
    latest = env.client.get(f"{TASKS}/requests/{request['request_id']}")
    assert latest.status_code == 200, latest.text
    assert latest.json()["data"]["task_id"] == legacy_result
    assert [attempt["status"] for attempt in latest.json()["data"]["attempts"]] == ["TIMEOUT", "SUCCEEDED"]
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert [message["outcome"] for message in messages] == ["failed"]


@pytest.mark.postgres
@pytest.mark.usefixtures("isolated_postgres")
def test_standalone_binary_worker_keeps_unverifiable_legacy_task_without_web_import(queued_binary):
    env, job_id, version_id = queued_binary
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE inference_jobs SET status='RUNNING' WHERE id=%s", (job_id,))
    result = run_standalone_cli(env, gpu_config(), "--recover-only")
    assert result.returncode == 0, result.stdout + result.stderr
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT status, execution_stage, version_id, finished_at FROM inference_jobs WHERE id=%s", (job_id,))
        assert cursor.fetchone() == ("RUNNING", "RECOVERING", version_id, None)
