"""Opt-in platform checks of formal release ZIPs supplied from outside the backend."""
import os
from pathlib import Path

import pytest

from services.model_packages import parse_model_package


pytest_plugins = ("tests.support.formal_packages",)


def test_built_package_contains_only_the_archived_checkpoint_and_inference_assets(formal_package_path):
    with formal_package_path.open("rb") as source, parse_model_package(source) as package:
        assert {asset.path for asset in package.assets} == {
            "adapter.py", "config.json", "environment.yml", "manifest.yml", "nets/deeplabv3_plus.py",
            "nets/xception.py", "nets/mobilenetv2.py", "weights/best_epoch_weights.pth",
        }
        weights = [asset for asset in package.assets if asset.kind == "weight"]
        assert len(weights) == 1
        assert weights[0].sha256 == "7bd7e4e82257e14c999ac28b1d3d52e307dc465b29461843910d1a9e747c474e"
        assert package.dependency_sha256 == "9031c1a51ec82377fab3b67176ae74923fdfb130d5c97c7e8c201025aa72a9a9"


def test_formal_package_contains_only_inference_assets_and_verified_weights(formal_lcd_package):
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


@pytest.fixture(params=["hanet", "changer"])
def formal_opencd_package(request):
    variable = "WORKER_" + request.param.upper() + "_PACKAGE"
    if variable not in os.environ:
        pytest.skip("需显式指定正式模型包：" + variable)
    return request.param, Path(os.environ[variable])


def test_formal_packages_are_independent_and_share_only_runtime(formal_opencd_package):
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
