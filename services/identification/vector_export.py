from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

import rasterio
from pyproj import CRS

from schemas.model.classification import CLASS_NAMES
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import RasterGrid, crs_matches_grid
from utils.gis.gdal_cache import bounded_gdal_cache
from utils.gis.raster_vector_export import VectorFormat, raster_polygons, write_vector_file


class MissingIdentificationRasterError(ValueError):
    pass


class InvalidIdentificationRasterError(ValueError):
    pass


def export_identification_vector(
    classes_path: Path, valid_mask_path: Path, directory: Path, file_format: VectorFormat,
) -> Path:
    # GDAL polygonization can hold the GIL. Spawn without inheriting the Web process's open GDAL state.
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as process:
        return process.submit(_export_identification_vector, classes_path, valid_mask_path, directory, file_format).result()


def _export_identification_vector(
    classes_path: Path, valid_mask_path: Path, directory: Path, file_format: VectorFormat,
) -> Path:
    with classification_raster_read_lock(classes_path, valid_mask_path), bounded_gdal_cache():
        if not classes_path.is_file() or not valid_mask_path.is_file():
            raise MissingIdentificationRasterError
        with rasterio.open(classes_path) as classes, rasterio.open(valid_mask_path) as valid:
            if classes.crs is None:
                raise InvalidIdentificationRasterError("识别结果缺少坐标系")
            grid = RasterGrid(classes.width, classes.height, classes.crs, classes.transform)
            if (
                classes.dtypes != ("uint8",) or valid.dtypes != ("uint8",)
                or classes.shape != valid.shape or not classes.transform.almost_equals(valid.transform)
                or not crs_matches_grid(valid.crs, grid)
            ):
                raise InvalidIdentificationRasterError("分类栅格与有效掩膜不匹配")
            crs = CRS.from_wkt(classes.crs.to_wkt())
            polygons = raster_polygons(rasterio.band(classes, 1), rasterio.band(valid, 1), classes.transform, crs)
            return write_vector_file(
                directory, "identification", file_format, crs,
                {"class_name": "str:80", "area_m2": "float"},
                ((polygon, {"class_name": CLASS_NAMES[class_id], "area_m2": area_m2})
                 for class_id, polygon, area_m2 in polygons),
            )
