import asyncio
from pathlib import Path
from uuid import UUID

from rasterio.errors import RasterioError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.binary_change import tasks as task_crud
from models.binary_change_results import BinaryAreaSummary, BinaryArtifactMetadata, BinaryChangeResult
from models.inference_jobs import InferenceJob
from schemas.exports.pdf import ReportUnit
from services.binary_change.artifacts import (
    BinaryRasterInspection, BinaryRasterStatus, binary_artifact_path, binary_storage_root, inspect_binary_artifact,
    render_binary_preview,
)
from services.binary_change.errors import BinaryTaskError
from services.binary_change import report
from services.binary_change.tasks import get_task, serialize_history_task
from services.exports import legacy_pdf
from services.resource import downloads
from services.resource.heavy_tasks import heavy_tasks


_RASTER_MESSAGES = {
    "temporarily_unreadable": "暂时无法读取二值检测结果文件，请稍后重新检查",
    "pending_verification": "二值检测结果文件待核对，请重新检查",
    "missing": "二值检测结果文件已确认丢失",
    "corrupt": "二值检测结果文件已损坏",
}


def inspect_saved_raster(
    task_id: str, artifact: BinaryArtifactMetadata | None, *, read_areas: bool = False,
) -> BinaryRasterInspection:
    try:
        path = binary_artifact_path(binary_storage_root(), task_id)
    except OSError:
        return BinaryRasterInspection("temporarily_unreadable")
    return inspect_binary_artifact(path, artifact, read_areas=read_areas)


def _raster_error(status: BinaryRasterStatus) -> BinaryTaskError:
    return BinaryTaskError(409, _RASTER_MESSAGES[status], missing_items=[{"resource": "raster"}], raster_status=status)


async def get_completed_task(
    db: AsyncSession, user_id: int, task_id: str,
) -> tuple[BinaryChangeResult, InferenceJob]:
    row, job = await get_task(db, user_id, task_id)
    if row.succeeded_at is None:
        raise BinaryTaskError(404, "暂无可查看的变化检测成果，请查看任务进度", status=job.status,
                              error_code="RESULT_NOT_READY", actions=["check_status"])
    return row, job


async def _require_raster(row: BinaryChangeResult, *, read_areas: bool = False) -> tuple[Path, BinaryAreaSummary | None]:
    inspection = await asyncio.to_thread(inspect_saved_raster, row.id, row.artifact, read_areas=read_areas)
    if inspection.path is None:
        raise _raster_error(inspection.status)
    return inspection.path, inspection.calculated_areas


def _read_failure_status(task_id: str, artifact: BinaryArtifactMetadata | None) -> BinaryRasterStatus:
    status = inspect_saved_raster(task_id, artifact).status
    return "temporarily_unreadable" if status == "available" else status


async def summarize(db: AsyncSession, row: BinaryChangeResult, job: InferenceJob) -> dict:
    artifact = row.artifact
    areas = artifact.get("areas") if artifact is not None else None
    inspection = await asyncio.to_thread(inspect_saved_raster, row.id, artifact, read_areas=areas is None)
    if inspection.calculated_areas is not None and artifact is not None:
        areas = inspection.calculated_areas
        await task_crud.backfill_result_areas(db, row.id, artifact, areas)
        await db.commit()
    public_metadata = None
    if artifact is not None and BinaryArtifactMetadata.__required_keys__ <= artifact.keys():
        public_metadata = {key: value for key, value in artifact.items() if key not in ("sha256", "changed_pixels", "areas")}
    return {
        **serialize_history_task(row, job),
        "raster_status": inspection.status,
        "raster_message": _RASTER_MESSAGES.get(inspection.status),
        "artifact": public_metadata,
        **(areas if areas is not None else {
            "changed_pixels": artifact.get("changed_pixels") if artifact is not None else None,
            "changed_area_m2": None, "valid_area_m2": None, "change_ratio": None,
        }),
    }


async def get_preview(db: AsyncSession, user_id: int, task_id: str) -> bytes:
    row, _ = await get_completed_task(db, user_id, task_id)
    path, _ = await _require_raster(row)
    try:
        return await asyncio.to_thread(render_binary_preview, path)
    except (OSError, RasterioError) as exc:
        raise _raster_error(await asyncio.to_thread(_read_failure_status, row.id, row.artifact)) from exc


async def lease_raster(db: AsyncSession, user_id: int, task_id: str) -> downloads.ResourceDownload:
    row, _ = await get_completed_task(db, user_id, task_id)
    result_id, artifact = row.id, row.artifact
    await db.rollback()
    inspected = await asyncio.to_thread(inspect_saved_raster, result_id, artifact)

    await get_user_by_id(db, user_id, lock=True)
    current, _ = await get_completed_task(db, user_id, task_id)
    if inspected.path is None:
        raise _raster_error(inspected.status)
    assert inspected.identity is not None
    if current.artifact != artifact or not await downloads.same_file(inspected.path, inspected.identity):
        raise _raster_error("temporarily_unreadable")
    return await downloads.lease(db, inspected.path, user_id, ("binary_change", task_id))


async def get_report(
    db: AsyncSession, user_id: int, task_id: str, unit: ReportUnit, *, heavy_task_id: UUID | None = None,
) -> bytes:
    async with legacy_pdf.track(
        db, user_id, "binary_change", task_id, unit, lambda: get_completed_task(db, user_id, task_id),
    ) as generation:
        async with heavy_tasks.slot("cpu", user_id, heavy_task_id) as slot:
            generation.checkpoint()
            generation.status = "running"
            captured = await report.capture_report(db, user_id, task_id, unit)
            await db.close()
            await slot.run_sync(report.verify_captured_report, captured.snapshot)
            return await slot.run_sync(report.render_captured_report, captured.snapshot, generation.checkpoint)
