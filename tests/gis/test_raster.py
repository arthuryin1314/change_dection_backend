import os
import subprocess
import sys

import numpy as np
from rasterio.transform import from_origin

from tests.support.rasters import write_raster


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
