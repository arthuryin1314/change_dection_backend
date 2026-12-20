"""Runner/Worker spatial contract with original CGCS2000 GeoKeys.

The two 1.4 KiB TIFF fixtures retain only spatial GeoKeys/affine metadata from
the reported 2024/2025 sources. Their 9x7 pixels are synthetic (62 valid, one
nodata); no original imagery or local upload path is required by these tests.
"""
from pathlib import Path

import numpy as np
import pytest
import rasterio
from affine import Affine

from model_worker.runtime import DockerRuntime, RuntimeFailure
from rs_runner import run
from schemas.model.manifest import ModelManifest
from tests.support.model_package_fixtures import valid_manifest


class Probabilities:
    def load(self):
        pass

    def predict(self, batch):
        result = np.zeros((len(batch), 6, batch.shape[2], batch.shape[3]), dtype=np.float32)
        result[:, 1] = 1
        return result


@pytest.fixture(params=["2024", "2025"])
def runner_output(tmp_path, request):
    source = Path(__file__).resolve().parents[1] / "fixtures" / f"cgcs2000-zone40-{request.param}.tif"
    manifest = ModelManifest.model_validate(valid_manifest(tile_size=32, overlap=8, size_divisor=16))
    output = tmp_path / "mask.tif"
    run(manifest, [source], output, Probabilities())
    return manifest, source, output


def test_worker_accepts_runner_geotiff_roundtrip_of_real_cgcs2000_metadata(runner_output):
    manifest, source, output = runner_output
    report = DockerRuntime._check_output(manifest, [source], output, business=True)
    assert report["valid_pixels"] == 62
    assert report["histogram"] == {"1": 62, "255": 1}
    with rasterio.open(source) as before, rasterio.open(output) as after:
        assert before.transform == after.transform


@pytest.mark.parametrize("mutation", ["projection", "units", "datum", "datum-same-ellipsoid", "missing-crs", "transform", "shape", "nodata", "dtype", "count"])
def test_worker_still_rejects_real_spatial_or_output_contract_changes(runner_output, tmp_path, mutation):
    manifest, source, output = runner_output
    with rasterio.open(output) as dataset:
        profile, data = dataset.profile.copy(), dataset.read(1)
    if mutation == "projection":
        profile["crs"] = "EPSG:32651"
    elif mutation == "units":
        profile["crs"] = "+proj=tmerc +lat_0=0 +lon_0=120 +k=1 +x_0=40500000 +y_0=0 +ellps=GRS80 +units=ft +type=crs"
    elif mutation == "datum":
        profile["crs"] = "+proj=tmerc +lat_0=0 +lon_0=120 +k=1 +x_0=40500000 +y_0=0 +datum=WGS84 +units=m +type=crs"
    elif mutation == "datum-same-ellipsoid":
        profile["crs"] = "+proj=tmerc +lat_0=0 +lon_0=120 +k=1 +x_0=40500000 +y_0=0 +datum=NAD83 +units=m +type=crs"
    elif mutation == "missing-crs":
        profile["crs"] = None
    elif mutation == "transform":
        profile["transform"] = Affine.translation(.001, 0) * profile["transform"]
    elif mutation == "shape":
        profile["width"] -= 1
    elif mutation == "nodata":
        profile["nodata"] = 0
    elif mutation == "dtype":
        profile["dtype"] = "uint16"
    else:
        profile["count"] = 2
    changed = tmp_path / "changed.tif"
    with rasterio.open(changed, "w", **profile) as dataset:
        dataset.write(data, 1)
    with pytest.raises(RuntimeFailure) as error:
        DockerRuntime._check_output(manifest, [source], changed, business=True)
    assert error.value.code == "SPATIAL_METADATA_MISMATCH"


@pytest.mark.parametrize("problem", ["unknown-accuracy", "nan", "infinity"])
def test_worker_rejects_uncertain_or_nonfinite_projection_library_results(runner_output, monkeypatch, problem):
    from utils.gis import classification_storage
    manifest, source, output = runner_output

    class Projection:
        accuracy = -1 if problem == "unknown-accuracy" else 0

        def transform(self, x, y):
            return (x, y) if problem == "unknown-accuracy" else (float("nan") if problem == "nan" else float("inf"), y)

    monkeypatch.setattr(classification_storage.Transformer, "from_crs", lambda *args, **kwargs: Projection())
    with pytest.raises(RuntimeFailure) as error:
        DockerRuntime._check_output(manifest, [source], output, business=True)
    assert error.value.code == "SPATIAL_METADATA_MISMATCH"


@pytest.mark.parametrize("source_epsg,output_epsg", [(4258, 4326), (4326, 4258)])
def test_worker_rejects_approximate_noop_between_distinct_datums(tmp_path, source_epsg, output_epsg):
    manifest = ModelManifest.model_validate(valid_manifest())
    source, output = tmp_path / "source.tif", tmp_path / "mask.tif"
    profile = dict(driver="GTiff", width=9, height=7, count=3, dtype="uint8", nodata=0,
                   crs=f"EPSG:{source_epsg}", transform=Affine(.000005, 0, 10, 0, -.000005, 50))
    with rasterio.open(source, "w", **profile) as dataset:
        dataset.write(np.full((3, 7, 9), 5, dtype=np.uint8))
    profile.update(count=1, nodata=255, crs=f"EPSG:{output_epsg}")
    with rasterio.open(output, "w", **profile) as dataset:
        dataset.write(np.ones((7, 9), dtype=np.uint8), 1)
    with pytest.raises(RuntimeFailure) as error:
        DockerRuntime._check_output(manifest, [source], output, business=True)
    assert error.value.code == "SPATIAL_METADATA_MISMATCH"
