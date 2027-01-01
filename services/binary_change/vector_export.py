from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import rasterio
from pyproj import CRS
from sqlalchemy.ext.asyncio import AsyncSession

from crud.binary_change import tasks
from models.binary_change_results import BinaryArtifactMetadata
from services.binary_change.artifacts import binary_artifact_path, binary_storage_root, inspect_binary_artifact
from services.exports.sources import MissingSourceRaster, UnavailableSourceRaster, fingerprint
from utils.gis.raster_vector_export import VectorFormat, raster_polygons, write_vector_file


@dataclass(frozen=True)
class BinaryChangeVectorSource:
    fingerprint: str
    name: str | None
    result_id: str
    metadata: BinaryArtifactMetadata | None
    generation_block = None

    def generate(self, stage: Path, file_format: VectorFormat, *, checkpoint: Callable[[], None] | None = None) -> Path:
        raster = binary_artifact_path(binary_storage_root(), self.result_id)
        inspection = inspect_binary_artifact(raster, self.metadata)
        if inspection.status == "missing":
            raise MissingSourceRaster
        if inspection.path is None:
            raise UnavailableSourceRaster("二值变化检测结果栅格暂不可读，请检查原结果后重试。")
        return export_binary_change_vector(inspection.path, stage, file_format, checkpoint=checkpoint)


async def get_vector_source(db: AsyncSession, user_id: int, result_id: str) -> BinaryChangeVectorSource | None:
    task = await tasks.get_for_owner(db, user_id, result_id)
    if task is None:
        return None
    row, _ = task
    succeeded_at = row.succeeded_at
    if succeeded_at is None:
        return None
    names = [name for image in row.inputs if isinstance(name := image.get("name"), str) and name]
    sha256 = row.artifact.get("sha256") if row.artifact is not None else None
    return BinaryChangeVectorSource(
        fingerprint(row.identity_sha256, sha256, succeeded_at.isoformat()),
        " → ".join(names) if len(names) == 2 else None, row.id, row.artifact,
    )


def export_binary_change_vector(
    raster_path: Path, directory: Path, file_format: VectorFormat, *, checkpoint: Callable[[], None] | None = None,
) -> Path:
    with rasterio.open(raster_path) as raster:
        if raster.crs is None:
            raise ValueError("二值结果栅格缺少坐标系")
        crs = CRS.from_wkt(raster.crs.to_wkt())
        changed = raster.read(1) == 1
        changed &= raster.read_masks(1) != 0
        polygons = raster_polygons(rasterio.band(raster, 1), changed, raster.transform, crs, checkpoint=checkpoint)
        return write_vector_file(
            directory, "binary-change", file_format, crs,
            {"change_typ": "str:32", "area_m2": "float"},
            ((polygon, {"change_typ": "检测到变化", "area_m2": area_m2}) for _, polygon, area_m2 in polygons),
        )
