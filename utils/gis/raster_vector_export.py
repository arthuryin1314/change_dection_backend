from collections.abc import Callable, Iterable, Iterator
from itertools import islice
from pathlib import Path
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile

import fiona
import numpy as np
import shapely
from affine import Affine
from pyproj import CRS, Transformer
from rasterio.features import shapes
from shapely.geometry import MultiPolygon, mapping, shape


VectorFormat = Literal["gpkg", "shp"]
_BATCH_SIZE = 512


def _transform_xy(matrix: Affine, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return (
        matrix.a * x + matrix.b * y + matrix.c,
        matrix.d * x + matrix.e * y + matrix.f,
    )


def raster_polygons(
    values, included, transform: Affine, crs: CRS, *, checkpoint: Callable[[], None] | None = None,
) -> Iterator[tuple[int, dict, float]]:
    """Yield one polygon feature per four-connected region of equal values."""
    geodetic = crs.geodetic_crs
    if geodetic is None or not geodetic.is_geographic:
        raise ValueError("CRS 缺少地理坐标参考")
    to_lon_lat = Transformer.from_crs(crs, geodetic, always_xy=True)
    geod = geodetic.get_geod()
    inverse = ~transform
    lon_axis, lat_axis = sorted(geodetic.axis_info[:2], key=lambda axis: axis.direction not in {"east", "west"})

    def measure_areas(polygons: np.ndarray) -> np.ndarray:
        parts, owners = shapely.get_parts(polygons, return_index=True)
        rings, part_ids = shapely.get_rings(parts, return_index=True)
        # Restore collinear pixel corners only for measurement. Transform the whole batch together.
        pixels = shapely.transform(rings, lambda x, y: _transform_xy(inverse, x, y), interleaved=False)
        dense = shapely.segmentize(shapely.set_precision(pixels, 1, mode="pointwise"), 1)
        columns, rows = shapely.get_coordinates(dense).T
        x, y = _transform_xy(transform, columns, rows)
        lon, lat = to_lon_lat.transform(x, y, errcheck=True)
        lon *= lon_axis.unit_conversion_factor
        lat *= lat_axis.unit_conversion_factor
        offsets = np.cumsum(shapely.get_num_coordinates(dense))
        areas = np.empty(len(rings))
        start = 0
        for i, end in enumerate(offsets):
            areas[i] = abs(geod.polygon_area_perimeter(lon[start:end], lat[start:end], radians=True)[0])
            start = end

        # get_rings returns the exterior first for each part, then its holes.
        holes = np.zeros(len(rings), dtype=bool)
        holes[1:] = part_ids[1:] == part_ids[:-1]
        hole_areas = np.bincount(part_ids[holes], weights=areas[holes], minlength=len(parts))
        return np.bincount(owners, weights=areas[~holes] - hole_areas, minlength=len(polygons))

    regions = shapes(values, mask=included, connectivity=4, transform=transform)
    while True:
        if checkpoint is not None:
            checkpoint()
        batch = list(islice(regions, _BATCH_SIZE))
        if not batch:
            break
        polygons = np.array([shape(geometry) for geometry, _ in batch])
        invalid = ~shapely.is_valid(polygons)
        if invalid.any():
            polygons[invalid] = shapely.make_valid(polygons[invalid], method="structure", keep_collapsed=False)
        areas = measure_areas(polygons)
        if not np.isfinite(areas).all() or (areas <= 0).any():
            raise ValueError("图斑面积必须为有限正数")
        for i, (geometry, value) in enumerate(batch):
            # Reuse Rasterio's polygon coordinates unless repair changed the geometry.
            if invalid[i]:
                output = mapping(MultiPolygon(shapely.get_parts(polygons[i])))
            else:
                output = {"type": "MultiPolygon", "coordinates": [geometry["coordinates"]]}
            yield int(value), output, float(areas[i])


def write_vector_file(
    directory: Path,
    name: str,
    file_format: VectorFormat,
    crs: CRS,
    fields: dict[str, str],
    features: Iterable[tuple[dict, dict[str, str | int | float]]],
) -> Path:
    driver, geometry_type = ("GPKG", "MultiPolygon") if file_format == "gpkg" else ("ESRI Shapefile", "Polygon")
    vector_path = directory / f"{name}.{file_format}"
    with fiona.open(
        vector_path, "w", driver=driver, crs_wkt=crs.to_wkt(), encoding="UTF-8",
        schema={"geometry": geometry_type, "properties": fields},
    ) as layer:
        layer.writerecords(
            {"type": "Feature", "geometry": geometry, "properties": attributes}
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
