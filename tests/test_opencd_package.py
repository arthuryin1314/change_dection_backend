"""HANet/Changer public package and dual-input adapter contracts."""
import importlib.util
import os
from pathlib import Path

import numpy as np
import pytest
import yaml

from schemas.model_manifest import ModelManifest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["hanet", "changer"])
def test_manifest_declares_independent_binary_dual_input_model(name):
    folder = ROOT / "model_packages" / name
    manifest = ModelManifest.model_validate(yaml.safe_load((folder / "manifest.yml").read_text(encoding="utf-8")))
    assert (manifest.model_type, manifest.inputs, manifest.version) == ("change-detection", 2, "1.0.0")
    assert manifest.class_mapping == [0, 1]
    assert [item.name for item in manifest.classes] == ["未变化", "变化"]
    assert manifest.output.contract == "change-detection-2/v1"
    assert (manifest.normalization.scale, manifest.normalization.offset) == (1, 0)
    assert (manifest.tile_size, manifest.overlap, manifest.threshold) == (256, 48, 0.5)
    assert manifest.configs == ["config.json"] and len(manifest.weights) == 1
    assert manifest.resources.gpu_count == 1


@pytest.fixture(params=["hanet", "changer"])
def controlled_adapter(request):
    torch = pytest.importorskip("torch", reason="无 Torch Web 环境；数值契约另由显式 GPU 测试执行")
    path = ROOT / "model_packages" / request.param / "adapter.py"
    spec = importlib.util.spec_from_file_location(request.param + "_adapter", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class KnownLogits(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.data_preprocessor = torch.nn.Module()
            self.data_preprocessor.register_buffer("mean", torch.tensor([10, 20, 30, 40, 50, 60]).reshape(6, 1, 1))
            self.data_preprocessor.register_buffer("std", torch.tensor([2, 4, 5, 10, 20, 25]).reshape(6, 1, 1))

        def encode_decode(self, inputs, metadata):
            assert len(metadata) == len(inputs)
            assert metadata[0]["pad_shape"] == (inputs.shape[2], inputs.shape[3], 3)
            # Distinguishes both time points and all RGB bands, including swapping.
            changed = inputs[:, :1] + inputs[:, 1:2] + inputs[:, 2:3] + 2 * inputs[:, 3:4] + inputs[:, 4:5] + inputs[:, 5:6]
            return torch.cat((torch.zeros_like(changed), changed), dim=1)

    adapter = module.ModelAdapter()
    adapter.model = KnownLogits()
    adapter.device = torch.device("cpu")
    adapter.load = lambda: None
    return adapter


def test_predict_uses_preprocessor_buffers_rgb_pair_order_and_softmax(controlled_adapter):
    first = np.array([[8, 10, 12], [20, 20, 20], [30, 30, 30]], dtype=np.float32).reshape(1, 3, 1, 3).repeat(2, axis=0)
    second = np.array([[40, 40, 40], [50, 50, 50], [60, 60, 60]], dtype=np.float32).reshape(1, 3, 1, 3).repeat(2, axis=0)
    original = first.copy(), second.copy()
    result = controlled_adapter.predict(first, second)
    assert result.shape == (2, 2, 1, 3) and result.dtype == np.float32
    np.testing.assert_allclose(result[:, 1], [[[0.26894143, 0.5, 0.7310586]]] * 2, atol=1e-7)
    np.testing.assert_allclose(result.sum(axis=1), 1, atol=1e-7)
    np.testing.assert_array_equal(first, original[0])
    np.testing.assert_array_equal(second, original[1])
    second[:, 0] += 10
    np.testing.assert_allclose(controlled_adapter.predict(first, second)[:, 1],
                               [[[0.7310586, 0.8807971, 0.95257413]]] * 2, atol=1e-7)


@pytest.mark.parametrize("name", ["hanet", "changer"])
def test_builder_rejects_foreign_checkpoint_without_publishing(name, tmp_path):
    from scripts.build_opencd_package import build_package

    checkpoint = tmp_path / "wrong.pth"
    checkpoint.write_bytes(b"wrong checkpoint")
    with pytest.raises(ValueError, match="生产权重 SHA256"):
        build_package(name, checkpoint, tmp_path / "model.zip")
    assert not (tmp_path / "model.zip").exists()


@pytest.fixture(params=["hanet", "changer"])
def formal_opencd_package(request):
    variable = "WORKER_" + request.param.upper() + "_PACKAGE"
    if variable not in os.environ:
        pytest.skip("需显式指定正式模型包：" + variable)
    return request.param, Path(os.environ[variable])


def test_formal_packages_are_independent_and_share_only_runtime(formal_opencd_package):
    import json
    from services.model_packages import parse_model_package

    name, path = formal_opencd_package
    provenance = json.loads((ROOT / "model_packages" / name / "source.json").read_text(encoding="utf-8"))
    with path.open("rb") as source, parse_model_package(source) as package:
        paths = {asset.path for asset in package.assets}
        assert package.manifest.configs == ["config.json"]
        assert {asset.path for asset in package.assets if asset.kind == "weight"} == {
            "weights/" + Path(provenance["weights"]["path"]).name}
        assert next(asset.sha256 for asset in package.assets if asset.kind == "weight") == provenance["weights"]["sha256"]
        assert package.dependency_sha256 == "6f0cf7c63b98740059f7aabff0ff86d63fa00d99e2aaaad71d350ddc732113d5"
        assert not any("cgnet" in path.lower() or "mmdet" in path.lower() or "Dockerfile" in path for path in paths)
        assert ("opencd/models/backbones/hanet.py" in paths) == (name == "hanet")
        assert ("opencd/models/decode_heads/changer.py" in paths) == (name == "changer")
