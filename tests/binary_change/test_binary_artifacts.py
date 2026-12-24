import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from model_worker.runtime import DockerRuntime
from rs_runner import run
from rs_runner.alignment import NoCommonValidPixelsError
from schemas.model.manifest import ModelManifest
from services.binary_change.artifacts import (
    BinaryArtifactError,
    binary_artifact_path,
    binary_storage_root,
    inspect_binary_artifact,
    persist_binary_artifact,
)
from tests.support.model_package_fixtures import change_manifest
from tests.support.rasters import ComparePair, write_raster


@pytest.mark.parametrize("relative_root", [None, "relative-artifacts"])
def test_binary_storage_root_resolves_relative_to_backend(monkeypatch, tmp_path, relative_root):
    monkeypatch.chdir(tmp_path)
    backend_root = Path(__file__).resolve().parents[2]
    if relative_root is None:
        monkeypatch.delenv("CHANGE_RESULT_ARTIFACT_DIR", raising=False)
        expected = backend_root / "uploads" / "change_result_artifacts" / "binary-change"
    else:
        monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", relative_root)
        expected = backend_root / "relative-artifacts" / "binary-change"
    assert binary_storage_root() == expected


def test_binary_storage_root_respects_absolute_config(monkeypatch, tmp_path):
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(tmp_path / "results"))

    assert binary_storage_root() == tmp_path / "results" / "binary-change"


@pytest.fixture
def runner_artifact(tmp_path):
    manifest = ModelManifest.model_validate(change_manifest(alignment="first-grid-nearest/v1"))
    before_pixels = np.full((3, 2, 6), 10, dtype=np.uint8)
    before_pixels[1, 0, 3] = 255
    after_pixels = np.full((3, 1, 2), 10, dtype=np.uint8)
    after_pixels[:, 0, 1] = 40
    before = write_raster(tmp_path / "before.tif", before_pixels,
                          transform=from_origin(500000, 3200000, 1, 1))
    after = write_raster(tmp_path / "after.tif", after_pixels,
                         transform=from_origin(500002, 3200000, 2, 2))
    output = tmp_path / "mask.tif"
    run(manifest, [before, after], output, ComparePair())
    return output, DockerRuntime._check_output(manifest, [before, after], output, business=True)


def test_saved_runner_output_is_reusable_after_worker_output_is_removed(tmp_path, runner_artifact):
    output, report = runner_artifact
    root = tmp_path / "results"
    metadata = json.loads(json.dumps(persist_binary_artifact(output, root, 73, report=report)))
    output.unlink()

    assert inspect_binary_artifact(binary_artifact_path(root, 73), metadata).status == "available"
    assert metadata["valid_pixels"] == 7
    with rasterio.open(binary_artifact_path(root, 73)) as saved:
        assert (saved.width, saved.height, saved.crs.to_epsg(), saved.transform, saved.nodata) == (
            6, 2, 4528, from_origin(500000, 3200000, 1, 1), 255,
        )
        np.testing.assert_array_equal(saved.read(1), [[255, 255, 0, 255, 1, 1], [255, 255, 0, 0, 1, 1]])
        np.testing.assert_array_equal(saved.read_masks(1), [[0, 0, 255, 0, 255, 255], [0, 0, 255, 255, 255, 255]])


@pytest.mark.parametrize("damage", ["missing", "truncated", "shifted_grid", "moved_hole", "external_mask"])
def test_reuse_rejects_damaged_raster(tmp_path, runner_artifact, damage):
    output, report = runner_artifact
    root = tmp_path / "results"
    metadata = persist_binary_artifact(output, root, 73, report=report)
    saved = binary_artifact_path(root, 73)

    if damage == "missing":
        saved.unlink()
    elif damage == "truncated":
        with saved.open("r+b") as stream:
            stream.truncate(saved.stat().st_size - 1)
        # Its header and grid are readable even though the final strip is incomplete.
        with rasterio.open(saved) as dataset:
            assert (dataset.width, dataset.height) == (6, 2)
    elif damage == "shifted_grid":
        with rasterio.open(saved, "r+") as dataset:
            dataset.transform = from_origin(500001, 3200000, 1, 1)
        with rasterio.open(saved) as dataset:
            assert dataset.read(1)[0, 4] == 1
    elif damage == "moved_hole":
        with rasterio.open(saved, "r+") as dataset:
            pixels = dataset.read(1)
            pixels[0, 2], pixels[0, 3] = 255, 0
            dataset.write(pixels, 1)
        with rasterio.open(saved) as dataset:
            assert (dataset.read_masks(1) > 0).sum() == 7
    else:
        with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False), rasterio.open(saved, "r+") as dataset:
            dataset.write_mask(np.full((2, 6), 255, dtype=np.uint8))
        assert saved.with_suffix(".tif.msk").is_file()

    assert inspect_binary_artifact(saved, metadata).status == ("missing" if damage == "missing" else "corrupt")


def test_failed_publication_preserves_the_last_verified_file(tmp_path, runner_artifact):
    output, report = runner_artifact
    root = tmp_path / "results"
    metadata = persist_binary_artifact(output, root, 73, report=report)
    with rasterio.open(output, "r+") as dataset:
        dataset.transform = from_origin(500001, 3200000, 1, 1)

    with pytest.raises(BinaryArtifactError, match="网格"):
        persist_binary_artifact(output, root, 73, report=report)

    assert inspect_binary_artifact(binary_artifact_path(root, 73), metadata).status == "available"
    assert list(binary_artifact_path(root, 73).parent.iterdir()) == [binary_artifact_path(root, 73)]


def test_reuse_rejects_missing_validity_metadata(tmp_path, runner_artifact):
    output, report = runner_artifact
    root = tmp_path / "results"
    metadata = json.loads(json.dumps(persist_binary_artifact(output, root, 73, report=report)))
    del metadata["valid_pixels"]

    assert inspect_binary_artifact(binary_artifact_path(root, 73), metadata).status == "pending_verification"


def test_no_common_pixels_cannot_be_published(tmp_path):
    transform = from_origin(500000, 3200000, 1, 1)
    output = write_raster(tmp_path / "mask.tif", np.full((1, 1, 2), 255, dtype=np.uint8),
                          transform=transform)
    report = {"shape": [1, 2], "crs": "EPSG:4528", "transform": list(transform)[:6], "valid_pixels": 0}
    root = tmp_path / "results"

    with pytest.raises(NoCommonValidPixelsError, match="没有共同有效像素"):
        persist_binary_artifact(output, root, 73, report=report)

    assert not binary_artifact_path(root, 73).exists()
