"""Formal model package contract; never import the framework in the Web env."""
import json
import os
from pathlib import Path

import yaml
import pytest

from schemas.model_manifest import ModelManifest


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "model_packages" / "deeplab_xception"


@pytest.mark.model_source
def test_formal_xception_manifest_preserves_production_class_and_input_contract():
    manifest = ModelManifest.model_validate(yaml.safe_load((ASSETS / "manifest.yml").read_text(encoding="utf-8")))
    config = json.loads((ASSETS / "config.json").read_text(encoding="utf-8"))
    assert config == {"backbone": "xception", "num_classes": 6, "downsample_factor": 16}
    assert manifest.version == "1.0.0"
    assert manifest.class_mapping == [0, 1, 2, 3, 4, 5]
    assert [item.name for item in manifest.classes] == ["其他／背景", "水系", "林地", "道路", "种植土地", "房屋建筑"]
    assert manifest.input_bands == [1, 2, 3]
    assert manifest.normalization.scale == 1 / 255
    assert manifest.normalization.offset == 0
    assert (manifest.tile_size, manifest.overlap, manifest.batch_size) == (512, 128, 1)
    assert manifest.output.contract == "land-cover-6/v1"
    assert manifest.resources.gpu_count == 1


def test_builder_refuses_a_wrong_checkpoint_before_publishing_an_archive(tmp_path):
    from scripts.build_deeplab_xception_package import build_package

    weights = tmp_path / "best_epoch_weights.pth"
    weights.write_bytes(b"not the archived six-class production checkpoint")
    output = tmp_path / "formal.zip"
    with pytest.raises(ValueError, match="生产权重 SHA256"):
        build_package(weights, output)
    assert not output.exists()


@pytest.fixture(scope="module")
def formal_package_path():
    if "WORKER_XCEPTION_PACKAGE" not in os.environ:
        pytest.skip("需显式指定 build_deeplab_xception_package 生成的正式生产权重包")
    return Path(os.environ["WORKER_XCEPTION_PACKAGE"])


def test_built_package_contains_only_the_archived_checkpoint_and_inference_assets(formal_package_path):
    from services.model_packages import parse_model_package

    with formal_package_path.open("rb") as source, parse_model_package(source) as package:
        assert {asset.path for asset in package.assets} == {
            "adapter.py", "config.json", "environment.yml", "manifest.yml", "nets/deeplabv3_plus.py",
            "nets/xception.py", "nets/mobilenetv2.py", "weights/best_epoch_weights.pth",
        }
        weights = [asset for asset in package.assets if asset.kind == "weight"]
        assert len(weights) == 1
        assert weights[0].sha256 == "7bd7e4e82257e14c999ac28b1d3d52e307dc465b29461843910d1a9e747c474e"
        assert package.dependency_sha256 == "9031c1a51ec82377fab3b67176ae74923fdfb130d5c97c7e8c201025aa72a9a9"
