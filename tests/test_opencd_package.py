"""HANet/Changer public package and dual-input adapter contracts."""
import importlib.util
import os
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pytest
import yaml

from schemas.model_manifest import ModelManifest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.model_source
@pytest.mark.parametrize("name", ["hanet", "changer"])
def test_manifest_declares_independent_binary_dual_input_model(name):
    folder = ROOT / "model_packages" / name
    manifest = ModelManifest.model_validate(yaml.safe_load((folder / "manifest.yml").read_text(encoding="utf-8")))
    assert (manifest.model_type, manifest.inputs, manifest.version) == ("change-detection", 2, "1.1.0")
    assert manifest.alignment == "first-grid-nearest/v1"
    assert manifest.class_mapping == [0, 1]
    assert [item.name for item in manifest.classes] == ["未变化", "变化"]
    assert manifest.output.contract == "change-detection-2/v1"
    assert (manifest.normalization.scale, manifest.normalization.offset) == (1, 0)
    assert (manifest.tile_size, manifest.overlap, manifest.threshold) == (256, 48, 0.5)
    assert manifest.configs == ["config.json"] and len(manifest.weights) == 1
    assert manifest.resources.gpu_count == 1


@pytest.fixture(params=["hanet", "changer"])
def controlled_adapter(request, monkeypatch):
    torch = pytest.importorskip("torch", reason="无 Torch Web 环境；数值契约另由显式 GPU 测试执行")
    monkeypatch.syspath_prepend(str(ROOT / "model_packages" / "lcd_net"))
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
    return request.param, adapter


@pytest.mark.model_source
def test_predict_uses_preprocessor_buffers_rgb_pair_order_and_softmax(controlled_adapter):
    _, adapter = controlled_adapter
    first = np.array([[8, 10, 12], [20, 20, 20], [30, 30, 30]], dtype=np.float32).reshape(1, 3, 1, 3).repeat(2, axis=0)
    second = np.array([[40, 40, 40], [50, 50, 50], [60, 60, 60]], dtype=np.float32).reshape(1, 3, 1, 3).repeat(2, axis=0)
    original = first.copy(), second.copy()
    result = adapter.predict(first, second)
    assert result.shape == (2, 2, 1, 3) and result.dtype == np.float32
    np.testing.assert_allclose(result[:, 1], [[[0.26894143, 0.5, 0.7310586]]] * 2, atol=1e-7)
    np.testing.assert_allclose(result.sum(axis=1), 1, atol=1e-7)
    np.testing.assert_array_equal(first, original[0])
    np.testing.assert_array_equal(second, original[1])
    second[:, 0] += 10
    np.testing.assert_allclose(adapter.predict(first, second)[:, 1],
                               [[[0.7310586, 0.8807971, 0.95257413]]] * 2, atol=1e-7)


@pytest.mark.model_source
def test_adapter_predicts_on_first_grid_and_preserves_nodata(controlled_adapter, tmp_path):
    import rasterio
    from rasterio.transform import from_origin
    from rs_runner import run
    from tests.support.rasters import write_raster

    name, adapter = controlled_adapter
    path = ROOT / "model_packages" / name / "manifest.yml"
    manifest = ModelManifest.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    first = np.broadcast_to(np.array([10, 20, 30], dtype=np.uint8)[:, None, None], (3, 2, 6)).copy()
    first[1, 0, 4] = 255
    second = np.array([[[30, 50]], [[50, 50]], [[60, 60]]], dtype=np.uint8)
    transform = from_origin(500000, 3200000, 1, 1)
    first_path = write_raster(tmp_path / "first.tif", first, transform=transform)
    second_path = write_raster(tmp_path / "second.tif", second, transform=from_origin(500002, 3200000, 2, 2))
    output = tmp_path / "mask.tif"
    result = run(manifest, [first_path, second_path], output, adapter)

    assert result.valid_pixels == 7
    with rasterio.open(output) as saved:
        assert (saved.crs.to_epsg(), saved.transform, saved.nodata) == (4528, transform, 255)
        np.testing.assert_array_equal(saved.read(1), [[255, 255, 0, 0, 255, 1], [255, 255, 0, 0, 1, 1]])


@pytest.mark.parametrize("name", ["hanet", "changer"])
def test_builder_rejects_foreign_checkpoint_without_publishing(name, tmp_path):
    from scripts.build_opencd_package import build_package

    checkpoint = tmp_path / "wrong.pth"
    checkpoint.write_bytes(b"wrong checkpoint")
    with pytest.raises(ValueError, match="生产权重 SHA256"):
        build_package(name, checkpoint, tmp_path / "model.zip")
    assert not (tmp_path / "model.zip").exists()


@pytest.mark.model_source
@pytest.mark.parametrize("name", ["hanet", "changer"])
def test_default_zip_name_and_alignment(name, tmp_path, monkeypatch, capsys):
    import hashlib
    import json
    from shutil import copyfile
    import sys
    from scripts import build_opencd_package as builder

    for model, filenames in ((name, ("adapter.py", "config.json", "environment.yml", "manifest.yml")),
                             ("lcd_net", ("alignment.py",))):
        folder = tmp_path / "model_packages" / model
        folder.mkdir(parents=True)
        for filename in filenames:
            copyfile(ROOT / "model_packages" / model / filename, folder / filename)
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    title, checkpoint_name, _ = builder.MODELS[name]
    checkpoint = tmp_path / checkpoint_name
    checkpoint.write_bytes(b"fixture checkpoint")
    monkeypatch.setitem(builder.MODELS, name, (title, checkpoint_name, hashlib.sha256(checkpoint.read_bytes()).hexdigest()))
    monkeypatch.setattr(sys, "argv", ["build_opencd_package", "--model", name, "--weights", str(checkpoint)])

    builder.main()
    report = json.loads(capsys.readouterr().out)
    assert Path(report["output"]).name == f"{name}-1.1.0.zip"
    assert report["version"] == "1.1.0"
    with ZipFile(report["output"]) as archive:
        assert "alignment.py" in archive.namelist()


@pytest.fixture(params=["hanet", "changer"])
def formal_opencd_package(request):
    variable = "WORKER_" + request.param.upper() + "_PACKAGE"
    if variable not in os.environ:
        pytest.skip("需显式指定正式模型包：" + variable)
    return request.param, Path(os.environ[variable])


def test_formal_packages_are_independent_and_share_only_runtime(formal_opencd_package):
    from services.model_packages import parse_model_package

    name, path = formal_opencd_package
    # Weight paths and hashes from docs/ticket-72-acceptance.md.
    expected_weight = {
        "hanet": ("weights/best_mIoU_epoch_91.pth",
                  "7c3427b662c1f74f53488fb7afc6a120f80552bc6d21ed89aa176485dfc1b10e"),
        "changer": ("weights/best_mIoU_epoch_88.pth",
                    "14e27c9b5edd3be8c3e9478b735427e671378afbb6288244e583be8139290401"),
    }[name]
    with path.open("rb") as source, parse_model_package(source) as package:
        paths = {asset.path for asset in package.assets}
        assert package.manifest.configs == ["config.json"]
        assert [(asset.path, asset.sha256) for asset in package.assets if asset.kind == "weight"] == [expected_weight]
        assert package.dependency_sha256 == "6f0cf7c63b98740059f7aabff0ff86d63fa00d99e2aaaad71d350ddc732113d5"
        assert not any("cgnet" in path.lower() or "mmdet" in path.lower() or "Dockerfile" in path for path in paths)
        assert ("opencd/models/backbones/hanet.py" in paths) == (name == "hanet")
        assert ("opencd/models/decode_heads/changer.py" in paths) == (name == "changer")
