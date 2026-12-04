"""Opt-in real GPU inference and independent HANet/Changer publication."""
import asyncio
import json
import os
from pathlib import Path
from shutil import copyfile
from uuid import uuid4
from zipfile import ZipFile

import pytest
import yaml

from tests.test_opencd_package import formal_opencd_package  # noqa: F401
from tests.test_model_package_upload_postgres import _sessions, uploads  # noqa: F401

pytest_plugins = ("tests.test_system_model_catalog_postgres",)
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1" or os.environ.get("RUN_CONTAINER_INTEGRATION") != "1",
    reason="需显式启用隔离 PostgreSQL 与真实 GPU 容器验收",
)
ROOT = Path(__file__).resolve().parents[1]

ADAPTER_CONTRACT = '''import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import numpy as np
import torch
import yaml
from adapter import ModelAdapter

assert torch.cuda.is_available() and torch.cuda.device_count() == 1
assert importlib.util.find_spec('mmcv._ext') is None, 'must use mmcv-lite without compiled operators'
adapter = ModelAdapter()
adapter.load()
first = np.linspace(0,255,2*3*64*96,dtype=np.float32).reshape(2,3,64,96)
second = np.flip(first,axis=3).copy()
original = first.copy(),second.copy()
probabilities = adapter.predict(first,second)
assert probabilities.shape == (2,2,64,96) and probabilities.dtype == np.float32
assert np.isfinite(probabilities).all() and (probabilities>=0).all() and (probabilities<=1).all()
np.testing.assert_allclose(probabilities.sum(axis=1),1,rtol=0,atol=1e-6)
np.testing.assert_array_equal(first,original[0])
np.testing.assert_array_equal(second,original[1])
for index in range(2):
    np.testing.assert_allclose(adapter.predict(first[index:index+1],second[index:index+1]),
                               probabilities[index:index+1],rtol=1e-4,atol=1e-5)
del adapter
torch.cuda.empty_cache()

# Independent known logits check preprocessor buffers, RGB order, both inputs,
# softmax and the changed class; actual architecture is checked above.
class KnownLogits(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.data_preprocessor = torch.nn.Module()
        self.data_preprocessor.register_buffer('mean',torch.tensor([10,20,30,40,50,60]).reshape(6,1,1))
        self.data_preprocessor.register_buffer('std',torch.tensor([2,4,5,10,20,25]).reshape(6,1,1))
    def encode_decode(self,inputs,metadata):
        assert len(metadata)==len(inputs)
        changed=inputs[:,:1]+inputs[:,1:2]+inputs[:,2:3]+2*inputs[:,3:4]+inputs[:,4:5]+inputs[:,5:6]
        return torch.cat((torch.zeros_like(changed),changed),dim=1)
controlled=ModelAdapter()
controlled.device=torch.device('cuda')
controlled.model=KnownLogits().cuda()
a=np.array([[8,10,12],[20,20,20],[30,30,30]],dtype=np.float32).reshape(1,3,1,3).repeat(2,axis=0)
b=np.array([[40,40,40],[50,50,50],[60,60,60]],dtype=np.float32).reshape(1,3,1,3).repeat(2,axis=0)
np.testing.assert_allclose(controlled.predict(a,b)[:,1],[[[.26894143,.5,.7310586]]]*2,atol=1e-7)
b[:,0]+=10
np.testing.assert_allclose(controlled.predict(a,b)[:,1],[[[.7310586,.8807971,.95257413]]]*2,atol=1e-7)

# The production state must load completely; never tolerate missing parameters.
manifest=yaml.safe_load(Path('/model/manifest.yml').read_text())
with TemporaryDirectory() as scratch:
    folder=Path(scratch)
    (folder/'weights').mkdir()
    (folder/'config.json').write_bytes(Path('/model/config.json').read_bytes())
    from numpy._core.multiarray import _reconstruct, scalar
    from mmengine.logging.history_buffer import HistoryBuffer
    with torch.serialization.safe_globals([getattr,np.dtype,np.ndarray,_reconstruct,scalar,HistoryBuffer,
                                            np.dtypes.Float32DType,np.dtypes.Float64DType,np.dtypes.Int64DType]):
        checkpoint=torch.load('/model/'+manifest['weights'][0],map_location='cpu',weights_only=True)
    key=next(iter(checkpoint['state_dict']))
    del checkpoint['state_dict'][key]
    torch.save(checkpoint,folder/manifest['weights'][0])
    del checkpoint
    os.chdir(folder)
    try:
        try:
            ModelAdapter().load()
        except RuntimeError as error:
            assert 'Missing key(s)' in str(error) and key in str(error)
        else:
            raise AssertionError('incomplete state dict was accepted')
    finally:
        os.chdir('/model')
print(json.dumps({'adapter_contract':'passed','compiled_ops':'unavailable','strict_missing_key':'rejected',
                  'batch_shape':[2,2,64,96]}))
'''


def test_real_opencd_adapter_probability_contract_without_compiled_ops(formal_opencd_package, tmp_path):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, _command
    from services.model_packages import parse_model_package

    name, path = formal_opencd_package
    config = WorkerConfig.read(ROOT / "model_worker/runtime-profiles.example.json")
    runtime = DockerRuntime(config)
    with path.open("rb") as source, parse_model_package(source) as package:
        model = tmp_path / "model"
        for asset in package.assets:
            target = model / asset.path
            target.parent.mkdir(parents=True, exist_ok=True)
            copyfile(asset.source, target)
        image, _ = runtime.prepare(package.manifest, package.dependency_sha256, None)
    profile = runtime.prepared_profiles[image]
    device = runtime._gpu_devices(profile, 1)[0]
    container = "ticket64-" + name + "-" + uuid4().hex
    try:
        result = _command([
            "docker", "run", "--name", container, "--label", "rs.model-validation=true", "--rm",
            "--user", "65534:65534", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--memory", "4096m", "--memory-swap", "4096m",
            "--cpus", "2", "--pids-limit", "128", "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m,mode=1777",
            "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "HOME=/tmp", "--env", "CUDA_CACHE_PATH=/tmp/cuda-cache",
            "--gpus", '"device=' + device + '"', "--workdir", "/model",
            "--mount", f"type=bind,source={model.resolve()},target=/model,readonly",
            "--env", "PYTHONPATH=/model", "--entrypoint", "python", image, "-c", ADAPTER_CONTRACT,
        ], timeout=180, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert '"adapter_contract": "passed"' in result.stdout
        assert '"strict_missing_key": "rejected"' in result.stdout
    finally:
        runtime.cleanup(container)


@pytest.mark.parametrize("affected", ["hanet", "changer"])
def test_models_validate_fail_and_offline_independently_in_binary_business_catalog(uploads, affected, tmp_path):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime
    from model_worker.worker import BuildWorker

    paths = {}
    for name in ("hanet", "changer"):
        variable = "WORKER_" + name.upper() + "_PACKAGE"
        if variable not in os.environ:
            pytest.skip("需显式指定正式包：" + variable)
        paths[name] = Path(os.environ[variable])
    connection, client, user, store = uploads
    versions = {}
    engine, sessions = _sessions(connection)
    jobs = store.root.parent / "jobs"

    async def process():
        try:
            return await BuildWorker(sessions, store, DockerRuntime(WorkerConfig.read(
                ROOT / "model_worker/runtime-profiles.example.json")), jobs).run_once()
        finally:
            await engine.dispose()

    def diagnostics(version):
        return client.get(f'/api/models/{version["model_id"]}/versions/{version["version_id"]}/diagnostics').json()["data"]

    for name, path in paths.items():
        with ZipFile(path) as archive:
            manifest = yaml.safe_load(archive.read("manifest.yml"))
        with path.open("rb") as stream:
            response = client.post("/api/models/upload", data={"model_name": "HANet" if name == "hanet" else "Changer"},
                                   files={"file": (name + ".zip", stream, "application/zip")})
        assert response.status_code == 200, response.text
        versions[name] = response.json()["data"]
        assert asyncio.run(process())
        record = diagnostics(versions[name])
        assert record["status"] == "AVAILABLE", json.dumps(record, ensure_ascii=False)
        # The alignment fixture overlaps by 7 × 7 cells, with five masked cells.
        expected_valid_pixels = 44 if manifest.get("alignment") is not None else 61
        assert record["attempts"][0]["result"]["valid_pixels"] == expected_valid_pixels
        assert record["attempts"][0]["result"]["gpu_count"] == 1
        assert '"strict_weights": true' in record["attempts"][0]["logs"]
    assert diagnostics(versions["hanet"])["image_digest"] == diagnostics(versions["changer"])["image_digest"]
    for administrator in (True, False):
        user.is_admin = administrator
        items = client.get("/api/models/list").json()["data"]["items"]
        assert {item["model_name"] for item in items} == {"HANet", "Changer"}
        for item in items:
            assert item["model_type"] == "change-detection" and item["business_capabilities"] == ["binary-change"]
            assert item["version"]["status"] == "AVAILABLE"
        for query in ({"business": "land-cover"}, {"modelType": "land-cover"}):
            assert client.get("/api/models/list", params=query).json()["data"]["total"] == 0
    user.is_admin = True
    # A new version's failure cannot mutate the other logical model or its production version.
    broken = tmp_path / "broken.zip"
    with ZipFile(paths[affected]) as source, ZipFile(broken, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "manifest.yml":
                manifest = yaml.safe_load(content)
                manifest["version"] = "broken-1"
                content = yaml.safe_dump(manifest, allow_unicode=True).encode("utf-8")
            elif name == "adapter.py":
                content = b"raise RuntimeError('ticket64 controlled validation failure')\n"
            target.writestr(name, content)
    with broken.open("rb") as stream:
        response = client.post('/api/models/upload', data={"model_id": versions[affected]["model_id"]},
                               files={"file": ("broken.zip", stream, "application/zip")})
    assert response.status_code == 200, response.text
    assert asyncio.run(process())
    assert diagnostics(response.json()["data"])["status"] == "VALIDATION_FAILED"
    other = "changer" if affected == "hanet" else "hanet"
    assert diagnostics(versions[other])["status"] == "AVAILABLE"
    version = versions[affected]
    response = client.post(f'/api/models/{version["model_id"]}/versions/{version["version_id"]}/offline')
    assert response.status_code == 200, response.text
    assert diagnostics(version)["status"] == "OFFLINE"
    assert diagnostics(versions[other])["status"] == "AVAILABLE"
    item = next(item for item in client.get("/api/models/list").json()["data"]["items"]
                if item["id"] == versions[other]["model_id"])
    assert item["production_version_id"] == versions[other]["version_id"]
    assert not list(jobs.iterdir())
