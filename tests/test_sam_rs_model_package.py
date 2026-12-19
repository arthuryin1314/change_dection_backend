"""SAM_RS package contract and legal unavailable-runtime path."""

import importlib.util
from pathlib import Path
import sys

import numpy as np
import pytest
import yaml

from schemas.model_manifest import ModelManifest


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "model_packages" / "sam_rs"


@pytest.fixture(autouse=True)
def clear_shared_package_modules():
    for name in ("model", "land_cover_adapter_contract"):
        sys.modules.pop(name, None)
    yield
    for name in ("model", "land_cover_adapter_contract"):
        sys.modules.pop(name, None)


def _adapter_module(monkeypatch):
    monkeypatch.syspath_prepend(str(PACKAGE))
    spec = importlib.util.spec_from_file_location("sam_rs_adapter", PACKAGE / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.model_source
def test_manifest_declares_sam_rs_land_cover_contract_and_resources():
    manifest = ModelManifest.model_validate(yaml.safe_load((PACKAGE / "manifest.yml").read_text(encoding="utf-8")))

    assert manifest.model_type == "land-cover"
    assert manifest.version == "1.0.0"
    assert manifest.entrypoint == "adapter:ModelAdapter"
    assert manifest.output.contract == "land-cover-6/v1"
    assert manifest.input_bands == [1, 2, 3]
    assert manifest.overlap == 128
    assert manifest.resources.gpu_count == 1
    assert manifest.resources.memory_mb >= 8192


@pytest.mark.model_source
def test_adapter_returns_six_class_probabilities_without_mutating_runner_block(monkeypatch):
    torch = pytest.importorskip("torch")
    module = _adapter_module(monkeypatch)

    class KnownLogits(torch.nn.Module):
        def forward(self, batch):
            values = batch[:, :1]
            return torch.cat((torch.zeros_like(values), values, torch.zeros_like(values),
                              torch.zeros_like(values), torch.zeros_like(values),
                              torch.zeros_like(values)), dim=1)

    adapter = module.ModelAdapter()
    adapter.model = KnownLogits()
    adapter.device = torch.device("cpu")
    source = np.array([[[[0.0, 0.5], [1.0, 0.25]], [[0.0, 0.5], [1.0, 0.25]],
                       [[0.0, 0.5], [1.0, 0.25]]]], dtype=np.float32)
    original = source.copy()

    result = adapter.predict(source)

    assert result.shape == (1, 6, 2, 2)
    assert result.dtype == np.float32
    np.testing.assert_allclose(result.sum(axis=1), 1, atol=1e-6)
    np.testing.assert_array_equal(source, original)


@pytest.mark.model_source
def test_adapter_exposes_stable_failure_when_cuda_is_unavailable(monkeypatch):
    torch = pytest.importorskip("torch")
    module = _adapter_module(monkeypatch)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)

    with pytest.raises(module.SAMRSRuntimeError, match="CUDA"):
        module.ModelAdapter().load()


def test_builder_rejects_unverified_checkpoint(tmp_path):
    from scripts.build_sam_rs_package import build_package

    weights = tmp_path / "wrong.pth"
    weights.write_bytes(b"not a production checkpoint")

    with pytest.raises(ValueError, match="生产权重 SHA256"):
        build_package(weights, tmp_path / "sam-rs.zip")
