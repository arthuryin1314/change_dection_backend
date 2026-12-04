from collections.abc import Iterable, Iterator
from math import isfinite
from pathlib import Path
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile

import fiona
import numpy as np
from affine import Affine
from pyproj import CRS, Transformer
from rasterio.features import shapes
from shapely import get_parts, make_valid, segmentize, set_precision
from shapely.affinity import affine_transform
from shapely.geometry import MultiPolygon, mapping, shape


VectorFormat = Literal["gpkg", "shp"]


def raster_polygons(
    values, included, transform: Affine, crs: CRS,
) -> Iterator[tuple[int, MultiPolygon, float]]:
    """Yield one polygon feature per four-connected region of equal values."""
    geodetic = crs.geodetic_crs
    if geodetic is None or not geodetic.is_geographic:
        raise ValueError("CRS 缺少地理坐标参考")
    to_lon_lat = Transformer.from_crs(crs, geodetic, always_xy=True)
    geod = geodetic.get_geod()
    affine = [transform.a, transform.b, transform.d, transform.e, transform.c, transform.f]
    inverse = ~transform
    inverse_affine = [inverse.a, inverse.b, inverse.d, inverse.e, inverse.c, inverse.f]
    lon_axis, lat_axis = sorted(geodetic.axis_info[:2], key=lambda axis: axis.direction not in {"east", "west"})

    def ring_area(ring) -> float:
        x, y = ring.xy
        lon, lat = to_lon_lat.transform(x, y, errcheck=True)
        return abs(geod.polygon_area_perimeter(
            np.asarray(lon) * lon_axis.unit_conversion_factor,
            np.asarray(lat) * lat_axis.unit_conversion_factor,
            radians=True,
        )[0])

    for geometry, value in shapes(values, mask=included, connectivity=4, transform=transform):
        polygon = shape(geometry)
        if not polygon.is_valid:
            polygon = make_valid(polygon, method="structure", keep_collapsed=False)
        parts = get_parts(polygon)
        area_m2 = 0.0
        for part in parts:
            # GDAL merges collinear edges. Restore their pixel corners for area measurement only.
            pixels = set_precision(affine_transform(part, inverse_affine), 1, mode="pointwise")
            dense = affine_transform(segmentize(pixels, 1), affine)
            area_m2 += ring_area(dense.exterior) - sum(ring_area(hole) for hole in dense.interiors)
        if not isfinite(area_m2) or area_m2 <= 0:
            raise ValueError("图斑面积必须为有限正数")
        yield int(value), MultiPolygon(parts), area_m2


def write_vector_file(
    directory: Path,
    name: str,
    file_format: VectorFormat,
    crs: CRS,
    fields: dict[str, str],
    features: Iterable[tuple[MultiPolygon, dict[str, str | int | float]]],
) -> Path:
    driver, geometry_type = ("GPKG", "MultiPolygon") if file_format == "gpkg" else ("ESRI Shapefile", "Polygon")
    vector_path = directory / f"{name}.{file_format}"
    with fiona.open(
        vector_path, "w", driver=driver, crs_wkt=crs.to_wkt(), encoding="UTF-8",
        schema={"geometry": geometry_type, "properties": fields},
    ) as layer:
        layer.writerecords(
            {"type": "Feature", "geometry": mapping(geometry), "properties": attributes}
            for geometry, attributes in features
        )
    if file_format == "gpkg":
        return vector_path

    archive_path = directory / f"{name}.zip"
    with ZipFile(archive_path, "w", ZIP_DEFLATED) as archive:
        for extension in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
            path = vector_path.with_suffix(extension)
            archive.write(path, path.name)
    return archive_path
