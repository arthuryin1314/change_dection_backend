import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

import rasterio
from pyproj import CRS
from sqlalchemy.ext.asyncio import AsyncSession

from crud.change import results
from services.change.artifact_access import (
    check_mapping_access,
    needs_legacy_artifact_verification,
    readable_artifact_path,
    verify_legacy_artifact_metadata,
)
from services.change.artifacts import (
    ARTIFACT_FILES,
    NODATA_VALUE,
    inspect_artifact_files,
    open_transition_raster,
    vector_source_artifact_metadata,
)
from services.change.errors import ChangeResultError
from services.exports.sources import MissingSourceRaster, UnavailableSourceRaster, VectorGenerationBlock, fingerprint
from schemas.model.classification import CLASS_NAMES
from utils.gis.raster_vector_export import VectorFormat, raster_polygons, write_vector_file
from utils.gis.classification_storage import RasterGrid, saved_raster_grid
from services.change.transition_matrix import CLASS_COUNT


@dataclass(frozen=True)
class ClassificationChangeVectorSource:
    fingerprint: str
    name: str | None
    result_id: int
    metadata: dict | None
    crs: str | None
    transform: list[float] | None
    raster_width: int | None
    raster_height: int | None
    generation_block: VectorGenerationBlock | None
    needs_legacy_verification: bool = False

    def generate(self, stage: Path, file_format: VectorFormat, *, checkpoint: Callable[[], None] | None = None) -> Path:
        if self.generation_block is not None:
            raise UnavailableSourceRaster(self.generation_block.message)
        try:
            grid = saved_raster_grid(self)
            path = readable_artifact_path(self.result_id, self.metadata, "transition_geotiff", grid,
                                          verify_all=True, allow_legacy_diagonal=True)
            return export_classification_change_vector(path, stage, file_format, grid, checkpoint=checkpoint)
        except ChangeResultError as exc:
            if (exc.data or {}).get("artifact_status") == "UNREADABLE":
                raise UnavailableSourceRaster("地物分类对比结果栅格暂不可读，请检查原结果后重试。") from exc
            raise MissingSourceRaster from exc
        except (OSError, TypeError, ValueError, rasterio.errors.RasterioError) as exc:
            raise UnavailableSourceRaster("地物分类对比结果栅格暂不可读，请检查原结果后重试。") from exc


async def get_vector_source(db: AsyncSession, user_id: int, result_id: str) -> ClassificationChangeVectorSource | None:
    row = await results.get_history_by_id(db, int(result_id), user_id)
    if row is None:
        return None
    names = []
    for snapshot in (row.before_snapshot, row.after_snapshot):
        period = cast(dict | None, snapshot)
        source = period.get("source") if period is not None else None
        image = source.get("image") if isinstance(source, dict) else None
        name = image.get("name") if isinstance(image, dict) else None
        if isinstance(name, str) and name:
            names.append(name)
    metadata = cast(dict | None, row.artifact_metadata)
    calculated_at = cast(datetime | None, row.calculated_at)
    crs = cast(str | None, row.crs)
    transform = cast(list[float] | None, row.transform)
    width = cast(int | None, row.raster_width)
    height = cast(int | None, row.raster_height)
    generation_block = None
    try:
        check_mapping_access(row, "vector")
    except ChangeResultError as exc:
        generation_block = VectorGenerationBlock(exc.status, str(exc), (exc.data or {}).get("error_code"))
    if generation_block is None and metadata is not None and metadata.get("verification_version"):
        files = await asyncio.to_thread(inspect_artifact_files, row.id, metadata)
        if files["transition.tif"] != "AVAILABLE":
            generation_block = VectorGenerationBlock(
                409, "缺少可用的转移栅格，请补图后再生成矢量。", "CHANGE_MAPPING_RASTER_REQUIRED",
            )
    return ClassificationChangeVectorSource(
        fingerprint(row.analysis_identity_sha256, vector_source_artifact_metadata(metadata),
                    calculated_at.isoformat() if calculated_at else None,
                    crs, transform, width, height),
        " → ".join(names) if len(names) == 2 else None,
        row.id, metadata, crs, transform, width, height, generation_block, needs_legacy_artifact_verification(row),
    )


async def verify_legacy_vector_source(db: AsyncSession, user_id: int, result_id: str) -> None:
    row = await results.get_history_by_id(db, int(result_id), user_id)
    if row is None:
        raise ChangeResultError(404, "历史记录不存在或无权访问", {"error_code": "NOT_FOUND"})
    check_mapping_access(row, "vector")
    if not needs_legacy_artifact_verification(row):
        return
    files = await asyncio.to_thread(inspect_artifact_files, row.id, row.artifact_metadata)
    available = ("AVAILABLE", "UNVERIFIED")
    raster = ARTIFACT_FILES["transition_geotiff"][0]
    if files[raster] not in available:
        raise ChangeResultError(409, "缺少可用的转移栅格，无法生成矢量。", {
            "error_code": "CHANGE_MAPPING_RASTER_REQUIRED", "missing_items": [raster],
        })
    derivatives = {ARTIFACT_FILES[kind][0] for kind in ("visualization_png", "legend")}
    if any(files[filename] not in available for filename in derivatives):
        return
    try:
        await verify_legacy_artifact_metadata(db, row)
    except ChangeResultError as exc:
        details = exc.data or {}
        failed_files = details.get("missing_items")
        if (details.get("error_code") != "CHANGE_MAPPING_UNVERIFIED"
                or not failed_files or not derivatives.issuperset(failed_files)):
            raise


def export_classification_change_vector(
    raster_path: Path, directory: Path, file_format: VectorFormat, grid: RasterGrid | None = None, *,
    checkpoint: Callable[[], None] | None = None,
) -> Path:
    with open_transition_raster(raster_path, grid) as transition:
        crs = CRS.from_wkt(transition.crs.to_wkt())
        polygons = raster_polygons(
            rasterio.band(transition, 1), transition.read_masks(1), transition.transform, crs, checkpoint=checkpoint,
        )

        def features():
            for code, polygon, area_m2 in polygons:
                before_id, after_id = divmod(code, CLASS_COUNT)
                if code == NODATA_VALUE or before_id == after_id:
                    continue
                before, after = CLASS_NAMES[before_id], CLASS_NAMES[after_id]
                yield polygon, {
                    "before_cls": before,
                    "after_cls": after,
                    "change_typ": f"{before} → {after}",
                    "area_m2": area_m2,
                }

        return write_vector_file(
            directory, "classification-change", file_format, crs,
            {"before_cls": "str:80", "after_cls": "str:80", "change_typ": "str:160", "area_m2": "float"},
            features(),
        )
