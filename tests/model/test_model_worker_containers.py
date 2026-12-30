"""Opt-in real GPU Worker acceptance, using the same public API as the UI."""
import asyncio
import json
import os

import pytest

from tests.support.worker_fixtures import gpu_config, gpu_package
from tests.support.postgres import CONTAINER_MARKS, schema_sessions

pytestmark = CONTAINER_MARKS


@pytest.mark.parametrize("case,paired,expected", [
    ("success", False, None), ("success", True, None),
    ("oom", False, "OOM"), ("timeout", False, "TIMEOUT"),
    ("nonzero", False, "NONZERO_EXIT"), ("missing", False, "OUTPUT_MISSING"),
    ("load-failure", False, "NONZERO_EXIT"), ("bad-probabilities", False, "NONZERO_EXIT"),
])
def test_real_gpu_worker_contract_and_cleanup(uploads, case, paired, expected):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, _command
    from model_worker.worker import BuildWorker

    connection, client, _, store = uploads
    response = client.post("/api/models/upload", data={"model_name": f"GPU {case}"}, files={
        "file": ("model.zip", gpu_package(case, paired=paired, memory_mb=256 if case == "oom" else 2048), "application/zip"),
    })
    assert response.status_code == 200, response.text
    first = response.json()["data"]
    path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'
    options = gpu_config()
    options["timeout_seconds"] = 1 if case == "timeout" else 90
    runtime = DockerRuntime(WorkerConfig.model_validate(options))
    engine, sessions = schema_sessions(connection)
    jobs = store.root.parent / "jobs"

    async def process():
        try:
            assert await BuildWorker(sessions, store, runtime, jobs).run_once()
        finally:
            await engine.dispose()

    asyncio.run(process())
    diagnostic = client.get(path + "/diagnostics").json()["data"]
    attempt = diagnostic["attempts"][0]
    progress = client.get(path).json()["data"]["validation_progress"]
    if expected is None:
        assert diagnostic["status"] == "AVAILABLE", json.dumps(diagnostic, ensure_ascii=False)
        assert attempt["result"]["valid_pixels"] == (61 if paired else 62)
        assert attempt["result"]["gpu_count"] == 1
        assert '"cuda_matrix": "exact-match"' in attempt["logs"]
        assert attempt["result"]["histogram"] == ({"1": 61, "255": 2} if paired else {"1": 62, "255": 1})
        assert progress["state"] == "COMPLETED"
        assert [step["phase"] for step in progress["steps"]] == ["PREPARING", "TEST_RUNNING", "CHECKING_OUTPUT"]
    else:
        assert diagnostic["status"] == "VALIDATION_FAILED", diagnostic
        assert attempt["failure"]["code"] == expected, json.dumps(diagnostic, ensure_ascii=False)
        assert progress["state"] == "FAILED"
        assert progress["phase"] == ("CHECKING_OUTPUT" if expected == "OUTPUT_MISSING" else "TEST_RUNNING")
    assert not list(jobs.iterdir())
    assert _command(["docker", "ps", "-aq", "--filter", "label=rs.model-validation=true"]).stdout.strip() == ""


def test_real_offline_environment_build_and_dependency_rejection():
    from io import BytesIO
    from pathlib import Path
    from services.model.packages import parse_model_package
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, RuntimeFailure

    if "WORKER_GPU_BUILD_CONTEXT" not in os.environ:
        pytest.skip("需显式指定受控 GPU 离线构建目录")
    options = gpu_config()
    options["profiles"][0]["build_context"] = str(Path(os.environ["WORKER_GPU_BUILD_CONTEXT"]).resolve())
    options["profiles"][0]["image_digest"] = None
    runtime = DockerRuntime(WorkerConfig.model_validate(options), rebuild=True)
    with parse_model_package(BytesIO(gpu_package())) as package:
        with pytest.raises(RuntimeFailure, match="未匹配"):
            runtime.prepare(package.manifest, "0" * 64, None)
        digest, logs = runtime.prepare(package.manifest, package.dependency_sha256, None)
        assert digest.startswith("sha256:")
        assert "Approved offline environment" in logs
        # A built environment is reusable by immutable ID on a retry.
        reused = DockerRuntime(WorkerConfig.model_validate(options))
        assert reused.prepare(package.manifest, package.dependency_sha256, digest)[0] == digest


def test_real_archived_deeplab_weights_through_worker(uploads):
    from pathlib import Path
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime
    from model_worker.worker import BuildWorker

    if "WORKER_REAL_MODEL_PACKAGE" not in os.environ:
        pytest.skip("需显式指定 make_worker_examples 生成的生产权重验收包")
    connection, client, _, store = uploads
    with Path(os.environ["WORKER_REAL_MODEL_PACKAGE"]).open("rb") as source:
        response = client.post("/api/models/upload", data={"model_name": "DeepLab GPU Worker"}, files={"file": ("model.zip", source, "application/zip")})
    assert response.status_code == 200, response.text
    version = response.json()["data"]
    engine, sessions = schema_sessions(connection)

    async def process():
        try:
            assert await BuildWorker(sessions, store, DockerRuntime(WorkerConfig.model_validate(gpu_config())), store.root.parent / "jobs").run_once()
        finally:
            await engine.dispose()

    asyncio.run(process())
    result = client.get(f'/api/models/{version["model_id"]}/versions/{version["version_id"]}/diagnostics').json()["data"]
    assert result["status"] == "AVAILABLE", json.dumps(result, ensure_ascii=False)
    assert '"strict_weights": true' in result["attempts"][0]["logs"]
    assert '"model_device": "cuda:0"' in result["attempts"][0]["logs"]


def test_gpu_timeout_retry_uses_same_assets_and_same_environment(uploads):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime
    from model_worker.worker import BuildWorker

    connection, client, _, store = uploads
    first = client.post("/api/models/upload", data={"model_name": "同资产GPU重试"}, files={
        "file": ("model.zip", gpu_package("timeout", memory_mb=2048), "application/zip"),
    }).json()["data"]
    path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'
    engine, sessions = schema_sessions(connection)
    options = gpu_config()
    options["timeout_seconds"] = 1

    async def process():
        try:
            await BuildWorker(sessions, store, DockerRuntime(WorkerConfig.model_validate(options)), store.root.parent / "jobs").run_once()
            failed = client.get(path + "/diagnostics").json()["data"]
            assert failed["attempts"][0]["failure"]["code"] == "TIMEOUT"
            assert client.post(path + "/retry").status_code == 200
            options["timeout_seconds"] = 90
            await BuildWorker(sessions, store, DockerRuntime(WorkerConfig.model_validate(options)), store.root.parent / "jobs").run_once()
            success = client.get(path + "/diagnostics").json()["data"]
            assert success["status"] == "AVAILABLE", json.dumps(success, ensure_ascii=False)
            assert success["identity"] == failed["identity"]
            assert success["attempts"][0]["image_digest"] == failed["attempts"][0]["image_digest"]
            assert len(success["attempts"]) == 2
        finally:
            await engine.dispose()

    asyncio.run(process())
