"""Opt-in formal Xception adapter and upload-to-catalog acceptance on a real GPU."""
import asyncio
import json
import os
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

import pytest

from tests.test_deeplab_xception_package import formal_package_path  # noqa: F401
from tests.test_model_package_upload_postgres import _sessions, uploads  # noqa: F401

pytest_plugins = ("tests.test_system_model_catalog_postgres",)
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1" or os.environ.get("RUN_CONTAINER_INTEGRATION") != "1",
    reason="需显式启用隔离 PostgreSQL 与真实 GPU 容器验收",
)
ROOT = Path(__file__).resolve().parents[1]

# This source executes in the approved container; the Web env stays Torch-free.
ADAPTER_CONTRACT = '''import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import numpy as np
import torch
from adapter import ModelAdapter

assert torch.cuda.is_available() and torch.cuda.device_count() == 1
adapter = ModelAdapter()
adapter.load()
batch = np.linspace(0, 1, 2*3*64*80, dtype=np.float32).reshape(2,3,64,80)
original = batch.copy()
probabilities = adapter.predict(batch)
assert isinstance(probabilities, np.ndarray) and probabilities.dtype == np.float32
assert probabilities.shape == (2,6,64,80)
assert np.isfinite(probabilities).all() and (probabilities >= 0).all() and (probabilities <= 1).all()
np.testing.assert_allclose(probabilities.sum(axis=1), 1, rtol=0, atol=1e-5)
np.testing.assert_array_equal(batch, original)
for index in range(2):
    np.testing.assert_allclose(adapter.predict(batch[index:index+1]), probabilities[index:index+1], rtol=1e-4, atol=1e-5)
del adapter
torch.cuda.empty_cache()

# A missing head parameter must fail; strict=False would silently accept it.
with TemporaryDirectory() as scratch:
    target = Path(scratch)
    target.joinpath('config.json').write_bytes(Path('/model/config.json').read_bytes())
    target.joinpath('weights').mkdir()
    state = torch.load('/model/weights/best_epoch_weights.pth', map_location='cpu', weights_only=True)
    del state['cls_conv.bias']
    torch.save(state, target / 'weights/best_epoch_weights.pth')
    del state
    os.chdir(target)
    try:
        try:
            ModelAdapter().load()
        except RuntimeError as error:
            assert 'Missing key(s)' in str(error) and 'cls_conv.bias' in str(error)
        else:
            raise AssertionError('incomplete checkpoint was accepted')
    finally:
        os.chdir('/model')
print(json.dumps({'adapter_contract': 'passed', 'strict_missing_key': 'rejected', 'batch_shape': [2,6,64,80]}))
'''


def test_formal_adapter_loads_strictly_and_returns_batched_probabilities(formal_package_path, tmp_path):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, _command
    from services.model_packages import parse_model_package

    config = WorkerConfig.read(ROOT / "model_worker/runtime-profiles.example.json")
    runtime = DockerRuntime(config)
    with formal_package_path.open("rb") as source, parse_model_package(source) as package:
        model = tmp_path / "model"
        for asset in package.assets:
            target = model / asset.path
            target.parent.mkdir(parents=True, exist_ok=True)
            copyfile(asset.source, target)
        image, _ = runtime.prepare(package.manifest, package.dependency_sha256, None)
    device = runtime._gpu_devices(config.profiles[0], 1)[0]
    name = "ticket59-adapter-" + uuid4().hex
    try:
        result = _command([
            "docker", "run", "--name", name, "--label", "rs.model-validation=true", "--rm",
            "--user", "65534:65534", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--memory", "4096m", "--memory-swap", "4096m",
            "--cpus", "2", "--pids-limit", "128", "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m,mode=1777",
            "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "HOME=/tmp", "--env", "CUDA_CACHE_PATH=/tmp/cuda-cache",
            "--gpus", '"device=' + device + '"', "--workdir", "/model",
            "--mount", f"type=bind,source={model.resolve()},target=/model,readonly",
            "--entrypoint", "python", image, "-c", ADAPTER_CONTRACT,
        ], timeout=180, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert '"adapter_contract": "passed"' in result.stdout, result.stdout + result.stderr
        assert '"strict_missing_key": "rejected"' in result.stdout
    finally:
        runtime.cleanup(name)


def test_formal_upload_becomes_technically_available_and_first_production(uploads, formal_package_path):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, _command
    from model_worker.worker import BuildWorker

    connection, client, user, store = uploads
    with formal_package_path.open("rb") as source:
        response = client.post("/api/models/upload", data={"model_name": "DeepLabV3+（Xception）"},
                               files={"file": ("deeplab-xception-1.0.0.zip", source, "application/zip")})
    assert response.status_code == 200, response.text
    version = response.json()["data"]
    before = client.get("/api/models/list").json()["data"]["items"][0]
    assert before["production_version_id"] is None
    engine, sessions = _sessions(connection)
    jobs = store.root.parent / "jobs"

    async def process():
        try:
            assert await BuildWorker(sessions, store, DockerRuntime(WorkerConfig.read(
                ROOT / "model_worker/runtime-profiles.example.json")), jobs).run_once()
        finally:
            await engine.dispose()

    asyncio.run(process())
    path = f'/api/models/{version["model_id"]}/versions/{version["version_id"]}'
    diagnostics = client.get(path + "/diagnostics").json()["data"]
    assert diagnostics["status"] == "AVAILABLE", json.dumps(diagnostics, ensure_ascii=False)
    attempt = diagnostics["attempts"][0]
    assert attempt["result"]["valid_pixels"] == 62
    assert attempt["result"]["gpu_count"] == 1
    assert '"strict_weights": true' in attempt["logs"]
    assert '"model_device": "cuda:0"' in attempt["logs"]
    user.is_admin = False
    items = client.get("/api/models/list").json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["model_name"] == "DeepLabV3+（Xception）"
    assert items[0]["production_version_id"] == version["version_id"]
    assert items[0]["version"]["version"] == "1.0.0"
    assert items[0]["version"]["status"] == "AVAILABLE"
    assert items[0]["business_capabilities"] == ["land-cover"]
    assert not list(jobs.iterdir())
    assert _command(["docker", "ps", "-aq", "--filter", "label=rs.model-validation=true"]).stdout.strip() == ""
