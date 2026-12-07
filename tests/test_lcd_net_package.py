"""LCD-Net package and dual-input probability contract (Torch is optional)."""
import importlib.util
import os
from pathlib import Path

import numpy as np
import pytest
import yaml

from schemas.model_manifest import ModelManifest

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "model_packages" / "lcd_net"


def lcd_manifest(*, legacy=False):
    data = yaml.safe_load((ASSETS / "manifest.yml").read_text(encoding="utf-8"))
    if legacy:
        data.pop("alignment")
        data["version"] = "1.0.0"
    return ModelManifest.model_validate(data)


def test_lcd_manifest_keeps_normalization_inside_adapter_and_declares_binary_output():
    manifest = lcd_manifest()
    assert manifest.model_type == "change-detection" and manifest.inputs == 2
    assert (manifest.tile_size, manifest.overlap, manifest.threshold) == (256, 48, 0.5)
    assert manifest.input_bands == [1, 2, 3]
    assert manifest.normalization.scale == 1 and manifest.normalization.offset == 0
    assert manifest.class_mapping == [0, 1]
    assert [item.name for item in manifest.classes] == ["未变化", "变化"]
    assert manifest.output.contract == "change-detection-2/v1"
    assert manifest.resources.gpu_count == 1
    assert (manifest.version, manifest.alignment) == ("1.1.0", "first-grid-nearest/v1")


@pytest.fixture
def controlled_adapter(monkeypatch):
    torch = pytest.importorskip("torch", reason="适配器数值测试须在已有 Torch 环境运行；Web 环境保持无 Torch")
    monkeypatch.syspath_prepend(str(ASSETS))
    spec = importlib.util.spec_from_file_location("lcd_adapter", ASSETS / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class KnownLogits(torch.nn.Module):
        def forward(self, first, second):
            # Known values after normalization: 0 -> -1, 127.5 -> 0,
            # 255 -> 1. The second head deliberately disagrees.
            assert first.dtype == second.dtype == torch.float32
            return first[:, :1] + second[:, :1], torch.full_like(first[:, :1], 20)

    adapter = module.ModelAdapter()
    adapter.model = KnownLogits()
    adapter.device = torch.device("cpu")
    adapter.load = lambda: None
    return adapter


def test_dual_adapter_normalizes_both_inputs_uses_first_head_and_preserves_batches(controlled_adapter):
    first = np.array([0, 127.5, 255], dtype=np.float32).reshape(1, 1, 1, 3).repeat(3, axis=1).repeat(2, axis=0)
    second = np.full_like(first, 127.5)
    original = first.copy(), second.copy()
    result = controlled_adapter.predict(first, second)
    assert result.shape == (2, 2, 1, 3) and result.dtype == np.float32
    np.testing.assert_allclose(result[:, 1], [[[0.26894143, 0.5, 0.7310586]]] * 2, atol=1e-7)
    np.testing.assert_allclose(result[:, 0], [[[0.7310586, 0.5, 0.2689414]]] * 2, atol=1e-7)
    np.testing.assert_array_equal(first, original[0])
    np.testing.assert_array_equal(second, original[1])


def test_lcd_adapter_and_runner_preserve_pair_grid_nodata_and_threshold(tmp_path, controlled_adapter):
    import rasterio
    from rs_runner import run
    from tests.test_rs_runner import write_raster

    first = np.zeros((3, 3, 5), dtype=np.uint8)
    second = np.full_like(first, 128)
    first[:, :, 3:] = 254
    first[:, 0, 0] = 255
    second[:, 2, 4] = 255
    paths = [write_raster(tmp_path / "first.tif", first), write_raster(tmp_path / "second.tif", second)]
    manifest = lcd_manifest()
    output = tmp_path / "mask.tif"
    result = run(manifest, paths, output, controlled_adapter)
    with rasterio.open(output) as target, rasterio.open(paths[0]) as source:
        assert (target.crs, target.transform, target.shape) == (source.crs, source.transform, source.shape)
        np.testing.assert_array_equal(target.read(1), [[255, 0, 0, 1, 1], [0, 0, 0, 1, 1], [0, 0, 0, 1, 255]])
        assert target.nodata == 255
    assert result.valid_pixels == 13


def test_builder_rejects_an_unverified_checkpoint(tmp_path):
    from scripts.build_lcd_net_package import build_package

    checkpoint = tmp_path / "wrong.pth"
    checkpoint.write_bytes(b"not production weights")
    with pytest.raises(ValueError, match="生产权重 SHA256"):
        build_package(checkpoint, tmp_path / "lcd.zip")
    assert not (tmp_path / "lcd.zip").exists()


@pytest.mark.parametrize("difference", ["crs", "origin", "resolution", "width", "height"])
def test_lcd_pair_refuses_spatial_mismatch_before_model_loading(tmp_path, difference):
    from rasterio.transform import from_origin
    from rs_runner import run, RunnerInputError
    from tests.test_rs_runner import write_raster

    class MustNotLoad:
        def load(self):
            raise AssertionError("不一致影像不应进入模型")

    overrides = {
        "crs": {"crs": "EPSG:3857"},
        "origin": {"transform": from_origin(500001, 3200000, .8, .8)},
        "resolution": {"transform": from_origin(500000, 3200000, 1, 1)},
        "width": {}, "height": {},
    }
    first = write_raster(tmp_path / "first.tif", np.zeros((3, 3, 5), dtype=np.uint8))
    second_pixels = np.zeros((3, 4 if difference == "height" else 3, 6 if difference == "width" else 5), dtype=np.uint8)
    second = write_raster(tmp_path / "second.tif", second_pixels, **overrides[difference])
    manifest = lcd_manifest(legacy=True)
    output = tmp_path / "mask.tif"
    with pytest.raises(RunnerInputError, match="不自动重采样"):
        run(manifest, [first, second], output, MustNotLoad())
    assert not output.exists()


@pytest.fixture(scope="module")
def formal_lcd_package():
    if "WORKER_LCD_PACKAGE" not in os.environ:
        pytest.skip("需显式指定 build_lcd_net_package 生成的 LCD-Net 正式包")
    return Path(os.environ["WORKER_LCD_PACKAGE"])


def test_formal_package_contains_only_inference_assets_and_verified_weights(formal_lcd_package):
    from services.model_packages import parse_model_package

    with formal_lcd_package.open("rb") as stream, parse_model_package(stream) as package:
        expected = {
            "adapter.py", "environment.yml", "manifest.yml", "network/LCD_Net.py", "network/MobileNetV2.py",
            "weights/LCD_Net_best_iou.pth",
        }
        if package.manifest.alignment is not None:
            assert package.manifest.version == "1.1.0"
            expected.add("alignment.py")
        else:
            assert package.manifest.version == "1.0.0"
        assert {asset.path for asset in package.assets} == expected
        assert next(asset.sha256 for asset in package.assets if asset.kind == "weight") == "107cb9a00768bc70e3eafca89659150364f9570cfd35957b7bc34e87ecb4c6b6"
        assert package.dependency_sha256 == "9031c1a51ec82377fab3b67176ae74923fdfb130d5c97c7e8c201025aa72a9a9"
