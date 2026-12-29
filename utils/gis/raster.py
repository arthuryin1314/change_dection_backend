import warnings
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from math import isfinite
from pathlib import Path
from threading import Lock

import rasterio
from rasterio._err import CPLE_BaseError
from rasterio.crs import CRS
from rasterio.errors import CRSError, NotGeoreferencedWarning
from rasterio.io import DatasetReader, MemoryFile
from rasterio.transform import Affine
from rasterio.warp import transform_bounds


_identity_transform_read_lock = Lock()


class MissingRasterCrsError(ValueError):
    pass


class InvalidRasterGeoreferenceError(ValueError):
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


def open_internal_geotiff(tif_path: Path | str) -> DatasetReader:
    return rasterio.open(str(tif_path), driver="GTiff", GEOREF_SOURCES="INTERNAL")


def get_tif_bbox_wgs84(tif_path: Path | str) -> list[float]:
    with open_internal_geotiff(tif_path) as dataset:
        return get_raster_bbox_wgs84(dataset)


def get_raster_bbox_wgs84(dataset: DatasetReader) -> list[float]:
    """核对空间信息并返回 WGS84 的 [minLon, minLat, maxLon, maxLat]。"""
    crs = dataset.crs
    if crs is None:
        raise MissingRasterCrsError(f"TIF 文件缺少坐标系信息: {dataset.name}")
    transform = dataset.transform
    if transform == Affine.identity():
        # GDAL falls back to identity when no affine grid is stored. RPCs and GCPs can mask the warning.
        with _identity_transform_read_lock:
            with warnings.catch_warnings(
                record=True, action="always", category=NotGeoreferencedWarning,
            ) as notes:
                dataset.read_transform()
        if dataset.rpcs is not None or dataset.gcps[0] or any(
            note.filename == __file__ and isinstance(note.message, NotGeoreferencedWarning) for note in notes
        ):
            raise InvalidRasterGeoreferenceError("影像缺少像素定位信息")
    bounds = dataset.bounds
    determinant = transform.determinant
    if determinant == 0 or not isfinite(determinant) or not all(map(isfinite, transform)):
        raise InvalidRasterGeoreferenceError("影像的像素定位变换无效")
    if not all(map(isfinite, bounds)):
        raise InvalidRasterGeoreferenceError("影像的空间范围无效")

    x1, y1, x2, y2 = bounds
    normalized_bounds = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
    try:
        wgs84_bounds = (
            normalized_bounds if crs.to_epsg() == 4326
            else transform_bounds(crs, CRS.from_epsg(4326), *normalized_bounds)
        )
    except (CPLE_BaseError, CRSError) as exc:
        raise InvalidRasterGeoreferenceError("影像的空间范围无法转换为经纬度") from exc

    west, south, east, north = wgs84_bounds
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise InvalidRasterGeoreferenceError("影像的空间范围无效")
    rounded = [round(coordinate, 6) for coordinate in wgs84_bounds]
    if rounded[0] < rounded[2] and rounded[1] < rounded[3]:
        return rounded
    return list(wgs84_bounds)
