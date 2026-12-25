"""Independent Worker entrypoints through upload, validation and business inference."""

from pathlib import Path

import pytest
import rasterio
from rasterio.transform import from_origin

from tests.support.binary_change import TASKS, pair, submit as submit_binary
from tests.support.inference import run_standalone_cli, submit
from tests.support.postgres import POSTGRES_MARKS, REQUIRES_CONTAINER_INTEGRATION
from tests.support.worker_fixtures import gpu_config, gpu_package


pytestmark = POSTGRES_MARKS
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("paired", [False, True], ids=["land-cover", "binary-change"])
@pytest.mark.parametrize("formal", [False, pytest.param(True, marks=REQUIRES_CONTAINER_INTEGRATION)], ids=["controlled", "formal"])
def test_standalone_workers_build_and_run_business_inference(inference_env, request, paired, formal):
    env = inference_env
    # Place the EPSG:4528 fixture inside zone 40 so the persisted area is measurable.
    with rasterio.open(env.source, "r+") as source:
        source.transform = from_origin(40500000, 3200000, 0.8, 0.8)
    if formal:
        fixture = "formal_lcd_package" if paired else "formal_package_path"
        package = request.getfixturevalue(fixture).read_bytes()
        build_config = ROOT / "model_worker/runtime-profiles.build.json"
        inference_config = ROOT / "model_worker/runtime-profiles.inference.json"
    else:
        package = gpu_package(paired=paired)
        build_config = inference_config = gpu_config()

    response = env.client.post("/api/models/upload", data={"model_name": "独立 Worker 验收"},
                               files={"file": ("model.zip", package, "application/zip")})
    assert response.status_code == 200, response.text
    model = response.json()["data"]
    version_url = f'/api/models/{model["model_id"]}/versions/{model["version_id"]}'
    diagnostics_url = version_url + "/diagnostics"
    assert env.client.get(diagnostics_url).json()["data"]["status"] == "UPLOADING"

    controlled_docker = None if formal else "success"
    build = run_standalone_cli(env, build_config, "--once", module="model_worker", controlled_docker=controlled_docker)
    assert build.returncode == 0, build.stdout + build.stderr
    diagnostics = env.client.get(diagnostics_url).json()["data"]
    assert diagnostics["status"] == "AVAILABLE", diagnostics
    attempt, = diagnostics["attempts"]
    assert attempt["stage"] == "AVAILABLE" and attempt["finished_at"] is not None
    assert attempt["result"]["inputs"] == (2 if paired else 1)
    assert attempt["result"]["gpu_count"] == 1
    if formal:
        assert '"strict_weights": true' in attempt["logs"]

    response = env.client.post(version_url + "/production")
    assert response.status_code == 200, response.text

    if paired:
        task = submit_binary(env, {**pair(env), "model_id": model["model_id"]})
        assert task["status"] == "QUEUED"
        result_url = f'{TASKS}/{task["task_id"]}'
    else:
        result_id = submit(env, model)
        result_url = f"/api/identification-results/{result_id}"
        assert env.client.get(result_url).json()["data"]["task_status"] == "QUEUED"

    inference = run_standalone_cli(env, inference_config, "--once", controlled_docker=controlled_docker)
    assert inference.returncode == 0, inference.stdout + inference.stderr
    assert '{"processed": true}' in inference.stdout
    result = env.client.get(result_url).json()["data"]
    assert result["status"] == "SUCCEEDED", result
    assert result["source"]["model"]["version_id"] == model["version_id"]

    if paired:
        raster = env.client.get(result_url + "/result/raster")
        assert raster.status_code == 200, raster.text
        with rasterio.MemoryFile(raster.content) as memory, memory.open() as mask:
            assert (mask.width, mask.height, mask.crs.to_epsg(), mask.nodata) == (9, 7, 4528, 255)
            assert sorted(set(mask.read(1).ravel())) in ([0, 255], [1, 255], [0, 1, 255])
            assert mask.read(1)[1, 2] == mask.read(1)[3, 4] == 255
            assert (mask.read_masks(1) != 0).sum() == 61
    else:
        assert result["area_status"] == "SUCCEEDED", (result, inference.stderr)
        classes = env.root / "results" / result_id / "classes.tif"
        validity = classes.with_name("valid_mask.tif")
        with rasterio.open(classes) as mask, rasterio.open(validity) as valid:
            assert (mask.width, mask.height, mask.crs.to_epsg()) == (9, 7, 4528)
            assert valid.read(1).sum() == 62
            assert valid.read(1)[1, 2] == 0
            assert mask.read(1).max() < 6
    assert not list((env.root / "jobs").iterdir())


def test_standalone_workers_recover_after_interruption_during_container_start(inference_env):
    env = inference_env
    response = env.client.post("/api/models/upload", data={"model_name": "中断后恢复"},
                               files={"file": ("model.zip", gpu_package(), "application/zip")})
    assert response.status_code == 200, response.text
    model = response.json()["data"]
    version_url = f'/api/models/{model["model_id"]}/versions/{model["version_id"]}'
    diagnostics = version_url + "/diagnostics"
    config, jobs = gpu_config(), env.root / "jobs"

    interrupted = run_standalone_cli(env, config, "--once", module="model_worker", controlled_docker="interrupted")
    assert interrupted.returncode == 82, interrupted.stdout + interrupted.stderr
    validating = env.client.get(diagnostics).json()["data"]
    assert validating["status"] == "VALIDATING"
    assert validating["attempts"][0]["finished_at"] is None
    assert len(list(jobs.iterdir())) == 1

    recovery = run_standalone_cli(env, config, "--recover-only", module="model_worker", controlled_docker="success")
    assert recovery.returncode == 0, recovery.stdout + recovery.stderr
    failed = env.client.get(diagnostics).json()["data"]
    assert failed["status"] == "VALIDATION_FAILED"
    assert failed["attempts"][0]["failure"]["code"] == "WORKER_INTERRUPTED"
    assert not list(jobs.iterdir())
    assert env.client.post(version_url + "/retry").status_code == 200
    completed = run_standalone_cli(env, config, "--once", module="model_worker", controlled_docker="success")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    available = env.client.get(diagnostics).json()["data"]
    assert available["status"] == "AVAILABLE"
    assert available["identity"] == failed["identity"]
    response = env.client.post(version_url + "/production")
    assert response.status_code == 200, response.text

    result_id = submit(env, model)
    result_url = f"/api/identification-results/{result_id}"
    interrupted = run_standalone_cli(env, config, "--once", controlled_docker="interrupted")
    assert interrupted.returncode == 82, interrupted.stdout + interrupted.stderr
    assert env.client.get(result_url).json()["data"]["task_status"] == "RUNNING"
    assert len(list(jobs.iterdir())) == 1

    recovery = run_standalone_cli(env, config, "--recover-only", controlled_docker="success")
    assert recovery.returncode == 0, recovery.stdout + recovery.stderr
    failed_result = env.client.get(result_url).json()["data"]
    assert (failed_result["status"], failed_result["task_status"]) == ("FAILED", "FAILED")
    assert failed_result["failure"]["code"] == "WORKER_INTERRUPTED"
    assert failed_result["failure_detail"]
    assert failed_result["started_at"] is not None and failed_result["completed_at"] is not None
    assert not list(jobs.iterdir())
    retry_id = submit(env, model)
    assert retry_id != result_id
    completed = run_standalone_cli(env, config, "--once", controlled_docker="success")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    retry_result = env.client.get(f"/api/identification-results/{retry_id}").json()["data"]
    assert (retry_result["status"], retry_result["task_status"]) == ("SUCCEEDED", "SUCCEEDED")
    assert env.client.get(result_url).json()["data"] == failed_result
    assert not list(jobs.iterdir())
