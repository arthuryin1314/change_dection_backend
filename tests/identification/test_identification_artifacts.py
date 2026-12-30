from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from services.identification.artifacts import check_artifacts
from utils.gis.classification_result_lock import classification_result_lock
from utils.gis.classification_storage import RasterGrid, write_classification_result


@pytest.fixture
def saved_artifacts(tmp_path):
    grid = RasterGrid(3, 2, "EPSG:32651", from_origin(500000, 3500000, 1, 1))
    values = np.ones((2, 3), dtype=np.uint8)
    stored = write_classification_result(tmp_path, "saved-result", grid, values, values)
    return SimpleNamespace(
        classes_path=stored.classes_path, valid_mask_path=stored.valid_mask_path,
        raster_width=grid.width, raster_height=grid.height, crs=grid.crs, transform=tuple(grid.transform),
    )


@pytest.fixture
def artifact_reads(monkeypatch):
    reads = []
    open_raster = rasterio.open

    class CountedRaster:
        def __init__(self, path, *args, **kwargs):
            self.path = path
            self.dataset = open_raster(path, *args, **kwargs)

        def __enter__(self):
            self.dataset.__enter__()
            return self

        def __exit__(self, *args):
            return self.dataset.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.dataset, name)

        def read(self, *args, **kwargs):
            reads.append(self.path)
            return self.dataset.read(*args, **kwargs)

    monkeypatch.setattr(rasterio, "open", CountedRaster)
    return reads


def test_unchanged_artifacts_are_only_pixel_checked_once(saved_artifacts, artifact_reads):
    assert check_artifacts(saved_artifacts).status == "AVAILABLE"
    assert artifact_reads == []

    validated = check_artifacts(saved_artifacts, verify_pixels=True)
    assert validated.status == "AVAILABLE"
    assert artifact_reads == [saved_artifacts.classes_path, saved_artifacts.valid_mask_path]
    artifact_reads.clear()

    assert check_artifacts(saved_artifacts, verify_pixels=True) == validated
    assert artifact_reads == []


def test_modified_saved_pixels_are_revalidated(saved_artifacts, artifact_reads):
    assert check_artifacts(saved_artifacts, verify_pixels=True).status == "AVAILABLE"

    with rasterio.open(saved_artifacts.valid_mask_path, "r+") as mask:
        values = mask.read(1)
        values[0, 0] = 2
        mask.write(values, 1)

    for _ in range(2):
        artifact_reads.clear()
        check = check_artifacts(saved_artifacts, verify_pixels=True)
        assert check.status == "MISSING"
        assert check.missing == ("valid_mask.tif",)
        assert artifact_reads == [saved_artifacts.classes_path, saved_artifacts.valid_mask_path]


def test_quick_checks_still_probe_readability_and_grid(saved_artifacts, artifact_reads, monkeypatch):
    assert check_artifacts(saved_artifacts, verify_pixels=True).status == "AVAILABLE"
    artifact_reads.clear()
    open_file = Path.open

    def inaccessible(path, *args, **kwargs):
        if path == saved_artifacts.classes_path:
            raise PermissionError("controlled storage failure")
        return open_file(path, *args, **kwargs)

    with monkeypatch.context() as unsupported:
        unsupported.setattr(Path, "open", inaccessible)
        assert check_artifacts(saved_artifacts, verify_pixels=True).status == "UNREADABLE"
    assert artifact_reads == []

    assert check_artifacts(saved_artifacts, verify_pixels=True).status == "AVAILABLE"
    assert artifact_reads == [saved_artifacts.classes_path, saved_artifacts.valid_mask_path]

    saved_artifacts.transform = tuple(from_origin(550000, 3500000, 1, 1))
    check = check_artifacts(saved_artifacts, verify_pixels=True)
    assert check.status == "MISSING"
    assert check.missing == ("classes.tif", "valid_mask.tif")


def test_cached_pixel_check_still_waits_for_the_artifact_read_lock(saved_artifacts):
    assert check_artifacts(saved_artifacts, verify_pixels=True).status == "AVAILABLE"

    with classification_result_lock(saved_artifacts.classes_path.parent):
        assert check_artifacts(saved_artifacts, verify_pixels=True).status == "BUSY"
