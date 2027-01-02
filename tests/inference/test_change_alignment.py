import hashlib
import json
from pathlib import Path
import sys

from affine import Affine
import numpy as np
import pytest
import rasterio
from rasterio.enums import ColorInterp
from rasterio.errors import NodataShadowWarning
from rasterio.transform import from_origin

from model_worker.runtime import DockerRuntime
from rs_runner import SameGridRequiredError, run
from rs_runner.alignment import AlignmentValidationError, NoCommonValidPixelsError, NoSpatialOverlapError
from schemas.model.manifest import ModelManifest
from tests.fixtures.pair_alignment import align_pair
from tests.support.model_package_fixtures import change_manifest, package_bytes
from tests.support.rasters import ComparePair, write_raster


def test_aligned_result_preserves_first_grid_known_feature_and_nodata_holes(tmp_path):
    manifest = ModelManifest.model_validate(change_manifest(alignment="first-grid-nearest/v1"))
    first = np.full((3, 4, 6), 10, dtype=np.uint8)
    second = np.full((3, 2, 3), 10, dtype=np.uint8)
    first[1, 1, 3] = 255  # A hole in just one of the selected bands.
    second[:, 0, 1] = 40  # Known feature lies at easting [500004, 500006).
    second[1, 1, 0] = 255  # After resampling, the selected-band hole covers four first-grid cells.
    paths = [
        write_raster(tmp_path / "first.tif", first, transform=from_origin(500000, 3200000, 1, 1)),
        write_raster(tmp_path / "second.tif", second, transform=from_origin(500002, 3200000, 2, 2)),
    ]
    output = tmp_path / "result.tif"
    result = run(manifest, paths, output, ComparePair())

    expected = [
        [255, 255, 0, 0, 1, 1],
        [255, 255, 0, 255, 1, 1],
        [255, 255, 255, 255, 0, 0],
        [255, 255, 255, 255, 0, 0],
    ]
    with rasterio.open(output) as saved:
        assert (saved.crs.to_epsg(), saved.transform, saved.res, saved.shape) == (
            4528, from_origin(500000, 3200000, 1, 1), (1, 1), (4, 6))
        assert saved.xy(0, 4) == (500004.5, 3199999.5)
        assert saved.nodata == 255
        np.testing.assert_array_equal(saved.read(1), expected)
        np.testing.assert_array_equal(saved.read_masks(1) > 0, np.array(expected) != 255)
    assert result.valid_pixels == 11


def test_aligned_result_accepts_gdal_rewrite_of_original_cgcs2000_metadata(tmp_path):
    manifest = ModelManifest.model_validate(change_manifest(alignment="first-grid-nearest/v1"))
    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    inputs = [fixtures / f"cgcs2000-zone40-{period}.tif" for period in ("2024", "2025")]
    output = tmp_path / "result.tif"
    result = run(manifest, inputs, output, ComparePair())

    expected = np.full((7, 9), 255, dtype=np.uint8)
    expected[:5, :8] = 0
    expected[1, 2] = 255
    with rasterio.open(inputs[0]) as source, rasterio.open(output) as saved:
        assert (saved.transform, saved.shape, saved.res, saved.nodata) == (source.transform, (7, 9), (1, 1), 255)
        assert saved.crs.to_epsg() == 4528
        np.testing.assert_array_equal(saved.read(1), expected)
    assert result.valid_pixels == 39
    report = DockerRuntime._check_output(manifest, inputs, output, business=True)
    assert report["histogram"] == {"0": 39, "255": 24}


def test_legacy_binary_model_accepts_equivalent_cgcs2000_and_rejects_a_shifted_grid(tmp_path):
    manifest = ModelManifest.model_validate(change_manifest(version="1.0.0"))
    before = Path(__file__).resolve().parents[1] / "fixtures" / "cgcs2000-zone40-2024.tif"
    after = tmp_path / "after.tif"
    result = tmp_path / "result.tif"

    with rasterio.open(before) as source:
        grid = source.transform
        bands = source.read()
        bands[0, 0, 0] += 1
        write_raster(after, bands, transform=grid, nodata=source.nodata)

    run(manifest, [before, after], result, ComparePair())
    with rasterio.open(result) as saved:
        assert (saved.crs.to_epsg(), saved.transform, saved.shape, saved.nodata) == (
            4528, grid, (7, 9), 255,
        )
        expected = np.zeros((7, 9), dtype=np.uint8)
        expected[0, 0] = 1
        expected[1, 2] = 255
        np.testing.assert_array_equal(saved.read(1), expected)
    report = DockerRuntime._check_output(manifest, [before, after], result, business=True)
    assert report["histogram"] == {"0": 61, "1": 1, "255": 1}

    with rasterio.open(after, "r+") as shifted:
        shifted.transform = grid * Affine.translation(1, 0)
    rejected = tmp_path / "rejected.tif"
    with pytest.raises(SameGridRequiredError, match="网格必须一致"):
        run(manifest, [before, after], rejected, ComparePair())
    assert not rejected.exists()


@pytest.mark.parametrize("crs", [
    "+proj=tmerc +lat_0=0 +lon_0=120 +k=1 +x_0=40500000 +y_0=0 +datum=NAD83 +units=m +type=crs",
    "+proj=tmerc +lat_0=0 +lon_0=120.0001 +k=1 +x_0=40500000 +y_0=0 +ellps=GRS80 +units=m +type=crs",
])
def test_alignment_rejects_different_crs_on_the_same_affine_grid(tmp_path, crs):
    manifest = ModelManifest.model_validate(change_manifest(alignment="first-grid-nearest/v1"))
    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    inputs = [fixtures / f"cgcs2000-zone40-{period}.tif" for period in ("2024", "2025")]

    class ChangedCRS(ComparePair):
        def align_pair(self, paths, outputs, bands):
            align_pair(paths, outputs, bands)
            with rasterio.open(outputs[0], "r+") as dataset:
                dataset.crs = crs

        def load(self):
            pytest.fail("不同的 CRS 必须在加载模型前失败")

    output = tmp_path / "result.tif"
    with pytest.raises(AlignmentValidationError, match="CRS") as failure:
        run(manifest, inputs, output, ChangedCRS())
    assert failure.value.source == "before"
    assert failure.value.checks == ("crs",)
    assert not output.exists()


def test_aligned_rgba_preserves_valid_rgb_when_nodata_shadows_alpha(tmp_path):
    manifest = ModelManifest.model_validate(change_manifest(alignment="first-grid-nearest/v1"))
    before = write_raster(tmp_path / "before.tif", np.full((3, 4, 4), 8, dtype=np.uint8),
                          transform=from_origin(500000, 3200000, 1, 1))
    rgba = np.full((4, 2, 2), 9, dtype=np.uint8)
    rgba[0, 0, 0] = 0
    rgba[3] = [[255, 0], [255, 255]]
    after = write_raster(tmp_path / "after.tif", rgba, nodata=0,
                         transform=from_origin(500000, 3200000, 2, 2))
    with rasterio.open(after, "r+") as dataset:
        dataset.colorinterp = (ColorInterp.red, ColorInterp.green, ColorInterp.blue, ColorInterp.alpha)

    output = tmp_path / "result.tif"
    with pytest.warns(NodataShadowWarning):
        run(manifest, [before, after], output, ComparePair())
    with rasterio.open(output) as saved:
        np.testing.assert_array_equal(saved.read(1), [[255, 255, 1, 1], [255, 255, 1, 1], [1, 1, 1, 1], [1, 1, 1, 1]])


@pytest.mark.parametrize(("case", "failure", "message", "diagnostic"), [
    ("disjoint", NoSpatialOverlapError, "两张影像没有重叠区域", None),
    ("empty", NoCommonValidPixelsError, "没有共同有效像素", None),
    ("shifted", AlignmentValidationError, "仿射变换", ("before", ("transform",))),
    ("wrong_shape", AlignmentValidationError, "行列数", ("after", ("shape",))),
    ("mask_hole_filled", AlignmentValidationError, "共同有效范围不一致", ("after", ("mask_expanded",))),
])
def test_alignment_failures_stop_before_model_loading(tmp_path, case, failure, message, diagnostic):
    manifest = ModelManifest.model_validate(change_manifest(alignment="first-grid-nearest/v1"))
    first = np.full((3, 4, 6), 10, dtype=np.uint8)
    second = np.full((3, 2, 3), 10, dtype=np.uint8)
    x = 500020 if case == "disjoint" else 500002
    if case == "empty":
        # Both images have valid pixels inside the overlapping bounds, but in disjoint rows.
        first[:, 2:, 2:] = 255
        second[:, 0, :] = 255
    elif case == "mask_hole_filled":
        second[:, 1, 1] = 255
    paths = [
        write_raster(tmp_path / "first.tif", first, transform=from_origin(500000, 3200000, 1, 1)),
        write_raster(tmp_path / "second.tif", second, transform=from_origin(x, 3200000, 2, 2)),
    ]

    class NoInference:
        def align_pair(self, inputs, outputs, bands):
            align_pair(inputs, outputs, bands)
            if case == "shifted":
                # The outputs agree with each other but moved relative to the originals.
                for path in outputs:
                    with rasterio.open(path, "r+") as dataset:
                        dataset.transform = from_origin(500001, 3200000, 1, 1)
            if case == "wrong_shape":
                with rasterio.open(outputs[1]) as dataset:
                    profile, cropped = dataset.profile.copy(), dataset.read()[:, :, :-1]
                profile["width"] -= 1
                with rasterio.open(outputs[1], "w", **profile) as dataset:
                    dataset.write(cropped)
            if case == "mask_hole_filled":
                with rasterio.open(outputs[1], "r+") as dataset:
                    validity = dataset.read_masks(1)
                    validity[2:4, 4:6] = 255
                    dataset.write_mask(validity)

        def load(self):
            pytest.fail("input and alignment rejection must occur before loading weights")

        def predict(self, *_):
            pytest.fail("input and alignment rejection must occur before prediction")

    output = tmp_path / "result.tif"
    with pytest.raises(failure, match=message) as error:
        run(manifest, paths, output, NoInference())
    if diagnostic is not None:
        assert (error.value.source, error.value.checks) == diagnostic
    assert not output.exists()
    assert not list(tmp_path.glob(".alignment-*"))


@pytest.mark.parametrize("pixels", [(0, 255, 1), (0, 0, 1)])
def test_release_cli_saves_verified_result_after_workspace_cleanup(tmp_path, capsys, monkeypatch, pixels):
    from scripts import verify_model_release as release
    from services.model.packages import parse_model_package

    archive = tmp_path / "model.zip"
    archive.write_bytes(package_bytes(change_manifest(alignment="first-grid-nearest/v1")))
    with archive.open("rb") as stream, parse_model_package(stream) as package:
        package_hash = package.package_sha256
        dependency_hash = package.dependency_sha256
        weight_hash = next(asset.sha256 for asset in package.assets if asset.kind == "weight")

    before = write_raster(tmp_path / "before.tif", np.ones((3, 1, 3), dtype=np.uint8))
    after = write_raster(tmp_path / "after.tif", np.ones((3, 1, 3), dtype=np.uint8))
    result = tmp_path / "result.tif"

    class ContainerTransport:
        def __init__(self, _):
            pass

        def prepare(self, *_):
            return "test-image", ""

        def validate(self, manifest, image, workspace, name, *, source_paths):
            assert source_paths == [before, after]
            output = workspace / "output"
            output.mkdir()
            write_raster(output / "mask.tif", np.array([[pixels]], dtype=np.uint8))
            histogram = {str(value): pixels.count(value) for value in set(pixels)}
            return {"valid_pixels": len(pixels) - pixels.count(255), "histogram": histogram}, ""

        def cleanup(self, _):
            pass

    monkeypatch.setattr(release, "DockerRuntime", ContainerTransport)
    monkeypatch.setattr(sys, "argv", [
        "verify_model_release", str(archive), "--profiles", "model_worker/runtime-profiles.example.json",
        "--zip-sha256", hashlib.sha256(archive.read_bytes()).hexdigest(), "--package-sha256", package_hash,
        "--dependency-sha256", dependency_hash, "--weight-sha256", weight_hash,
        "--inputs", str(before), str(after), "--result", str(result),
    ])
    assert release.main() == 0
    assert json.loads(capsys.readouterr().out)["result"] == str(result)
    with rasterio.open(result) as saved:
        np.testing.assert_array_equal(saved.read(1), [pixels])

    # A preexisting companion could shadow the georeferencing or NoData mask.
    companion = result.with_name("result.tif.msk")
    companion.write_bytes(b"existing mask")
    original = result.read_bytes()
    assert release.main() == 1
    assert "请指定新的结果文件名" in capsys.readouterr().err
    assert result.read_bytes() == original
