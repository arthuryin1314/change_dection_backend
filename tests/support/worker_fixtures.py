"""Executable GPU fixtures. These sources are only imported inside containers."""
from io import BytesIO
import hashlib
import json
from zipfile import ZIP_DEFLATED, ZipFile

import yaml

from tests.support.model_package_fixtures import change_manifest, valid_manifest


ENVIRONMENT = b"name: torch271-cu128\ndependencies:\n  - python=3.11.13\n  - pytorch=2.7.1\n  - cuda=12.8\n  - numpy=2.4.6\n  - rasterio=1.4.4\n  - pydantic=2.14.1\n  - pyyaml=6.0.3\n"
DEPENDENCY_HASH = hashlib.sha256(json.dumps([["environment.yml", hashlib.sha256(ENVIRONMENT).hexdigest()]], separators=(",", ":")).encode()).hexdigest()
GPU_IMAGE = "sha256:41aee04dd50c079d38ab47f5810b54919a8433990cb4817f50efe23ab536ace7"

FAKE_ADAPTER = '''import json
import os
from pathlib import Path
import time
import numpy as np
import torch

class ModelAdapter:
    def load(self):
        self.config = json.loads(Path("config.json").read_text())
        case = self.config["case"]
        if case == "oom":
            chunks = []
            while True:
                chunks.append(bytearray(32 * 1024 * 1024))
        if case == "nonzero":
            os._exit(7)
        if case == "missing":
            os._exit(0)
        if case == "timeout":
            time.sleep(3)
        if case == "load-failure":
            raise RuntimeError("synthetic weight load failure")
        assert os.getuid() != 0
        assert sorted(item.name for item in Path("/sys/class/net").iterdir()) == ["lo"]
        assert not Path("/var/run/docker.sock").exists()
        for path in (Path("/model/probe"), Path("/runtime/probe"), Path("/probe")):
            try:
                path.write_text("forbidden")
            except OSError:
                pass
            else:
                raise AssertionError("read-only mount is writable")
        assert torch.cuda.is_available() and torch.cuda.device_count() == 1
        self.weight = json.loads(Path("weights/model.pth").read_text())["scale"]
        matrix = torch.arange(4096, device="cuda", dtype=torch.float32).reshape(64, 64)
        actual = matrix @ (torch.eye(64, device="cuda") * self.weight)
        torch.cuda.synchronize()
        torch.testing.assert_close(actual.cpu(), torch.arange(4096).reshape(64,64) * 2, rtol=0, atol=0, check_dtype=False)
        print(json.dumps({"cuda_matrix": "exact-match", "device": str(actual.device), "isolation": "passed", "weight_loaded": True}), flush=True)

    def predict(self, first, *second):
        n, _, h, w = first.shape
        classes = 2 if second else 6
        probabilities = torch.zeros((n, classes, h, w), device="cuda", dtype=torch.float32)
        probabilities[:, 1] = 1
        if self.config["case"] == "bad-probabilities":
            probabilities.fill_(float("nan"))
        return probabilities.cpu().numpy()
'''


def gpu_package(case="success", *, paired=False, version="1.0.0", memory_mb=1024):
    manifest = (change_manifest if paired else valid_manifest)(
        version=version, tile_size=32, overlap=8, size_divisor=16, batch_size=1,
        framework={"name": "pytorch", "version": "2.7.1"}, cuda="12.8",
        resources={"cpu_cores": 2, "memory_mb": memory_mb, "gpu_count": 1},
    )
    return zipped(manifest, {"adapter.py": FAKE_ADAPTER.encode(), "weights/model.pth": b'{"scale":2}',
                             "config.json": json.dumps({"case": case}).encode()})


def zipped(manifest, files):
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        for name, content in {"manifest.yml": yaml.safe_dump(manifest, allow_unicode=True).encode(),
                              "environment.yml": ENVIRONMENT, **files}.items():
            archive.writestr(name, content)
    return stream.getvalue()


def gpu_config():
    return {"profiles": [{"id": "torch271-cu128", "image_digest": GPU_IMAGE,
                          "framework": {"name": "pytorch", "version": "2.7.1"}, "cuda": "12.8",
                          "dependency_sha256": [DEPENDENCY_HASH],
                          "architectures": ["sm_75", "sm_80", "sm_86", "sm_90", "sm_100", "sm_120"],
                          "minimum_driver": {"Windows": "570.65", "Linux": "570.26"}, "minimum_free_mb": 2048}]}
