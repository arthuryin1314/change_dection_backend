from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import rasterio
from pyproj import CRS
from sqlalchemy.ext.asyncio import AsyncSession

from crud.identification import results
from schemas.model.classification import CLASS_NAMES
from services.exports.sources import MissingSourceRaster, UnavailableSourceRaster, fingerprint
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import RasterGrid, crs_matches_grid
from utils.gis.gdal_cache import bounded_gdal_cache
from utils.gis.raster_vector_export import VectorFormat, raster_polygons, write_vector_file


class MissingIdentificationRasterError(ValueError):
    pass


class InvalidIdentificationRasterError(ValueError):
    pass


@dataclass(frozen=True)
class IdentificationVectorSource:
    fingerprint: str
    name: str | None
    classes: Path | None
    valid_mask: Path | None
    generation_block = None

    def generate(self, stage: Path, file_format: VectorFormat, *, checkpoint: Callable[[], None] | None = None) -> Path:
        if self.classes is None or self.valid_mask is None:
            raise MissingSourceRaster
        try:
            return _export_identification_vector(self.classes, self.valid_mask, stage, file_format, checkpoint=checkpoint)
        except MissingIdentificationRasterError as exc:
            raise MissingSourceRaster from exc
        except (InvalidIdentificationRasterError, rasterio.errors.RasterioError) as exc:
            raise UnavailableSourceRaster("地物识别结果栅格暂不可读，请检查原结果后重试。") from exc


async def get_vector_source(db: AsyncSession, user_id: int, result_id: str) -> IdentificationVectorSource | None:
    row = await results.get_succeeded_history_by_id(db, result_id, user_id)
    if row is None:
        return None
    image = (row.source_snapshot or {}).get("image") or {}
    return IdentificationVectorSource(
        fingerprint(row.identity_sha256, row.classes_path, row.valid_mask_path,
                    row.completed_at.isoformat() if row.completed_at is not None else None),
        image.get("name"),
        Path(row.classes_path) if row.classes_path is not None else None,
        Path(row.valid_mask_path) if row.valid_mask_path is not None else None,
    )


def _export_identification_vector(
    classes_path: Path, valid_mask_path: Path, directory: Path, file_format: VectorFormat, *,
    checkpoint: Callable[[], None] | None = None,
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
            polygons = raster_polygons(rasterio.band(classes, 1), rasterio.band(valid, 1), classes.transform, crs,
                                       checkpoint=checkpoint)
            return write_vector_file(
                directory, "identification", file_format, crs,
                {"class_name": "str:80", "area_m2": "float"},
                ((polygon, {"class_name": CLASS_NAMES[class_id], "area_m2": area_m2})
                 for class_id, polygon, area_m2 in polygons),
            )
