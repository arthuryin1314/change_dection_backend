from pathlib import Path

import rasterio
from pyproj import CRS

from utils.gis.raster_vector_export import VectorFormat, raster_polygons, write_vector_file


def export_binary_change_vector(
    raster_path: Path, directory: Path, file_format: VectorFormat,
) -> Path:
    with rasterio.open(raster_path) as raster:
        if raster.crs is None:
            raise ValueError("二值结果栅格缺少坐标系")
        crs = CRS.from_wkt(raster.crs.to_wkt())
        changed = raster.read(1) == 1
        changed &= raster.read_masks(1) != 0
        polygons = raster_polygons(rasterio.band(raster, 1), changed, raster.transform, crs)
        return write_vector_file(
            directory, "binary-change", file_format, crs,
            {"change_typ": "str:32", "area_m2": "float"},
            ((polygon, {"change_typ": "检测到变化", "area_m2": area_m2}) for _, polygon, area_m2 in polygons),
        )
