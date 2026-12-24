import asyncio
import hashlib
import json
import logging
import shutil
from contextlib import suppress
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import AsyncSessionLocal
from crud.change import results as change_crud
from models.change_results import ChangeResult
from services.change.inputs import ResolvedChangeInputs, ResolvedPeriod
from services.change.results import expire_result, snapshot_failure_periods
from services.identification.errors import IdentificationError
from services.inference.queue import get_inference_runtime
from schemas.change.status import FAILED, PROCESSING, SUCCEEDED
from schemas.change.errors import (
    CHANGE_RESULT_FAILED,
    CHANGE_RESULT_INTERRUPTED,
    IDENTIFICATION_EXECUTION_FAILED,
    IDENTIFICATION_RESULT_BUSY,
    INPUT_VERSION_UNAVAILABLE,
    INVALID_CHANGE_AREA,
)
from services.change.artifacts import remove_change_artifacts, write_change_artifacts
from services.change.storage import artifact_root, snapshot_root
from schemas.change.versions import CALCULATION_VERSION, GRID_POLICY_VERSION
from services.change.transition_matrix import (
    CLASSIFICATION_BUSY_MESSAGE,
    InvalidTransitionAreaError,
    TransitionMatrixError,
    compute_transition_matrix_m2,
)
from utils.web.errors import INTERNAL_ERROR_MESSAGE


logger = logging.getLogger(__name__)
HEARTBEAT_INTERVAL_SECONDS = 15
STALE_SCAN_INTERVAL_SECONDS = 30
PERIODS = ("before", "after")
_tasks: dict[int, asyncio.Task] = {}
_stale_scan_task: asyncio.Task | None = None


class InputVersionError(RuntimeError):
    pass


class IdentificationExecutionError(RuntimeError):
    def __init__(self, period: str, detail: str):
        super().__init__(detail)
        self.period = period


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _cleanup(result_id: int) -> None:
    root = snapshot_root().resolve()
    target = (root / str(result_id)).resolve()
    if target.parent != root:
        raise RuntimeError("变化任务冻结目录越出存储根")
    shutil.rmtree(target, ignore_errors=True)


def _orchestration_identity(
    before_identity_sha256: str,
    after_identity_sha256: str,
    contract: dict,
) -> str:
    payload = {
        "before_identity_sha256": before_identity_sha256,
        "after_identity_sha256": after_identity_sha256,
        **contract,
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _change_source_snapshot(row, submitted: dict, period: str) -> dict:
    metadata = submitted.get("snapshot_metadata") or {}
    image_meta = metadata.get(period) or {}
    model = submitted.get("model", {})
    model_meta = model if "version_id" in model else (metadata.get("model") or {})
    return {
        "image": {
            "id": submitted[f"{period}_image_id"],
            "name": image_meta.get("name"),
            "capture_date": image_meta.get("capture_date"),
            "satellite": image_meta.get("satellite"),
            "resolution": image_meta.get("resolution"),
            "raster_resolution": row.resolution,
            "crs": row.crs,
            "width": row.raster_width,
            "height": row.raster_height,
        },
        "model": {
            "id": submitted["model_id"],
            "name": model_meta.get("name"),
            **{key: model_meta[key] for key in ("version", "version_id") if key in model_meta},
        },
    }


def _resolved_period(row, submitted: dict, period: str) -> ResolvedPeriod:
    return ResolvedPeriod.from_row(row, _change_source_snapshot(row, submitted, period))


def _validate_analysis_contract(submitted: dict) -> dict:
    analysis_contract = submitted["analysis_contract"]
    if analysis_contract != {
        "calculation_version": CALCULATION_VERSION,
        "grid_policy_version": GRID_POLICY_VERSION,
    }:
        raise InputVersionError("提交时的变化分析执行契约已不可用")
    return analysis_contract


async def _heartbeat(result_id: int, user_id: int, owner: str) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        async with AsyncSessionLocal() as db:
            row = await change_crud.get_by_id(db, result_id)
            if row is None or row.status != PROCESSING or row.lease_owner != owner:
                return
            active = await change_crud.heartbeat(
                row.request_id,
                user_id,
                owner,
                _now(),
                db,
            )
            if not active:
                await db.rollback()
                return
            await db.commit()


async def _await_artifact_task(artifact_task: asyncio.Task):
    """Wait for a thread-backed artifact write even when its caller is cancelled."""
    try:
        return await asyncio.shield(artifact_task)
    except asyncio.CancelledError:
        with suppress(asyncio.CancelledError):
            await asyncio.shield(artifact_task)
        raise


async def _cleanup_unpublished_artifacts(result_id: int) -> None:
    """Remove files unless the result row was durably marked succeeded."""
    try:
        async with AsyncSessionLocal() as db:
            row = await change_crud.get_by_id(db, result_id)
        if row is None or row.status != SUCCEEDED:
            await asyncio.to_thread(remove_change_artifacts, artifact_root(), result_id)
    except Exception:
        logger.warning(
            "未发布变化结果 artifact 清理失败: result_id=%s",
            result_id,
            exc_info=True,
        )


async def _mark_failure(
    result_id: int,
    user_id: int,
    owner: str,
    *,
    error_code: str,
    message: str,
    error_data: dict,
    http_status: int,
) -> None:
    async with AsyncSessionLocal() as db:
        row = await change_crud.get_by_id(db, result_id)
        if row is None:
            return
        error_data = await snapshot_failure_periods(db, row, error_data)
        marked = await change_crud.mark_failed(
            db,
            request_id=row.request_id,
            user_id=user_id,
            owner=owner,
            http_status=http_status,
            error_code=error_code,
            message=message,
            error_data=error_data,
            now=_now(),
        )
        if not marked:
            await db.rollback()
            return
        await db.commit()
        await change_crud.get_by_request(db, row.request_id, user_id)


async def _execute(result_id: int, user_id: int, owner: str) -> None:
    async with AsyncSessionLocal() as db:
        row = await change_crud.get_by_id(db, result_id)
        if row is None or row.status != PROCESSING or row.lease_owner != owner:
            return
        submitted = dict(row.submitted_inputs)

    await _execute_registry(result_id, user_id, owner, submitted)


async def set_frozen_identity(
    db: AsyncSession,
    *,
    result_id: int,
    user_id: int,
    owner: str,
    orchestration_identity_sha256: str,
    before_identity_sha256: str,
    after_identity_sha256: str,
    frozen_inputs: dict,
    now: datetime,
) -> ChangeResult | None:
    changed, winner = await change_crud.bind_frozen_identity(
        db,
        result_id=result_id,
        user_id=user_id,
        owner=owner,
        orchestration_identity_sha256=orchestration_identity_sha256,
        before_identity_sha256=before_identity_sha256,
        after_identity_sha256=after_identity_sha256,
        frozen_inputs=frozen_inputs,
        now=now,
    )
    if not changed and winner is None:
        return None
    await db.commit()
    if changed:
        return await change_crud.get_by_id(db, result_id)
    return winner


async def set_phase(
    db: AsyncSession,
    *,
    result_id: int,
    user_id: int,
    owner: str,
    phase: str,
    now: datetime,
) -> bool:
    changed = await change_crud.set_phase(
        db, result_id=result_id, user_id=user_id, owner=owner, phase=phase, now=now,
    )
    await db.commit()
    return changed


async def _execute_registry(result_id: int, user_id: int, owner: str, submitted: dict) -> None:
    contract = _validate_analysis_contract(submitted)
    # Different source records can share one cached classification. Keep both
    # selected records in the comparison identity so its snapshots stay correct.
    contract = {
        **contract, "before_image_id": submitted["before_image_id"], "after_image_id": submitted["after_image_id"],
    }
    before_identity = submitted["before"]["identity_sha256"]
    after_identity = submitted["after"]["identity_sha256"]
    orchestration_identity = _orchestration_identity(before_identity, after_identity, contract)
    async with AsyncSessionLocal() as db:
        winner = await set_frozen_identity(
            db,
            result_id=result_id,
            user_id=user_id,
            owner=owner,
            orchestration_identity_sha256=orchestration_identity,
            before_identity_sha256=before_identity,
            after_identity_sha256=after_identity,
            frozen_inputs={period: submitted[period] for period in PERIODS},
            now=_now(),
        )
    if winner is None or winner.id != result_id:
        return

    runtime = get_inference_runtime()
    period_results = {}
    for period in PERIODS:
        async with AsyncSessionLocal() as db:
            if not await set_phase(
                db, result_id=result_id, user_id=user_id, owner=owner, phase=f"ENSURING_{period.upper()}", now=_now(),
            ):
                return
            try:
                period_result = await runtime.wait(db, submitted[period]["result_id"], timeout_seconds=None)
            except IdentificationError as exc:
                raise IdentificationExecutionError(period, str(exc)) from exc
            period_results[period] = period_result
            ready = await change_crud.mark_period_ready(
                db, result_id=result_id, user_id=user_id, owner=owner, period=period, result=period_result, now=_now(),
            )
            await db.commit()
            if not ready:
                return
    async with AsyncSessionLocal() as db:
        reused = await change_crud.reuse_succeeded_result(
            db, result_id=result_id, user_id=user_id, owner=owner,
            orchestration_identity_sha256=orchestration_identity,
            before=period_results["before"], after=period_results["after"], now=_now(),
        )
        if reused:
            await db.commit()
            return
    await _publish_result(result_id, user_id, owner, submitted, period_results)


def _succeeded_values(resolved, result, artifact_metadata, now: datetime) -> dict:
    transition_snapshot = {
        "classification_scheme_version": result.classification_scheme_version,
        "nodata_value": result.nodata_value,
        "transition_pixel_counts": result.transition_pixel_counts,
        "transition_area_m2": result.transition_area_m2,
        "unchanged_pixel_count": result.unchanged_pixel_count,
        "unchanged_area_m2": result.unchanged_area_m2,
        "nodata_pixel_count": result.nodata_pixel_count,
        "nodata_area_m2": result.nodata_area_m2,
    }
    identity_payload = {
        "before_identity_sha256": resolved.before.identity_sha256,
        "after_identity_sha256": resolved.after.identity_sha256,
        "calculation_version": CALCULATION_VERSION,
        "grid_policy_version": GRID_POLICY_VERSION,
        "grid": {
            "crs": str(result.grid.crs),
            "transform": list(result.grid.transform)[:6],
            "width": result.grid.width,
            "height": result.grid.height,
            "bounds": result.bounds,
        },
        "analysis": result.analysis,
        "classification_scheme_version": result.classification_scheme_version,
        "nodata_value": result.nodata_value,
    }
    analysis_identity_sha256 = hashlib.sha256(
        json.dumps(
            identity_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "status": SUCCEEDED,
        "phase": "SUCCEEDED",
        "completed_at": now,
        "calculated_at": now,
        "heartbeat_at": now,
        "before_snapshot": resolved.before_snapshot,
        "after_snapshot": resolved.after_snapshot,
        "matrix_m2": result.matrix_m2,
        "common_valid_area_m2": result.common_valid_area_m2,
        "transition_pixel_counts": result.transition_pixel_counts,
        "transition_area_m2": result.transition_area_m2,
        "unchanged_pixel_count": result.unchanged_pixel_count,
        "unchanged_area_m2": result.unchanged_area_m2,
        "nodata_pixel_count": result.nodata_pixel_count,
        "nodata_area_m2": result.nodata_area_m2,
        "nodata_value": result.nodata_value,
        "classification_scheme_version": result.classification_scheme_version,
        "transition_snapshot": transition_snapshot,
        "artifact_metadata": artifact_metadata,
        "crs": str(result.grid.crs),
        "transform": list(result.grid.transform)[:6],
        "raster_width": result.grid.width,
        "raster_height": result.grid.height,
        "bounds": result.bounds,
        "before_window": result.before_window,
        "after_window": result.after_window,
        "calculation_version": CALCULATION_VERSION,
        "grid_policy_version": GRID_POLICY_VERSION,
        "analysis_identity_sha256": analysis_identity_sha256,
        "analysis_metadata": result.analysis,
    }


async def _publish_result(result_id: int, user_id: int, owner: str, submitted: dict, period_results: dict) -> None:
    async with AsyncSessionLocal() as db:
        if not await set_phase(
            db,
            result_id=result_id,
            user_id=user_id,
            owner=owner,
            phase="COMPUTING_MATRIX",
            now=_now(),
        ):
            return

    resolved = ResolvedChangeInputs(
        before=_resolved_period(period_results["before"], submitted, "before"),
        after=_resolved_period(period_results["after"], submitted, "after"),
    )
    result = await asyncio.to_thread(
        compute_transition_matrix_m2,
        resolved.before.classes_path,
        resolved.before.valid_mask_path,
        resolved.after.classes_path,
        resolved.after.valid_mask_path,
    )
    async with AsyncSessionLocal() as db:
        if not await set_phase(
            db,
            result_id=result_id,
            user_id=user_id,
            owner=owner,
            phase="GENERATING_ARTIFACTS",
            now=_now(),
        ):
            return
    storage_root = artifact_root()
    artifact_task = asyncio.create_task(
        asyncio.to_thread(
            write_change_artifacts,
            before_classes_path=resolved.before.classes_path,
            before_valid_mask_path=resolved.before.valid_mask_path,
            after_classes_path=resolved.after.classes_path,
            after_valid_mask_path=resolved.after.valid_mask_path,
            result=result,
            storage_root=storage_root,
            result_id=result_id,
        )
    )
    artifact_metadata = await _await_artifact_task(artifact_task)
    async with AsyncSessionLocal() as db:
        row = await change_crud.get_by_id(db, result_id)
        if row is None:
            return
        now = _now()
        await change_crud.lock_classification_sources(db, user_id, (resolved.before.id, resolved.after.id))
        published = await change_crud.mark_succeeded(
            db,
            request_id=row.request_id,
            user_id=user_id,
            owner=owner,
            before_result_id=resolved.before.id,
            after_result_id=resolved.after.id,
            before_identity_sha256=resolved.before.identity_sha256,
            after_identity_sha256=resolved.after.identity_sha256,
            before_completed_at=resolved.before.completed_at,
            after_completed_at=resolved.after.completed_at,
            values=_succeeded_values(resolved, result, artifact_metadata, now),
        )
        if published:
            await db.commit()
            published = await change_crud.get_by_request(db, row.request_id, user_id) is not None
        else:
            await db.rollback()
        if not published:
            await asyncio.to_thread(remove_change_artifacts, storage_root, result_id)


async def run_change_orchestration(result_id: int, user_id: int, owner: str) -> None:
    heartbeat = asyncio.create_task(_heartbeat(result_id, user_id, owner))
    try:
        await _execute(result_id, user_id, owner)
    except asyncio.CancelledError:
        await _mark_failure(
            result_id,
            user_id,
            owner,
            error_code=CHANGE_RESULT_INTERRUPTED,
            message="系统服务停止，变化分析已中断。服务恢复后可重试原任务",
            error_data={"retryable": True},
            http_status=409,
        )
        raise
    except IdentificationExecutionError as exc:
        await _mark_failure(
            result_id,
            user_id,
            owner,
            error_code=IDENTIFICATION_EXECUTION_FAILED,
            message="地物识别失败，无法继续对比，请查看两期分类进度中的失败信息",
            error_data={
                "periods": {
                    exc.period: {
                        "reason": str(exc),
                        "status": FAILED,
                    }
                },
                "retryable": True,
            },
            http_status=422,
        )
    except (FileNotFoundError, InputVersionError, change_crud.ClassificationSourceUnavailable) as exc:
        logger.warning("变化分析的数据版本不可用 result_id=%s", result_id, exc_info=exc)
        await _mark_failure(
            result_id,
            user_id,
            owner,
            error_code=INPUT_VERSION_UNAVAILABLE,
            message="提交任务时使用的数据版本已不可用。请重新选择影像和可用模型，开始新的检测",
            error_data={"retryable": False},
            http_status=409,
        )
    except TimeoutError:
        await _mark_failure(
            result_id,
            user_id,
            owner,
            error_code=IDENTIFICATION_RESULT_BUSY,
            message=CLASSIFICATION_BUSY_MESSAGE,
            error_data={"retryable": True},
            http_status=409,
        )
    except TransitionMatrixError as exc:
        if exc.public_message is not None:
            logger.warning("变化面积统计无法完成 result_id=%s code=%s", result_id, exc.error_code, exc_info=exc)
        await _mark_failure(
            result_id,
            user_id,
            owner,
            error_code=exc.error_code,
            message=exc.public_message or str(exc),
            error_data={"retryable": exc.error_code == IDENTIFICATION_RESULT_BUSY},
            http_status=409 if exc.error_code == IDENTIFICATION_RESULT_BUSY else 422,
        )
    except Exception as exc:
        trace_id = uuid4().hex
        logger.exception("变化分析后台编排失败 trace_id=%s result_id=%s", trace_id, result_id)
        error_data = {"retryable": True, "trace_id": trace_id}
        if isinstance(exc, InvalidTransitionAreaError):
            error_data["reason_code"] = INVALID_CHANGE_AREA
        await _mark_failure(
            result_id,
            user_id,
            owner,
            error_code=CHANGE_RESULT_FAILED,
            message=INTERNAL_ERROR_MESSAGE,
            error_data=error_data,
            http_status=500,
        )
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat
        await asyncio.to_thread(_cleanup, result_id)
        await _cleanup_unpublished_artifacts(result_id)


def _task_done(result_id: int, task: asyncio.Task) -> None:
    _tasks.pop(result_id, None)
    if task.cancelled():
        return
    exception = task.exception()
    if exception is not None:
        logger.error(
            "变化分析任务退出异常: result_id=%s",
            result_id,
            exc_info=(type(exception), exception, exception.__traceback__),
        )


def schedule_change_orchestration(result_id: int, user_id: int, owner: str) -> None:
    if result_id in _tasks:
        return
    task = asyncio.create_task(run_change_orchestration(result_id, user_id, owner))
    _tasks[result_id] = task
    task.add_done_callback(lambda done: _task_done(result_id, done))


async def scan_stale_changes() -> None:
    async with AsyncSessionLocal() as db:
        now = _now()
        for row in await change_crud.list_stale_results(db, now=now):
            await expire_result(db, row, now=now)
        await db.commit()


async def _stale_scan_loop() -> None:
    while True:
        await asyncio.sleep(STALE_SCAN_INTERVAL_SECONDS)
        await scan_stale_changes()


def start_stale_scan() -> None:
    global _stale_scan_task
    if _stale_scan_task is None:
        _stale_scan_task = asyncio.create_task(_stale_scan_loop())


async def stop_change_orchestration() -> None:
    global _stale_scan_task
    if _stale_scan_task is not None:
        _stale_scan_task.cancel()
        with suppress(asyncio.CancelledError):
            await _stale_scan_task
        _stale_scan_task = None
    tasks = list(_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
