from pathlib import Path
from contextlib import nullcontext
import os
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from affine import Affine
from PIL import Image
from rasterio.env import get_gdal_config

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://user:pass@localhost/test",
)

from utils.gis.classification_storage import RasterGrid
from utils.gis.classification_result_lock import classification_result_lock
from services.change.transition_matrix import compute_transition_matrix_m2
from services.change.artifacts import _TRANSITION_COLORS, write_change_artifacts
from services.change.results import serialize_artifacts


def _write(
    directory: Path,
    values: np.ndarray,
    valid: np.ndarray,
    *,
    crs: str = "EPSG:3857",
    transform: Affine = Affine(10, 0, 0, 0, -10, 40),
):
    directory.mkdir()
    grid = RasterGrid(
        width=values.shape[1],
        height=values.shape[0],
        crs=crs,
        transform=transform,
    )
    paths = (directory / "classes.tif", directory / "valid.tif")
    profile = {
        "driver": "GTiff",
        "width": grid.width,
        "height": grid.height,
        "count": 1,
        "dtype": "uint8",
        "crs": grid.crs,
        "transform": grid.transform,
        "tiled": True,
        "blockxsize": 16,
        "blockysize": 16,
    }
    with rasterio.open(paths[0], "w", **profile) as ds:
        ds.write(values, 1)
    with rasterio.open(paths[1], "w", **profile) as ds:
        ds.write(valid, 1)
    return paths


def test_change_artifacts_publish_transition_raster_png_and_actual_legend(tmp_path):
    before = _write(
        tmp_path / "before",
        np.array([[0, 1, 2, 3]], dtype=np.uint8),
        np.array([[1, 1, 1, 0]], dtype=np.uint8),
    )
    after = _write(
        tmp_path / "after",
        np.array([[1, 1, 4, 5]], dtype=np.uint8),
        np.array([[1, 1, 1, 1]], dtype=np.uint8),
    )
    matrix = compute_transition_matrix_m2(*before, *after)

    artifacts = write_change_artifacts(
        before_classes_path=before[0],
        before_valid_mask_path=before[1],
        after_classes_path=after[0],
        after_valid_mask_path=after[1],
        result=matrix,
        storage_root=tmp_path / "artifacts",
        result_id="41",
    )

    assert set(artifacts) == {
        "artifact_version",
        "transition_geotiff",
        "visualization_png",
        "legend",
    }
    transition_path = tmp_path / "artifacts" / "41" / artifacts["transition_geotiff"]["filename"]
    with rasterio.open(transition_path) as dataset:
        assert (dataset.width, dataset.height) == (4, 1)
        assert dataset.dtypes == ("uint8",)
        assert dataset.nodata == 255
        np.testing.assert_array_equal(dataset.read(1), [[1, 255, 16, 255]])

    png_path = tmp_path / "artifacts" / "41" / artifacts["visualization_png"]["filename"]
    with Image.open(png_path) as image:
        assert max(image.size) <= 1600
        assert image.size == (4, 1)

    legend = (tmp_path / "artifacts" / "41" / artifacts["legend"]["filename"]).read_text(encoding="utf-8")
    assert '"classification_scheme_version": "land-cover-6/v1"' in legend
    assert '"nodata_value": 255' in legend
    assert '"code": 1' in legend
    assert '"code": 16' in legend
    assert '"code": 7' not in legend
    assert not list((tmp_path / "artifacts").glob(".41.*.tmp"))


def test_matrix_and_map_can_read_a_shared_middle_year(tmp_path):
    valid = np.ones((1, 2), dtype=np.uint8)
    early = _write(tmp_path / "2023", np.array([[0, 1]], dtype=np.uint8), valid)
    middle = _write(tmp_path / "2024", np.array([[1, 2]], dtype=np.uint8), valid)
    late = _write(tmp_path / "2025", np.array([[2, 3]], dtype=np.uint8), valid)

    with classification_result_lock(middle[0].parent, shared=True):
        early_matrix = compute_transition_matrix_m2(*early, *middle)
        late_matrix = compute_transition_matrix_m2(*middle, *late)
        write_change_artifacts(
            before_classes_path=middle[0],
            before_valid_mask_path=middle[1],
            after_classes_path=late[0],
            after_valid_mask_path=late[1],
            result=late_matrix,
            storage_root=tmp_path / "artifacts",
            result_id="68",
        )

    assert early_matrix.transition_pixel_counts[1] == 1
    with rasterio.open(tmp_path / "artifacts" / "68" / "transition.tif") as dataset:
        np.testing.assert_array_equal(dataset.read(1), [[8, 15]])


def test_same_crs_warp_preserves_equidistant_samples_and_masks_in_matrix_and_map(tmp_path):
    # The two transforms reproduce the A53/B53 tie points near their northwest corners.
    before_values = np.zeros((4, 22), dtype=np.uint8)
    before_values[1, 17] = 3
    before_values[3, 21] = 255
    before_mask = np.ones_like(before_values)
    before_mask[3, 21] = 0
    before = _write(
        tmp_path / "before", before_values, before_mask, crs="EPSG:4528",
        transform=Affine(1, 0, 40601732.5, 0, -1, 3554276.5),
    )
    after_values = np.fromfunction(lambda row, col: (row + 2 * col) % 6, (5, 9), dtype=np.uint8)
    after_values[0, 6] = 255
    after_mask = np.ones_like(after_values)
    after_mask[0, 6] = 0
    after = _write(
        tmp_path / "after", after_values, after_mask, crs="EPSG:4528",
        transform=Affine(0.7999999999998872, 0, 40601747.2, 0, -0.7999999999998947, 3554276.7999999984),
    )

    # Use narrow matrix windows to make a tie occur on a window boundary.
    matrix = compute_transition_matrix_m2(*before, *after, window_size=3)
    assert matrix.analysis["alignment_mode"] == "WARPED"
    assert matrix.grid.transform == Affine(1, 0, 40601746.5, 0, -1, 3554276.5)
    assert matrix.unchanged_pixel_count == 6
    assert matrix.nodata_pixel_count == 6
    assert {code: count for code, count in enumerate(matrix.transition_pixel_counts) if count} == {
        1: 2, 2: 5, 3: 2, 4: 7, 5: 3, 20: 1,
    }

    output_root = tmp_path / "artifacts"
    write_change_artifacts(
        before_classes_path=before[0], before_valid_mask_path=before[1],
        after_classes_path=after[0], after_valid_mask_path=after[1],
        result=matrix, storage_root=output_root, result_id="41",
    )
    with rasterio.open(output_root / "41" / "transition.tif") as dataset:
        np.testing.assert_array_equal(dataset.read(1), [
            [255, 2, 4, 255, 2, 255, 2, 4],
            [255, 4, 255, 20, 4, 2, 4, 255],
            [255, 5, 1, 3, 5, 3, 5, 1],
            [255, 255, 2, 4, 255, 4, 255, 255],
        ])


def test_transition_color_table_contains_only_directed_non_diagonal_codes():
    assert len(_TRANSITION_COLORS) == 30
    assert not ({0, 7, 14, 21, 28, 35} & _TRANSITION_COLORS.keys())


@pytest.mark.parametrize("missing_mask", [False, True], ids=["published", "missing-mask"])
def test_change_artifacts_bounds_gdal_cache_and_restores_caller(tmp_path, monkeypatch, missing_mask):
    valid = np.array([[1, 1]], dtype=np.uint8)
    before = _write(tmp_path / "before", np.array([[0, 1]], dtype=np.uint8), valid)
    after = _write(tmp_path / "after", np.array([[1, 1]], dtype=np.uint8), valid)
    matrix = compute_transition_matrix_m2(*before, *after)
    if missing_mask:
        after[1].unlink()

    observed_cache = []
    rasterio_open = rasterio.open

    def observe_open(path, mode="r", *args, **kwargs):
        if (missing_mask and Path(path) == after[1]) or (Path(path).name == "transition.tif" and mode == "w"):
            observed_cache.append(get_gdal_config("GDAL_CACHEMAX"))
        return rasterio_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(rasterio, "open", observe_open)
    caller_cache = 512 * 1024 * 1024
    expected_outcome = pytest.raises(rasterio.errors.RasterioIOError) if missing_mask else nullcontext()
    with rasterio.Env(GDAL_CACHEMAX=caller_cache):
        with expected_outcome:
            write_change_artifacts(
                before_classes_path=before[0],
                before_valid_mask_path=before[1],
                after_classes_path=after[0],
                after_valid_mask_path=after[1],
                result=matrix,
                storage_root=tmp_path / "artifacts",
                result_id=44,
            )
        assert get_gdal_config("GDAL_CACHEMAX") == caller_cache
    assert set(observed_cache) == {128 * 1024 * 1024}


def test_change_artifacts_failure_removes_temporary_directory(tmp_path):
    before = _write(
        tmp_path / "before",
        np.array([[0, 1]], dtype=np.uint8),
        np.array([[1, 1]], dtype=np.uint8),
    )
    after = _write(
        tmp_path / "after",
        np.array([[1, 1]], dtype=np.uint8),
        np.array([[1, 1]], dtype=np.uint8),
    )
    matrix = compute_transition_matrix_m2(*before, *after)
    after[1].unlink()
    with np.testing.assert_raises(rasterio.errors.RasterioIOError):
        write_change_artifacts(
            before_classes_path=before[0],
            before_valid_mask_path=before[1],
            after_classes_path=after[0],
            after_valid_mask_path=after[1],
            result=matrix,
            storage_root=tmp_path / "artifacts",
            result_id="42",
        )
    assert not (tmp_path / "artifacts" / "42").exists()
    assert not list((tmp_path / "artifacts").glob(".42.*.tmp"))


def test_change_artifacts_failure_does_not_remove_a_competing_published_directory(tmp_path, monkeypatch):
    before = _write(
        tmp_path / "before",
        np.array([[0, 1]], dtype=np.uint8),
        np.array([[1, 1]], dtype=np.uint8),
    )
    after = _write(
        tmp_path / "after",
        np.array([[1, 1]], dtype=np.uint8),
        np.array([[1, 1]], dtype=np.uint8),
    )
    matrix = compute_transition_matrix_m2(*before, *after)
    final_directory = tmp_path / "artifacts" / "43"
    def competing_replace(path, target):
        final_directory.mkdir(parents=True)
        (final_directory / "winner").write_text("published", encoding="utf-8")
        raise FileExistsError("competing writer won")

    monkeypatch.setattr(Path, "replace", competing_replace)
    with np.testing.assert_raises(FileExistsError):
        write_change_artifacts(
            before_classes_path=before[0],
            before_valid_mask_path=before[1],
            after_classes_path=after[0],
            after_valid_mask_path=after[1],
            result=matrix,
            storage_root=tmp_path / "artifacts",
            result_id="43",
        )
    assert (final_directory / "winner").read_text(encoding="utf-8") == "published"
    assert not list((tmp_path / "artifacts").glob(".43.*.tmp"))


def test_result_details_expose_authenticated_artifact_urls():
    row = SimpleNamespace(
        id=41,
        request_id="90f0bdba-6b7e-4a45-a078-dce12340f6d2",
        artifact_metadata={
            "artifact_version": "change-artifacts-v1",
            "transition_geotiff": {
                "filename": "transition.tif",
                "media_type": "image/tiff",
            },
            "visualization_png": {
                "filename": "visualization.png",
                "media_type": "image/png",
            },
            "legend": {
                "filename": "legend.json",
                "media_type": "application/json",
            },
        },
    )
    artifacts = serialize_artifacts(row)
    assert artifacts["artifact_version"] == "change-artifacts-v1"
    assert artifacts["legend"]["url"].endswith("/artifacts/legend.json")
