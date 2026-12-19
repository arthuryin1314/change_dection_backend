import asyncio
from io import BytesIO

from fastapi import UploadFile
import pytest

from utils.model_asset_storage import ModelAssetTooLargeError, save_upload_file


def test_streamed_size_limit_cleans_partial_asset(tmp_path):
    upload = UploadFile(file=BytesIO(b"12345"), filename="weights.pth", size=None)
    with pytest.raises(ModelAssetTooLargeError):
        asyncio.run(save_upload_file(upload, tmp_path / "assets", 7, 4))
    assert list((tmp_path / "assets" / "7").iterdir()) == []


def test_private_storage_round_trip_and_failed_publish_has_no_partial_assets(tmp_path):
    from services.model_packages import parse_model_package
    from tests.support.model_package_fixtures import package_bytes
    from utils.model_asset_storage import LocalModelAssetStore

    package = parse_model_package(BytesIO(package_bytes()))
    store = LocalModelAssetStore(tmp_path / "private")
    key = store.put(package.assets)
    weight = next(asset for asset in package.assets if asset.kind == "weight")
    assert store.asset_path(key, weight.sha256).read_bytes() == b"fixture-weight"
    with pytest.raises(ValueError):
        store.asset_path("../outside", weight.sha256)
    store.remove(key)
    assert list((tmp_path / "private").iterdir()) == []
