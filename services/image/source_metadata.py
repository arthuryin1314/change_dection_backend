import re
from dataclasses import dataclass
from datetime import date
from math import hypot, isfinite
from pathlib import Path

from pyproj import CRS as PyprojCRS
from pyproj.exceptions import CRSError as PyprojCRSError
from rasterio.crs import CRS
from rasterio.io import DatasetReader

from utils.gis.raster import get_raster_bbox_wgs84, open_internal_geotiff


_TIME = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
_ISO_CAPTURE_DATE = re.compile(
    rf"([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})(?:[T ]{_TIME}(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?"
)
_EXIF_CAPTURE_DATE = re.compile(rf"([0-9]{{4}}:[0-9]{{2}}:[0-9]{{2}}) {_TIME}")


@dataclass(frozen=True)
class ImageSource:
    bbox: list[float]
    source_metadata: dict[str, str | float | None]


def read_image_source(path: Path | str) -> ImageSource:
    with open_internal_geotiff(path) as dataset:
        bbox = get_raster_bbox_wgs84(dataset)
        x_unit, metres_per_unit = _horizontal_unit(dataset.crs)
        grid = dataset.transform
        resolution_x = hypot(grid.a, grid.d)
        resolution_y = hypot(grid.b, grid.e)
        capture_date, date_source = _capture_date(dataset)
    return ImageSource(bbox, {
        "resolution_x": resolution_x if isfinite(resolution_x) else None,
        "resolution_y": resolution_y if isfinite(resolution_y) else None,
        "resolution_unit": x_unit,
        "resolution_meters_per_unit": metres_per_unit,
        "resolution_source": "geotiff_affine",
        "capture_date": capture_date,
        "capture_date_source": date_source,
    })


def _horizontal_unit(crs: CRS) -> tuple[str | None, float | None]:
    try:
        axes = PyprojCRS.from_wkt(crs.to_wkt()).axis_info[:2]
    except PyprojCRSError:
        # A CRS readable by GDAL can still lack interpretable unit metadata in PROJ.
        return None, None
    if len(axes) < 2 or axes[0].unit_name != axes[1].unit_name:
        return None, None

    unit = axes[0].unit_name or None
    factor = axes[0].unit_conversion_factor
    if crs.is_projected and factor is not None and isfinite(factor) and 0 < factor == axes[1].unit_conversion_factor:
        return unit, factor
    return unit, None


def _capture_date(dataset: DatasetReader) -> tuple[str | None, str | None]:
    tags = dataset.tags()
    exif = dataset.tags(ns="EXIF")
    candidates: list[tuple[str, str]] = []
    for tag, value, pattern in (
        ("ACQUISITION_DATE", tags.get("ACQUISITION_DATE"), _ISO_CAPTURE_DATE),
        ("ACQUISITION_DATETIME", tags.get("ACQUISITION_DATETIME"), _ISO_CAPTURE_DATE),
        ("EXIF_DateTimeOriginal", tags.get("EXIF_DateTimeOriginal"), _EXIF_CAPTURE_DATE),
        ("EXIF DateTimeOriginal", exif.get("EXIF_DateTimeOriginal"), _EXIF_CAPTURE_DATE),
    ):
        match = pattern.fullmatch(value.strip()) if value else None
        if match is not None:
            try:
                candidate = date.fromisoformat(match[1].replace(":", "-")).isoformat()
            except ValueError:
                continue
            candidates.append((candidate, tag))

    if candidates and all(value == candidates[0][0] for value, _ in candidates):
        return candidates[0]
    return None, None
