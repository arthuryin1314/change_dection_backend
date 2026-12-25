"""Opt-in inference on real isolated GPU containers, including formal Xception."""
import asyncio
import json
import os
from pathlib import Path

import pytest

from tests.support.inference import run_standalone_cli, submit
from tests.support.worker_fixtures import FAKE_ADAPTER, gpu_config, zipped
from tests.support.model_package_fixtures import valid_manifest
from tests.support.postgres import CONTAINER_MARKS

pytestmark = CONTAINER_MARKS


def inference_package(case):
    # Basic validation sees value 1; the business fixture sees value 5.
    # Thus each package reaches AVAILABLE through real validation first.
    trigger = '''
        if first.max() > 0.01:
            case = self.config["inference_case"]
            if case == "timeout":
                time.sleep(10)
            if case == "nonzero":
                os._exit(7)
            if case == "missing":
                os._exit(0)
            if case == "oom":
                chunks = []
                while True:
                    chunks.append(bytearray(32 * 1024 * 1024))
            if case in ("classes", "spatial"):
                import rasterio
                from affine import Affine
                with rasterio.open("/input/0.tif") as src:
                    profile = src.profile.copy()
                    profile.update(count=1, dtype="uint8", nodata=255)
                    if case == "spatial":
                        profile["transform"] = Affine.translation(1, 1) * src.transform
                    data = np.full((src.height, src.width), 250 if case == "classes" else 1, dtype=np.uint8)
                    data[(src.read_masks() == 0).any(axis=0)] = 255
                    with rasterio.open("/output/mask.tif", "w", **profile) as out:
                        out.write(data, 1)
                os._exit(0)
'''
    adapter = FAKE_ADAPTER.replace("        n, _, h, w = first.shape", trigger + "        n, _, h, w = first.shape")
    manifest = valid_manifest(tile_size=32, overlap=8, size_divisor=16, batch_size=1,
        framework={"name": "pytorch", "version": "2.7.1"}, cuda="12.8",
        resources={"cpu_cores": 2, "memory_mb": 2048, "gpu_count": 1})
    return zipped(manifest, {"adapter.py": adapter.encode(), "weights/model.pth": b'{"scale":2}',
                            "config.json": json.dumps({"case": "success", "inference_case": case}).encode()})


def run_real(env, package, *, timeout=90, standalone=False):
    from inference_worker.worker import InferenceWorker
    from model_worker.config import WorkerConfig
    from model_worker.gpu_queue import GpuPool
    from model_worker.runtime import DockerRuntime
    from model_worker.worker import BuildWorker

    response = env.client.post("/api/models/upload", data={"model_name": "真实GPU推理"},
                               files={"file": ("model.zip", package, "application/zip")})
    assert response.status_code == 200, response.text
    model = response.json()["data"]
    config = WorkerConfig.model_validate(gpu_config())

    async def validate():
        await BuildWorker(env.sessions, env.store, DockerRuntime(config), env.root / "build-jobs",
                          gpu_pool=GpuPool(env.sessions)).run_once()

    asyncio.run(validate())
    version_url = f'/api/models/{model["model_id"]}/versions/{model["version_id"]}'
    diagnostic = env.client.get(version_url + "/diagnostics").json()["data"]
    assert diagnostic["status"] == "AVAILABLE", diagnostic
    response = env.client.post(version_url + "/production")
    assert response.status_code == 200, response.text
    result_id = submit(env, model)
    config.timeout_seconds = timeout
    if standalone:
        process = run_standalone_cli(env, config.model_dump(mode="json"), "--once")
        assert process.returncode == 0, process.stdout + process.stderr
    else:
        worker = InferenceWorker(env.sessions, env.store, DockerRuntime(config), env.root / "jobs", env.root / "results")
        assert asyncio.run(worker.run_once())
    return env.client.get(f"/api/identification-results/{result_id}").json()["data"]


@pytest.mark.parametrize("case,expected", [
    ("success", None), ("timeout", "TIMEOUT"), ("oom", "OOM"), ("nonzero", "NONZERO_EXIT"),
    ("missing", "OUTPUT_MISSING"), ("classes", "CLASS_OUT_OF_RANGE"), ("spatial", "SPATIAL_METADATA_MISMATCH"),
])
def test_real_inference_isolation_failure_codes_and_cleanup(inference_env, case, expected):
    from model_worker.runtime import _command
    env = inference_env
    result = run_real(env, inference_package(case), timeout=1 if case == "timeout" else 90)
    if expected is None:
        assert result["status"] == "SUCCEEDED", result
        assert result["grid"]["width"] == 9 and result["grid"]["height"] == 7
    else:
        assert result["status"] == "FAILED", result
        assert result["failure"]["code"] == expected, result
        assert not (env.root / "results" / result["result_id"]).exists()
    assert not list((env.root / "jobs").iterdir())
    assert _command(["docker", "ps", "-aq", "--filter", "label=rs.model-inference=true"]).stdout.strip() == ""


def test_formal_xception_runs_business_image_to_native_grid(inference_env):
    if "WORKER_XCEPTION_PACKAGE" not in os.environ:
        pytest.skip("需显式指定正式 DeepLab Xception 模型包")
    package = Path(os.environ["WORKER_XCEPTION_PACKAGE"]).read_bytes()
    result = run_real(inference_env, package, standalone=True)
    assert result["status"] == "SUCCEEDED", result
    assert result["source"]["model"]["version"] == "1.0.0"
    assert result["grid"]["width"] == 9 and result["grid"]["height"] == 7
