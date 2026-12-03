"""Opt-in real LCD-Net weights, dual-raster runner and technical-only catalog."""
import asyncio
import json
import os
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

import pytest

from tests.test_lcd_net_package import formal_lcd_package  # noqa: F401
from tests.test_model_package_upload_postgres import _sessions, uploads  # noqa: F401

pytest_plugins = ("tests.test_system_model_catalog_postgres",)
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1" or os.environ.get("RUN_CONTAINER_INTEGRATION") != "1",
    reason="需显式启用隔离 PostgreSQL 与真实 GPU 容器验收",
)
ROOT = Path(__file__).resolve().parents[1]

ADAPTER_CONTRACT = '''import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import numpy as np
import torch
import rasterio
from rasterio.transform import from_origin
import yaml
from adapter import ModelAdapter
from rs_runner import run, RunnerInputError
from schemas.model_manifest import ModelManifest

assert torch.cuda.is_available() and torch.cuda.device_count() == 1
adapter = ModelAdapter()
adapter.load()
first = np.linspace(0, 255, 2*3*64*96, dtype=np.float32).reshape(2,3,64,96)
second = np.flip(first, axis=3).copy()
original = first.copy(), second.copy()
probabilities = adapter.predict(first, second)
assert probabilities.shape == (2,2,64,96) and probabilities.dtype == np.float32
assert np.isfinite(probabilities).all() and (probabilities >= 0).all() and (probabilities <= 1).all()
np.testing.assert_allclose(probabilities.sum(axis=1), 1, rtol=0, atol=1e-6)
np.testing.assert_array_equal(first, original[0])
np.testing.assert_array_equal(second, original[1])
for index in range(2):
    np.testing.assert_allclose(adapter.predict(first[index:index+1], second[index:index+1]),
                               probabilities[index:index+1], rtol=1e-4, atol=1e-5)
del adapter
torch.cuda.empty_cache()

# Independent known logits make normalization/head/channel mistakes visible.
class KnownLogits(torch.nn.Module):
    def forward(self, first, second):
        return first[:, :1] + second[:, :1], torch.full_like(first[:, :1], 20)

controlled = ModelAdapter()
controlled.model = KnownLogits().cuda()
controlled.device = torch.device('cuda')
controlled.load = lambda: None
raw = np.array([0, 127.5, 255], dtype=np.float32).reshape(1,1,1,3).repeat(3, axis=1).repeat(2, axis=0)
actual = controlled.predict(raw, np.full_like(raw, 127.5))
np.testing.assert_allclose(actual[:,1], [[[0.26894143,0.5,0.7310586]]]*2, rtol=0, atol=1e-7)
np.testing.assert_allclose(actual[:,0], [[[0.7310586,0.5,0.2689414]]]*2, rtol=0, atol=1e-7)
manifest = ModelManifest.model_validate(yaml.safe_load(Path('/model/manifest.yml').read_text()))
# This contract check also exercises the pre-alignment same-grid route.
manifest = manifest.model_copy(update={'alignment': None})
with TemporaryDirectory() as scratch:
    folder = Path(scratch)
    a = np.zeros((3,3,5), dtype=np.uint8)
    b = np.full_like(a, 128)
    a[:,:,3:] = 254
    a[:,0,0] = b[:,2,4] = 255
    profile = dict(driver='GTiff', width=5, height=3, count=3, dtype='uint8', nodata=255,
                   crs='EPSG:4528', transform=from_origin(500000,3200000,.8,.8))
    paths = [folder/'first.tif', folder/'second.tif']
    for path, pixels in zip(paths, (a,b)):
        with rasterio.open(path,'w',**profile) as dataset:
            dataset.write(pixels)
    result = run(manifest, paths, folder/'mask.tif', controlled)
    with rasterio.open(folder/'mask.tif') as output, rasterio.open(paths[0]) as source:
        assert (output.crs,output.transform,output.shape) == (source.crs,source.transform,source.shape)
        np.testing.assert_array_equal(output.read(1), [[255,0,0,1,1],[0,0,0,1,1],[0,0,0,1,255]])
        assert output.nodata == 255 and result.valid_pixels == 13
    for changes in ({'crs':'EPSG:3857'}, {'transform':from_origin(500001,3200000,.8,.8)},
                    {'transform':from_origin(500000,3200000,1,1)}, {'width':6}):
        bad_profile = {**profile, **changes}
        with rasterio.open(paths[1],'w',**bad_profile) as dataset:
            dataset.write(np.ones((3,3,bad_profile['width']),dtype=np.uint8))
        try:
            run(manifest, paths, folder/'bad.tif', controlled)
        except RunnerInputError as error:
            assert '不自动重采样' in str(error)
        else:
            raise AssertionError('mismatched grid was accepted')
        assert not (folder/'bad.tif').exists()

# Strict loading must reject an incomplete production state dict.
with TemporaryDirectory() as scratch:
    folder = Path(scratch)
    (folder/'weights').mkdir()
    state = torch.load('/model/weights/LCD_Net_best_iou.pth', map_location='cpu', weights_only=True)
    del state['decoder.1.bias']
    torch.save(state, folder/'weights/LCD_Net_best_iou.pth')
    del state
    os.chdir(folder)
    try:
        try:
            ModelAdapter().load()
        except RuntimeError as error:
            assert 'Missing key(s)' in str(error) and 'decoder.1.bias' in str(error)
        else:
            raise AssertionError('incomplete checkpoint was accepted')
    finally:
        os.chdir('/model')
print(json.dumps({'adapter_contract':'passed', 'strict_missing_key':'rejected',
                  'paired_grid':'preserved', 'mismatched_grid':'rejected', 'batch_shape':[2,2,64,96]}))
'''


def test_real_lcd_adapter_probability_contract_and_paired_geotiffs(formal_lcd_package, tmp_path):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, _command
    from services.model_packages import parse_model_package

    config = WorkerConfig.read(ROOT / "model_worker/runtime-profiles.example.json")
    runtime = DockerRuntime(config)
    with formal_lcd_package.open("rb") as source, parse_model_package(source) as package:
        model = tmp_path / "model"
        for asset in package.assets:
            target = model / asset.path
            target.parent.mkdir(parents=True, exist_ok=True)
            copyfile(asset.source, target)
        image, _ = runtime.prepare(package.manifest, package.dependency_sha256, None)
    device = runtime._gpu_devices(config.profiles[0], 1)[0]
    name = "ticket63-adapter-" + uuid4().hex
    try:
        result = _command([
            "docker", "run", "--name", name, "--label", "rs.model-validation=true", "--rm",
            "--user", "65534:65534", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--memory", "4096m", "--memory-swap", "4096m",
            "--cpus", "2", "--pids-limit", "128", "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m,mode=1777",
            "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "HOME=/tmp", "--env", "CUDA_CACHE_PATH=/tmp/cuda-cache",
            "--gpus", '"device=' + device + '"', "--workdir", "/model",
            "--mount", f"type=bind,source={model.resolve()},target=/model,readonly",
            "--mount", f"type=bind,source={ROOT / 'rs_runner'},target=/runner/rs_runner,readonly",
            "--mount", f"type=bind,source={ROOT / 'schemas'},target=/runner/schemas,readonly",
            "--mount", f"type=bind,source={ROOT / 'utils'},target=/runner/utils,readonly",
            "--env", "PYTHONPATH=/model:/runner", "--entrypoint", "python", image, "-c", ADAPTER_CONTRACT,
        ], timeout=180, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert '"adapter_contract": "passed"' in result.stdout
        assert '"mismatched_grid": "rejected"' in result.stdout
        assert '"strict_missing_key": "rejected"' in result.stdout
    finally:
        runtime.cleanup(name)


def test_lcd_upload_is_technically_available_but_excluded_from_business_catalog(uploads, formal_lcd_package):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, _command
    from model_worker.worker import BuildWorker
    from services.model_packages import parse_model_package

    connection, client, user, store = uploads
    with formal_lcd_package.open("rb") as source, parse_model_package(source) as package:
        expected_valid_pixels = 44 if package.manifest.alignment is not None else 61
    with formal_lcd_package.open("rb") as source:
        response = client.post("/api/models/upload", data={"model_name": "LCD-Net"},
                               files={"file": (formal_lcd_package.name, source, "application/zip")})
    assert response.status_code == 200, response.text
    version = response.json()["data"]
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
    assert attempt["result"]["valid_pixels"] == expected_valid_pixels
    assert attempt["result"]["gpu_count"] == 1
    assert '"strict_weights": true' in attempt["logs"]
    assert '"model_device": "cuda:0"' in attempt["logs"]
    for administrator in (True, False):
        user.is_admin = administrator
        item = client.get("/api/models/list").json()["data"]["items"][0]
        assert item["model_name"] == "LCD-Net" and item["model_type"] == "change-detection"
        assert item["version"]["status"] == "AVAILABLE"
        assert item["production_version_id"] == version["version_id"]
        assert item["business_capabilities"] == []
        for query in ({"business": "land-cover"}, {"modelType": "land-cover"}):
            assert client.get("/api/models/list", params=query).json()["data"]["total"] == 0
    assert not list(jobs.iterdir())
    assert _command(["docker", "ps", "-aq", "--filter", "label=rs.model-validation=true"]).stdout.strip() == ""
