"""Binary business inference through the runtime and durable Worker entrypoints."""
import asyncio
from io import BytesIO
import json
import os
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
from psycopg2.extras import Json
import pytest
import rasterio
from rasterio.transform import from_origin

from model_worker import runtime as docker_runtime
from model_worker.config import WorkerConfig
from model_worker.runtime import DockerRuntime, RuntimeFailure
from rs_runner import run
from rs_runner.alignment import NoCommonValidPixelsError
from services.model_packages import parse_model_package
from tests.test_inference_worker import inference_env, register, run_standalone_cli
from tests.worker_fixtures import DEPENDENCY_HASH, GPU_IMAGE, gpu_config, gpu_package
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
        with pytest.raises(NoCommonValidPixelsError, match="请重新选择影像"):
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


requires_postgres = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL")


@requires_postgres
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


@requires_postgres
def test_standalone_binary_worker_recovers_interrupted_task_without_web_import(queued_binary):
    env, job_id, _ = queued_binary
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE inference_jobs SET status='RUNNING' WHERE id=%s", (job_id,))
    result = run_standalone_cli(env, gpu_config(), "--recover-only")
    assert result.returncode == 0, result.stdout + result.stderr
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT status, failure->>'code', version_id, finished_at IS NOT NULL FROM inference_jobs WHERE id=%s", (job_id,))
        assert cursor.fetchone() == ("FAILED", "WORKER_INTERRUPTED", None, True)
