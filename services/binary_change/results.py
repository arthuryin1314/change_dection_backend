import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from rasterio.errors import RasterioError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from crud.binary_change import tasks as task_crud
from models.binary_change_results import BinaryAreaSummary, BinaryArtifactMetadata, BinaryChangeResult
from models.inference_jobs import InferenceJob
from services.binary_change.artifacts import (
    BinaryRasterInspection, BinaryRasterStatus, binary_artifact_path, binary_storage_root, inspect_binary_artifact,
    render_binary_preview,
)
from services.binary_change.errors import BinaryTaskError
from services.binary_change.report import BinaryReportSourceError, build_binary_change_report
from services.binary_change.tasks import binary_model_versions, get_task, serialize_history_task
from services.binary_change.vector_export import export_binary_change_vector
from services.resource.heavy_tasks import heavy_tasks
from utils.gis.raster_vector_export import VectorFormat


logger = logging.getLogger(__name__)
_vector_export_semaphore = asyncio.Semaphore(1)
_RASTER_MESSAGES = {
    "temporarily_unreadable": "暂时无法读取二值检测结果文件，请稍后重新检查",
    "pending_verification": "二值检测结果文件待核对，请重新检查",
    "missing": "二值检测结果文件已确认丢失",
    "corrupt": "二值检测结果文件已损坏",
}


def _inspect_raster(
    task_id: str, artifact: BinaryArtifactMetadata | None, *, read_areas: bool = False,
) -> BinaryRasterInspection:
    try:
        path = binary_artifact_path(binary_storage_root(), task_id)
    except OSError:
        return BinaryRasterInspection("temporarily_unreadable")
    return inspect_binary_artifact(path, artifact, read_areas=read_areas)


def _raster_error(status: BinaryRasterStatus) -> BinaryTaskError:
    return BinaryTaskError(409, _RASTER_MESSAGES[status], missing_items=[{"resource": "raster"}], raster_status=status)


async def _get_completed_task(
    db: AsyncSession, user_id: int, task_id: str,
) -> tuple[BinaryChangeResult, InferenceJob]:
    row, job = await get_task(db, user_id, task_id)
    if row.succeeded_at is None:
        raise BinaryTaskError(404, "暂无可查看的变化检测成果，请查看任务进度", status=job.status,
                              error_code="RESULT_NOT_READY", actions=["check_status"])
    return row, job


async def _require_raster(row: BinaryChangeResult, *, read_areas: bool = False) -> tuple[Path, BinaryAreaSummary | None]:
    status, path, calculated_areas = await asyncio.to_thread(_inspect_raster, row.id, row.artifact, read_areas=read_areas)
    if path is None:
        raise _raster_error(status)
    return path, calculated_areas


def _read_failure_status(task_id: str, artifact: BinaryArtifactMetadata | None) -> BinaryRasterStatus:
    status = _inspect_raster(task_id, artifact).status
    return "temporarily_unreadable" if status == "available" else status


async def get_summary(db: AsyncSession, user_id: int, task_id: str) -> dict:
    row, job = await _get_completed_task(db, user_id, task_id)
    artifact = row.artifact
    areas = artifact.get("areas") if artifact is not None else None
    inspection = await asyncio.to_thread(_inspect_raster, row.id, artifact, read_areas=areas is None)
    if inspection.calculated_areas is not None and artifact is not None:
        areas = inspection.calculated_areas
        await task_crud.backfill_result_areas(db, row.id, artifact, areas)
        await db.commit()
    public_metadata = None
    if artifact is not None and BinaryArtifactMetadata.__required_keys__ <= artifact.keys():
        public_metadata = {key: value for key, value in artifact.items() if key not in ("sha256", "changed_pixels", "areas")}
    _, _, original_version = await binary_model_versions(db, row.model, verify_assets=True)
    return {
        **serialize_history_task(row, job),
        "original_version_status": original_version.status,
        "raster_status": inspection.status,
        "raster_message": _RASTER_MESSAGES.get(inspection.status),
        "artifact": public_metadata,
        **(areas if areas is not None else {
            "changed_pixels": artifact.get("changed_pixels") if artifact is not None else None,
            "changed_area_m2": None, "valid_area_m2": None, "change_ratio": None,
        }),
    }


async def get_preview(db: AsyncSession, user_id: int, task_id: str) -> bytes:
    row, _ = await _get_completed_task(db, user_id, task_id)
    path, _ = await _require_raster(row)
    try:
        return await asyncio.to_thread(render_binary_preview, path)
    except (OSError, RasterioError) as exc:
        raise _raster_error(await asyncio.to_thread(_read_failure_status, row.id, row.artifact)) from exc


async def get_raster_path(db: AsyncSession, user_id: int, task_id: str) -> Path:
    row, _ = await _get_completed_task(db, user_id, task_id)
    path, _ = await _require_raster(row)
    return path


async def export_vector(
    db: AsyncSession, user_id: int, task_id: str, file_format: VectorFormat,
) -> tuple[Path, Callable[[], None]]:
    row, _ = await _get_completed_task(db, user_id, task_id)
    raster_path, _ = await _require_raster(row)
    artifact = row.artifact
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
        if isinstance(exc, (OSError, RasterioError)):
            inspection = await asyncio.to_thread(inspect_binary_artifact, raster_path, artifact)
            if inspection.status != "available":
                raise _raster_error(inspection.status) from exc
        logger.exception("二值变化矢量导出失败 task=%s", task_id)
        raise BinaryTaskError(422, "矢量文件导出失败，请稍后再点“导出矢量”。如果仍无法导出，请联系开发人员。") from exc


async def get_report(
    db: AsyncSession, user_id: int, task_id: str, unit: str, *, heavy_task_id: UUID | None = None,
) -> bytes:
    await db.close()
    async with heavy_tasks.slot("cpu", user_id, heavy_task_id) as slot:
        row, _ = await _get_completed_task(db, user_id, task_id)
        artifact, inputs, model = row.artifact, row.inputs, row.model
        await db.close()

        def render():
            areas = artifact.get("areas") if artifact is not None else None
            status, path, calculated_areas = _inspect_raster(task_id, artifact, read_areas=areas is None)
            if path is None:
                raise _raster_error(status)
            if areas is None:
                assert calculated_areas is not None
                areas = calculated_areas
            try:
                return build_binary_change_report(task_id, inputs, model, path, areas, unit)
            except BinaryReportSourceError as exc:
                raise BinaryTaskError(409, str(exc), missing_items=exc.missing_items) from exc
            except (OSError, RasterioError) as exc:
                raise _raster_error(_read_failure_status(task_id, artifact)) from exc

        return await slot.run_sync(render)
