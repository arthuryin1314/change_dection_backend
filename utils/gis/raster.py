import xml.etree.ElementTree as ET
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import rasterio
from rasterio.crs import CRS
from rasterio.io import MemoryFile
from rasterio.warp import transform_bounds


class MissingRasterCrsError(ValueError):
    pass


@contextmanager
def virtual_tif_from_chunks(chunk_paths: Sequence[Path]) -> Iterator[str]:
    """Expose the ordered files as one read-only GDAL raster without merging them on disk."""
    definition = ET.Element("VSISparseFile")
    offset = 0
    for path in chunk_paths:
        size = path.stat().st_size
        region = ET.SubElement(definition, "SubfileRegion")
        ET.SubElement(region, "Filename").text = str(path.absolute())
        ET.SubElement(region, "DestinationOffset").text = str(offset)
        ET.SubElement(region, "RegionLength").text = str(size)
        offset += size
    with MemoryFile(ET.tostring(definition, encoding="utf-8")) as configuration:
        yield f"/vsisparse/{configuration.name}"


def get_tif_bbox_wgs84(tif_path: Path | str) -> list[float]:
    """用 rasterio 读取 GeoTIFF 空间范围，返回 WGS84 的 [minLon, minLat, maxLon, maxLat]。"""
    with rasterio.open(str(tif_path)) as dataset:
        bounds = dataset.bounds
        crs = dataset.crs
        if crs is None:
            raise MissingRasterCrsError(f"TIF 文件缺少坐标系信息: {tif_path}")
        if crs.to_epsg() != 4326:
            bounds = transform_bounds(crs, CRS.from_epsg(4326), *bounds)
        return [round(coordinate, 6) for coordinate in bounds]
