"""Contract tests for the four independently deployable land-cover packages."""

import importlib.util
import hashlib
from pathlib import Path
from shutil import copytree, ignore_patterns
import sys
from zipfile import ZipFile

import numpy as np
import pytest
import yaml

from schemas.model_manifest import ModelManifest


ROOT = Path(__file__).resolve().parents[1]
MODELS = (
    "da_dlv3", "unet", "unetformer", "transunet", "afenet", "deepkanseg",
    "wssnet_tiny", "emcad", "selfreg_unet", "efficientvim",
)


@pytest.mark.model_source
@pytest.mark.parametrize("name", MODELS)
def test_manifest_declares_independent_six_class_land_cover_package(name):
    folder = ROOT / "model_packages" / name
    manifest = ModelManifest.model_validate(yaml.safe_load((folder / "manifest.yml").read_text(encoding="utf-8")))
    assert manifest.model_type == "land-cover"
    assert manifest.inputs == 1
    assert manifest.output.contract == "land-cover-6/v1"
    assert manifest.class_mapping == [0, 1, 2, 3, 4, 5]
    assert [item.name for item in manifest.classes] == ["其他／背景", "水系", "林地", "道路", "种植土地", "房屋建筑"]
    assert manifest.input_bands == [1, 2, 3]
    assert manifest.resources.gpu_count == 1
    assert manifest.weights and manifest.configs == ["config.json"]


@pytest.mark.model_source
@pytest.mark.parametrize("name", MODELS)
def test_adapter_returns_six_class_probabilities_without_mutating_runner_block(name, monkeypatch):
    torch = pytest.importorskip("torch")
    folder = ROOT / "model_packages" / name
    spec = importlib.util.spec_from_file_location(f"{name}_adapter", folder / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(ROOT / "model_packages"))
    monkeypatch.syspath_prepend(str(folder))
    spec.loader.exec_module(module)

    class KnownLogits(torch.nn.Module):
        def forward(self, batch):
            values = batch[:, :1]
            return torch.cat((torch.zeros_like(values), values, torch.zeros_like(values), torch.zeros_like(values), torch.zeros_like(values), torch.zeros_like(values)), dim=1)

    adapter = module.ModelAdapter()
    adapter.model = KnownLogits()
    adapter.device = torch.device("cpu")
    source = np.array([[[[0.0, 0.5], [1.0, 0.25]], [[0.0, 0.5], [1.0, 0.25]], [[0.0, 0.5], [1.0, 0.25]]]], dtype=np.float32)
    original = source.copy()
    result = adapter.predict(source)
    assert result.shape == (1, 6, 2, 2)
    assert result.dtype == np.float32
    np.testing.assert_allclose(result.sum(axis=1), 1, atol=1e-6)
    np.testing.assert_array_equal(source, original)


@pytest.mark.parametrize("name", MODELS)
def test_builder_rejects_unverified_checkpoint(name, tmp_path):
    from scripts.build_land_cover_package import build_package

    weights = tmp_path / "wrong.pth"
    weights.write_bytes(b"not a production checkpoint")
    with pytest.raises(ValueError, match="生产权重 SHA256"):
        build_package(name, weights, tmp_path / f"{name}.zip")


@pytest.mark.model_source
def test_wssnet_builder_includes_nested_model_sources(monkeypatch, tmp_path):
    from scripts import build_land_cover_package as builder

    weights = tmp_path / "wssnet.pth"
    weights.write_bytes(b"test weights")
    digest = hashlib.sha256(weights.read_bytes()).hexdigest()
    monkeypatch.setitem(builder.MODELS["wssnet_tiny"], "sha256", digest)

    output = tmp_path / "wssnet.zip"
    builder.build_package("wssnet_tiny", weights, output)

    with ZipFile(output) as archive:
        names = set(archive.namelist())
    assert "models/modules/state_space.py" in names
    assert "models/modules/wavelet.py" in names


@pytest.mark.model_source
def test_cli_names_default_zip_after_packaged_manifest_version(tmp_path, monkeypatch):
    from scripts import build_land_cover_package as builder

    folder = tmp_path / "model_packages" / "wssnet_tiny"
    copytree(ROOT / "model_packages" / "wssnet_tiny", folder, ignore=ignore_patterns("__pycache__"))
    manifest_path = folder / "manifest.yml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = "2.3.4"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    weights = tmp_path / "weight.pth"
    weights.write_bytes(b"test weight")
    monkeypatch.setitem(builder.MODELS["wssnet_tiny"], "sha256", hashlib.sha256(weights.read_bytes()).hexdigest())
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["builder", "--model", "wssnet_tiny", "--weights", str(weights)])

    builder.main()

    with ZipFile(tmp_path / ".tmp/ticket68/wssnet_tiny-2.3.4.zip") as archive:
        assert yaml.safe_load(archive.read("manifest.yml"))["version"] == "2.3.4"


@pytest.mark.model_source
def test_wssnet_adapter_restores_runner_tile_shape(monkeypatch):
    torch = pytest.importorskip("torch")
    folder = ROOT / "model_packages" / "wssnet_tiny"
    spec = importlib.util.spec_from_file_location("wssnet_tile_shape_adapter", folder / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(ROOT / "model_packages"))
    monkeypatch.syspath_prepend(str(folder))
    spec.loader.exec_module(module)

    class HalfResolutionLogits(torch.nn.Module):
        def forward(self, batch):
            height, width = batch.shape[-2:]
            return torch.zeros((batch.shape[0], 6, height // 2, width // 2), device=batch.device)

    adapter = module.ModelAdapter()
    adapter.model = HalfResolutionLogits()
    adapter.device = torch.device("cpu")
    source = np.zeros((1, 3, 512, 512), dtype=np.float32)

    result = adapter.predict(source)

    assert result.shape == (1, 6, 512, 512)
    np.testing.assert_allclose(result.sum(axis=1), 1, atol=1e-6)


@pytest.mark.model_source
@pytest.mark.parametrize("name,compat", [
    ("emcad", "emcad_compat_timm.py"),
    ("selfreg_unet", "selfreg_compat_timm.py"),
    ("efficientvim", "efficientvim_compat_timm.py"),
])
def test_issue68_packages_vendor_missing_runtime_helpers(monkeypatch, tmp_path, name, compat):
    from scripts import build_land_cover_package as builder

    weights = tmp_path / f"{name}.pth"
    weights.write_bytes(b"test weights")
    digest = hashlib.sha256(weights.read_bytes()).hexdigest()
    monkeypatch.setitem(builder.MODELS[name], "sha256", digest)

    output = tmp_path / f"{name}.zip"
    package = builder.build_package(name, weights, output)

    assert package["dependency_sha256"] == "1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24"
    with ZipFile(output) as archive:
        assert compat in archive.namelist()
        assert "environment.yml" in archive.namelist()
