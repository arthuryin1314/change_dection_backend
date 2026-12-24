import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from rasterio.errors import RasterioError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from services.binary_change.artifacts import (
    BinaryAreaSummary, binary_artifact_path, binary_storage_root, render_binary_preview, summarize_binary_areas,
)
from services.binary_change.errors import BinaryTaskError
from services.binary_change.report import BinaryReportSourceError, build_binary_change_report
from services.binary_change.tasks import get_reusable_artifact, get_task, serialize_task
from services.binary_change.vector_export import export_binary_change_vector
from utils.gis.raster_vector_export import VectorFormat


logger = logging.getLogger(__name__)
_vector_export_semaphore = asyncio.Semaphore(1)
_MISSING_RASTER = "找不到生成矢量文件所需的变化图。请重新进行变化检测后再导出。"
_UNAVAILABLE_RASTER = "二值检测结果文件缺失或损坏。如需重新检测，请核对影像和模型后再提交"


async def _get_saved_result(
    db: AsyncSession, user_id: int, task_id: str, *, missing_raster_message: str = _UNAVAILABLE_RASTER,
):
    row, job = await get_task(db, user_id, task_id)
    if job.status != "SUCCEEDED":
        raise BinaryTaskError(404, "暂无可查看的变化检测成果，请查看任务进度", status=job.status,
                              error_code="RESULT_NOT_READY", actions=["check_status"])
    artifact = await get_reusable_artifact(row)
    path = binary_artifact_path(binary_storage_root(), row.id)
    if artifact is None:
        raise BinaryTaskError(
            409, _UNAVAILABLE_RASTER if path.is_file() else missing_raster_message,
            missing_items=[{"resource": "raster"}],
        )
    return row, job, artifact, path


async def _get_result_areas(path: Path, sha256: str) -> BinaryAreaSummary:
    try:
        return await asyncio.to_thread(summarize_binary_areas, path, sha256)
    except (OSError, RasterioError) as exc:
        raise BinaryTaskError(409, _UNAVAILABLE_RASTER, missing_items=[{"resource": "raster"}]) from exc


async def get_summary(db: AsyncSession, user_id: int, task_id: str) -> dict:
    row, job, artifact, path = await _get_saved_result(db, user_id, task_id)
    areas = await _get_result_areas(path, artifact["sha256"])
    return {
        **serialize_task(row, job),
        "artifact": {key: value for key, value in artifact.items() if key not in ("sha256", "changed_pixels")},
        **areas,
    }


async def get_preview(db: AsyncSession, user_id: int, task_id: str) -> bytes:
    _, _, _, path = await _get_saved_result(db, user_id, task_id)
    try:
        return await asyncio.to_thread(render_binary_preview, path)
    except (OSError, RasterioError) as exc:
        raise BinaryTaskError(409, _UNAVAILABLE_RASTER, missing_items=[{"resource": "raster"}]) from exc


async def get_raster_path(db: AsyncSession, user_id: int, task_id: str) -> Path:
    _, _, _, path = await _get_saved_result(db, user_id, task_id)
    return path


async def export_vector(
    db: AsyncSession, user_id: int, task_id: str, file_format: VectorFormat,
) -> tuple[Path, Callable[[], None]]:
    _, _, _, raster_path = await _get_saved_result(db, user_id, task_id, missing_raster_message=_MISSING_RASTER)
    await db.rollback()

    def make_download() -> tuple[Path, Callable[[], None]]:
        temporary = TemporaryDirectory(prefix="binary-change-vector-")
        try:
            path = export_binary_change_vector(raster_path, Path(temporary.name), file_format)
        except Exception:
            temporary.cleanup()
            raise
        return path, temporary.cleanup

    try:
        async with _vector_export_semaphore:
            return await run_in_threadpool(make_download)
    except Exception as exc:
        if not raster_path.is_file():
            raise BinaryTaskError(409, _MISSING_RASTER, missing_items=[{"resource": "raster"}]) from exc
        logger.exception("二值变化矢量导出失败 task=%s", task_id)
        raise BinaryTaskError(422, "矢量文件导出失败，请稍后再点“导出矢量”。如果仍无法导出，请联系开发人员。") from exc


async def get_report(db: AsyncSession, user_id: int, task_id: str, unit: str) -> bytes:
    row, _, artifact, path = await _get_saved_result(db, user_id, task_id)
    areas = await _get_result_areas(path, artifact["sha256"])
    try:
        return await asyncio.to_thread(build_binary_change_report, row.id, row.inputs, row.model, path, areas, unit)
    except BinaryReportSourceError as exc:
        raise BinaryTaskError(409, str(exc), missing_items=exc.missing_items) from exc
    except (OSError, RasterioError) as exc:
        raise BinaryTaskError(409, _UNAVAILABLE_RASTER, missing_items=[{"resource": "raster"}]) from exc
