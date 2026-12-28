import os
import subprocess
import sys

import numpy as np
import pytest
from rasterio.errors import NotGeoreferencedWarning
from rasterio.rpc import RPC
from rasterio.transform import Affine, from_origin

from tests.support.rasters import write_raster
from utils.gis.raster import InvalidRasterGeoreferenceError, get_tif_bbox_wgs84


def test_rejects_a_tiff_with_a_crs_but_no_pixel_location(tmp_path):
    with pytest.warns(NotGeoreferencedWarning):
        raster = write_raster(
            tmp_path / "unlocated.tif", np.zeros((1, 2, 2), dtype=np.uint8),
            crs="EPSG:4326", transform=None,
        )

    with pytest.raises(InvalidRasterGeoreferenceError, match="缺少像素定位信息"):
        get_tif_bbox_wgs84(raster)


def test_a_world_file_cannot_supply_a_tiffs_pixel_location(tmp_path):
    with pytest.warns(NotGeoreferencedWarning):
        raster = write_raster(
            tmp_path / "image.tif", np.zeros((1, 2, 2), dtype=np.uint8),
            crs="EPSG:4326", transform=None,
        )
    raster.with_suffix(".tfw").write_text("0.5\n0\n0\n-0.5\n120.25\n30.75\n", encoding="ascii")

    with pytest.raises(InvalidRasterGeoreferenceError, match="缺少像素定位信息"):
        get_tif_bbox_wgs84(raster)


def test_rpc_metadata_cannot_supply_an_affine_grid(tmp_path):
    denominator = [1.0] + [0.0] * 19
    latitude = [0.0, 0.0, 1.0] + [0.0] * 17
    longitude = [0.0, 1.0] + [0.0] * 18
    rpc = RPC(
        height_off=0, height_scale=1, lat_off=31, lat_scale=0.1, long_off=120, long_scale=0.1,
        line_off=0, line_scale=1, line_num_coeff=latitude, line_den_coeff=denominator,
        samp_off=0, samp_scale=1, samp_num_coeff=longitude, samp_den_coeff=denominator,
    )
    raster = write_raster(
        tmp_path / "rpc.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs="EPSG:4326", transform=None, rpcs=rpc,
    )

    with pytest.raises(InvalidRasterGeoreferenceError, match="缺少像素定位信息"):
        get_tif_bbox_wgs84(raster)


@pytest.mark.parametrize("transform", [
    Affine(1, 1, 120, 1, 1, 30),
    from_origin(float("nan"), 31, 0.5, 0.5),
])
def test_rejects_a_tiff_with_an_invalid_pixel_transform(tmp_path, transform):
    raster = write_raster(
        tmp_path / "invalid.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs="EPSG:4326", transform=transform,
    )

    with pytest.raises(InvalidRasterGeoreferenceError, match="像素定位变换无效"):
        get_tif_bbox_wgs84(raster)


@pytest.mark.parametrize("west,north", [(120, 100), (500, 31)])
def test_rejects_a_tiff_with_an_invalid_geographic_range(tmp_path, west, north):
    raster = write_raster(
        tmp_path / "outside.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs="EPSG:4326", transform=from_origin(west, north, 0.5, 0.5),
    )

    with pytest.raises(InvalidRasterGeoreferenceError, match="空间范围无效"):
        get_tif_bbox_wgs84(raster)


def test_rejects_a_tiff_whose_crs_cannot_be_used_to_locate_it(tmp_path):
    raster = write_raster(
        tmp_path / "local.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs='LOCAL_CS["Site grid", LOCAL_DATUM["Site datum",0],UNIT["metre",1]]',
    )

    with pytest.raises(InvalidRasterGeoreferenceError, match="空间范围无法转换"):
        get_tif_bbox_wgs84(raster)


@pytest.mark.parametrize("crs,transform,expected", [
    pytest.param(
        "EPSG:4326", Affine.identity(), [0.0, 0.0, 2.0, 2.0],
        marks=pytest.mark.filterwarnings("ignore:The given matrix is equal to Affine.identity"),
    ),
    ("EPSG:4326", from_origin(120, 31, 0.0000001, 0.0000001), [120, 30.9999998, 120.0000002, 31]),
    ("EPSG:3857", from_origin(0, 0, 55659.74539663678, 55662.57143319255), [0.0, -1.0, 1.0, 0.0]),
])
def test_reads_bbox_from_a_valid_tiffs_own_coordinates(tmp_path, crs, transform, expected):
    raster = write_raster(
        tmp_path / "located.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs=crs, transform=transform,
    )

    assert get_tif_bbox_wgs84(raster) == pytest.approx(expected, rel=0, abs=1e-12)


def test_reads_split_geotiff_bbox_without_geoserver_configuration(tmp_path):
    raster = write_raster(
        tmp_path / "image.tif", np.zeros((1, 2, 2), dtype=np.uint8),
        crs="EPSG:4326", transform=from_origin(120.0, 31.0, 0.5, 0.5),
    ).read_bytes()
    # Split the TIFF header as well as its payload across the input files.
    chunks = [tmp_path / "0.part", tmp_path / "1.part"]
    chunks[0].write_bytes(raster[:6])
    chunks[1].write_bytes(raster[6:])
    locations = {key: value for key, value in os.environ.items() if not key.startswith("GEOSERVER_")}

    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", """
import sys
from pathlib import Path
from utils.gis.raster import get_tif_bbox_wgs84, virtual_tif_from_chunks

with virtual_tif_from_chunks([Path(path) for path in sys.argv[1:]]) as source:
    assert get_tif_bbox_wgs84(source) == [120.0, 30.0, 121.0, 31.0]
""", *map(str, chunks)],
        env=locations,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert {path.name for path in tmp_path.iterdir()} == {"image.tif", "0.part", "1.part"}
