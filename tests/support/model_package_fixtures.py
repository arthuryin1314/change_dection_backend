"""Small non-executable model packages for upload/worker-contract acceptance."""
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import yaml

from utils.classification_contract import ordered_class_definitions


def valid_manifest(**overrides):
    manifest = {
        "model_type": "land-cover", "version": "1.0.0", "entrypoint": "adapter:ModelAdapter",
        "inputs": 1, "classes": ordered_class_definitions(), "class_mapping": [0, 1, 2, 3, 4, 5],
        "output": {"contract": "land-cover-6/v1", "dtype": "uint8", "nodata": 255, "prediction": "probabilities"},
        "input_bands": [1, 2, 3], "input_dtype": "float32",
        "normalization": {"scale": 1 / 255, "offset": 0},
        "tile_size": 256, "overlap": 32, "size_divisor": 32, "batch_size": 1,
        "framework": {"name": "pytorch", "version": "2.5"}, "cuda": None,
        "resources": {"cpu_cores": 2, "memory_mb": 4096, "gpu_count": 0},
        "weights": ["weights/model.pth"], "configs": ["config.json"],
    }
    manifest.update(overrides)
    return manifest


def change_manifest(**overrides):
    manifest = valid_manifest(
        model_type="change-detection", inputs=2,
        classes=[{"id": 0, "name": "未变化"}, {"id": 1, "name": "变化"}],
        class_mapping=[0, 1], threshold=0.5,
        output={"contract": "change-detection-2/v1", "dtype": "uint8", "nodata": 255,
                "prediction": "probabilities"},
    )
    manifest.update(overrides)
    return manifest


def package_bytes(manifest=None, *, extra=None):
    files = {
        "manifest.yml": yaml.safe_dump(valid_manifest() if manifest is None else manifest, allow_unicode=True).encode(),
        "environment.yml": b"name: fixture\ndependencies:\n  - python=3.11\n",
        "adapter.py": b"class ModelAdapter:\n    pass\n", "weights/model.pth": b"fixture-weight",
        "config.json": b"{}",
    }
    if extra is not None:
        files.update(extra)
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return stream.getvalue()
