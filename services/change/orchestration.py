import asyncio
import hashlib
import json
import logging
from contextlib import suppress
from datetime import datetime, timezone
from typing import cast
from uuid import UUID, uuid4

from affine import Affine
from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError as DatabaseTimeout
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import AsyncSessionLocal
from crud.change import results as change_crud
from crud.notifications.operations import lock_recipient
from models.change_results import ChangeResult, has_saved_matrix
from services.change.inputs import ResolvedChangeInputs, ResolvedPeriod, ResultSourceSnapshot, comparison_identity, submitted_image_snapshot
from services.change.recovery import (
    PERIODS, IdentificationExecutionError, InputVersionError, RecoveryPending,
    set_checking, track_verification, verify_classification_periods,
)
from services.change.results import snapshot_failure_periods
from services.change.reuse import prepare_saved_reuse
from services.identification.artifacts import check_artifacts
from services.personal_tasks.attempts import discard_merged_comparison, record_comparison_outcome
from services.resource.heavy_tasks import heavy_tasks
from schemas.change.status import FAILED, PROCESSING, SUCCEEDED
from schemas.change.errors import (
    CHANGE_MAPPING_FAILED,
    CHANGE_RESULT_FAILED,
    IDENTIFICATION_EXECUTION_FAILED,
    IDENTIFICATION_RESULT_BUSY,
    INPUT_VERSION_UNAVAILABLE,
    INVALID_CHANGE_AREA,
)
from services.change.artifacts import (
    UnverifiedChangeArtifacts, recover_change_artifacts, write_change_artifacts,
)
from services.change.storage import artifact_root
from schemas.change.versions import CALCULATION_VERSION, GRID_POLICY_VERSION
from services.change.transition_matrix import (
    InvalidTransitionAreaError,
    TransitionMatrixError,
    TransitionMatrixResult,
    compute_transition_matrix_m2,
)
from utils.gis.classification_storage import RasterGrid
from utils.web.errors import INTERNAL_ERROR_MESSAGE


logger = logging.getLogger(__name__)
STALE_SCAN_INTERVAL_SECONDS = 30
PHASES = ("PREPARING", "WAITING_BEFORE", "ENSURING_BEFORE", "ENSURING_AFTER", "COMPUTING_MATRIX", "GENERATING_ARTIFACTS")
DATABASE_UNAVAILABLE = (OperationalError, InterfaceError, DatabaseTimeout, ConnectionError)
_tasks: dict[int, asyncio.Task] = {}
_claiming: set[int] = set()
_stale_scan_task: asyncio.Task | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _change_source_snapshot(row, submitted: dict, period: str) -> ResultSourceSnapshot:
    metadata = submitted.get("snapshot_metadata") or {}
    image_meta = metadata.get(period) or {}
    model = submitted["model"]
    return cast(ResultSourceSnapshot, {
        "image": {
            **submitted_image_snapshot(submitted[f"{period}_image_id"], image_meta),
            "raster_resolution": row.resolution,
            "crs": row.crs,
            "width": row.raster_width,
            "height": row.raster_height,
        },
        "model": {key: model[key] for key in ("id", "name", "version", "version_id")},
    })


def _resolved_period(row, submitted: dict, period: str) -> ResolvedPeriod:
    return ResolvedPeriod.from_row(row, _change_source_snapshot(row, submitted, period))


def _validate_analysis_contract(submitted: dict) -> dict:
    analysis_contract = submitted.get("analysis_contract")
    if analysis_contract != {
        "calculation_version": CALCULATION_VERSION,
        "grid_policy_version": GRID_POLICY_VERSION,
    }:
        raise InputVersionError("提交时的变化分析执行契约已不可用")
    return analysis_contract


async def _await_artifact_task(artifact_task: asyncio.Task):
    """Wait for a thread-backed artifact write even when its caller is cancelled."""
    try:
        return await asyncio.shield(artifact_task)
    except asyncio.CancelledError:
        await asyncio.gather(artifact_task, return_exceptions=True)
        raise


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
        partial = has_saved_matrix(row)
        if partial:
            error_data = {"retryable": False}
            error_code = CHANGE_MAPPING_FAILED
            message = "转移矩阵已保存，制图未完成。"
            http_status = 409
        error_data = await snapshot_failure_periods(db, row, error_data)
        if not await lock_recipient(db, user_id):
            return
        now = _now()
        marked = await change_crud.mark_failed(
            db,
            request_id=row.request_id,
            user_id=user_id,
            owner=owner,
            http_status=http_status,
            error_code=error_code,
            message=message,
            error_data=error_data,
            now=now,
            partial=partial,
        )
        if not marked:
            await db.rollback()
            return
        period_failures = {period: progress["failure"] for period, progress in error_data["period_progress"].items()
                           if "failure" in progress}
        await record_comparison_outcome(
            db, result_id, now, failure={"code": error_code, "message": message, "periods": period_failures},
            partial=partial,
        )
        await db.commit()
        await change_crud.get_by_request(db, row.request_id, user_id)


async def _execute(result_id: int, user_id: int, owner: str) -> None:
    async with AsyncSessionLocal() as db:
        row = await change_crud.get_by_id(db, result_id)
        if row is None or row.status != PROCESSING or row.lease_owner != owner:
            return
    if has_saved_matrix(row):
        await _check_saved_mapping(row, owner)
    else:
        await _execute_registry(row, user_id, owner)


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
    if not await lock_recipient(db, user_id):
        return None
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
    if winner is not None:
        await discard_merged_comparison(db, user_id, result_id)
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


async def _execute_registry(row: ChangeResult, user_id: int, owner: str) -> None:
    result_id = row.id
    submitted = row.submitted_inputs
    contract = _validate_analysis_contract(submitted)
    if any(period not in submitted for period in PERIODS) or "version_id" not in submitted.get("model", {}):
        raise InputVersionError("提交时未保存两期识别结果和模型版本")
    # Different source records can share one cached classification. Keep both
    # selected records in the comparison identity so its snapshots stay correct.
    before_identity = submitted["before"]["identity_sha256"]
    after_identity = submitted["after"]["identity_sha256"]
    orchestration_identity = comparison_identity(
        before_identity, after_identity, contract, submitted["before_image_id"], submitted["after_image_id"],
    )
    if row.orchestration_identity_sha256 is None:
        async with AsyncSessionLocal() as db:
            winner = await set_frozen_identity(
                db, result_id=result_id, user_id=user_id, owner=owner,
                orchestration_identity_sha256=orchestration_identity,
                before_identity_sha256=before_identity, after_identity_sha256=after_identity,
                frozen_inputs={period: submitted[period] for period in PERIODS}, now=_now(),
            )
        if winner is None or winner.id != result_id:
            return
    elif row.orchestration_identity_sha256 != orchestration_identity:
        raise InputVersionError("冻结的识别结果与任务输入不一致")

    while True:
        async with AsyncSessionLocal() as db:
            current = await change_crud.get_by_id(db, result_id)
            if current is None or current.status != PROCESSING or current.lease_owner != owner:
                return
            period_results = await verify_classification_periods(db, current)
            set_checking(result_id, owner, False)
            next_phase = "ENSURING_AFTER" if "before" in period_results else "ENSURING_BEFORE"
            changed = False
            if PHASES.index(current.phase) < PHASES.index(next_phase):
                changed = await change_crud.set_phase(
                    db, result_id=result_id, user_id=user_id, owner=owner, phase=next_phase, now=_now(),
                )
                if not changed:
                    return
            for period, period_result in period_results.items():
                if getattr(current, f"{period}_result_id") != period_result.id:
                    changed = await change_crud.mark_period_ready(
                        db, result_id=result_id, user_id=user_id, owner=owner, period=period, result=period_result, now=_now(),
                    )
                    if not changed:
                        return
            if changed:
                await db.commit()
        if len(period_results) == len(PERIODS):
            break
        await asyncio.sleep(1)

    for period, period_result in period_results.items():
        artifacts = await asyncio.to_thread(check_artifacts, period_result)
        if artifacts.status == "MISSING":
            raise InputVersionError(f"原{period}期识别文件已缺失")
        if artifacts.status != "AVAILABLE":
            raise RecoveryPending(f"暂不能核实原{period}期识别文件: {artifacts.status}")
    async with AsyncSessionLocal() as db:
        saved = await prepare_saved_reuse(db, user_id, orchestration_identity)
        if saved is not None:
            if not await lock_recipient(db, user_id):
                return
            if await asyncio.to_thread(saved.matches) and await change_crud.reuse_succeeded_result(
                db, result_id=result_id, user_id=user_id, owner=owner, candidate_id=saved.id,
                orchestration_identity_sha256=orchestration_identity,
                before=period_results["before"], after=period_results["after"], now=_now(),
            ):
                await discard_merged_comparison(db, user_id, result_id)
                await db.commit()
                return
    await _publish_result(current, owner, period_results)


def _matrix_values(resolved, result, now: datetime) -> dict:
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
        "phase": "GENERATING_ARTIFACTS",
        "mapping_status": "RUNNING",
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


async def _publish_result(row: ChangeResult, owner: str, period_results: dict) -> None:
    if PHASES.index(row.phase) < PHASES.index("COMPUTING_MATRIX"):
        async with AsyncSessionLocal() as db:
            if not await set_phase(
                db, result_id=row.id, user_id=row.user_id, owner=owner, phase="COMPUTING_MATRIX", now=_now(),
            ):
                return

    resolved = ResolvedChangeInputs(
        before=_resolved_period(period_results["before"], row.submitted_inputs, "before"),
        after=_resolved_period(period_results["after"], row.submitted_inputs, "after"),
    )
    async with heavy_tasks.slot("cpu", row.user_id, UUID(row.request_id)) as slot:
        result = await slot.run_sync(
            compute_transition_matrix_m2,
            resolved.before.classes_path, resolved.before.valid_mask_path,
            resolved.after.classes_path, resolved.after.valid_mask_path,
        )
    if await _await_artifact_task(asyncio.create_task(_save_matrix(row, owner, resolved, result))):
        await _finish_mapping(row, owner, resolved, result, allow_write=True)


async def _save_matrix(row: ChangeResult, owner: str, resolved: ResolvedChangeInputs, result: TransitionMatrixResult) -> bool:
    values = _matrix_values(resolved, result, _now())
    async with AsyncSessionLocal() as db:
        if not await lock_recipient(db, row.user_id):
            return False
        current = await change_crud.get_by_id(db, row.id)
        if current is None or current.status != PROCESSING or current.lease_owner != owner:
            return False
        await change_crud.lock_classification_sources(db, row.user_id, (resolved.before.id, resolved.after.id))
        saved = await change_crud.commit_matrix(db, row=row, owner=owner, before=resolved.before, after=resolved.after, values=values)
        if not saved:
            raise RecoveryPending("保存矩阵时原识别结果发生变化，需重新核对")
        await db.commit()
    return True


async def _check_saved_mapping(row: ChangeResult, owner: str) -> None:
    async with AsyncSessionLocal() as db:
        periods = await verify_classification_periods(db, row)
    if len(periods) != len(PERIODS):
        raise RecoveryPending("暂不能核实已保存矩阵的两期分类记录")
    resolved = ResolvedChangeInputs(
        before=_resolved_period(periods["before"], row.submitted_inputs, "before"),
        after=_resolved_period(periods["after"], row.submitted_inputs, "after"),
    )
    for period in PERIODS:
        source = getattr(resolved, period)
        if source.completed_at.isoformat() != getattr(row, f"{period}_snapshot")["completed_at"]:
            raise InputVersionError(f"原{period}期识别结果已更新")
        artifacts = await asyncio.to_thread(check_artifacts, periods[period])
        if artifacts.status == "MISSING":
            raise InputVersionError(f"原{period}期识别文件已缺失")
        if artifacts.status != "AVAILABLE":
            raise RecoveryPending(f"暂不能核实原{period}期识别文件: {artifacts.status}")
    result = TransitionMatrixResult(
        matrix_m2=row.matrix_m2, common_valid_area_m2=row.common_valid_area_m2,
        transition_pixel_counts=row.transition_pixel_counts, transition_area_m2=row.transition_area_m2,
        unchanged_pixel_count=row.unchanged_pixel_count, unchanged_area_m2=row.unchanged_area_m2,
        nodata_pixel_count=row.nodata_pixel_count, nodata_area_m2=row.nodata_area_m2, nodata_value=row.nodata_value,
        classification_scheme_version=row.classification_scheme_version,
        grid=RasterGrid(row.raster_width, row.raster_height, row.crs, Affine(*row.transform)),
        bounds=row.bounds, before_window=row.before_window, after_window=row.after_window, analysis=row.analysis_metadata,
    )
    await _finish_mapping(row, owner, resolved, result, allow_write=row.mapping_status == "RUNNING")


async def _finish_mapping(
    row: ChangeResult, owner: str, resolved: ResolvedChangeInputs, result: TransitionMatrixResult, *, allow_write: bool,
) -> None:
    while True:
        try:
            async with heavy_tasks.slot("cpu", row.user_id, UUID(row.request_id)) as slot:
                artifact_metadata = await slot.run_sync(_prepare_artifacts, row.id, resolved, result, allow_write=allow_write)
            break
        except (UnverifiedChangeArtifacts, PermissionError, FileExistsError, TimeoutError) as exc:
            await _wait_to_verify_again(row.id, owner, exc)
    if artifact_metadata is None:
        return

    while True:
        try:
            await _await_artifact_task(asyncio.create_task(
                _save_result(row.id, row.user_id, owner, resolved, artifact_metadata),
            ))
            return
        except DATABASE_UNAVAILABLE as exc:
            await _wait_to_verify_again(row.id, owner, exc)


def _prepare_artifacts(result_id: int, resolved: ResolvedChangeInputs, result, *, allow_write: bool) -> dict | None:
    storage_root = artifact_root()
    source_paths = (
        resolved.before.classes_path, resolved.before.valid_mask_path,
        resolved.after.classes_path, resolved.after.valid_mask_path,
    )
    existing = recover_change_artifacts(storage_root, result_id, result, source_paths=source_paths)
    if existing is not None:
        logger.info("分类对比关联已保存成果 result_id=%s", result_id)
        return existing
    if not allow_write:
        return None
    return write_change_artifacts(
        before_classes_path=resolved.before.classes_path,
        before_valid_mask_path=resolved.before.valid_mask_path,
        after_classes_path=resolved.after.classes_path,
        after_valid_mask_path=resolved.after.valid_mask_path,
        result=result,
        storage_root=storage_root,
        result_id=result_id,
    )


async def _save_result(
    result_id: int, user_id: int, owner: str, resolved: ResolvedChangeInputs, artifact_metadata: dict,
) -> None:
    now = _now()
    values = {
        "status": SUCCEEDED, "phase": SUCCEEDED, "mapping_status": SUCCEEDED,
        "completed_at": now, "heartbeat_at": now, "artifact_metadata": artifact_metadata,
    }
    async with AsyncSessionLocal() as db:
        if not await lock_recipient(db, user_id):
            return
        row = await change_crud.get_by_id(db, result_id)
        if row is None or row.status != PROCESSING or row.lease_owner != owner:
            return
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
            values=values,
        )
        if published:
            await record_comparison_outcome(db, result_id, now)
            await db.commit()
        else:
            raise RecoveryPending("发布时原识别结果发生变化，需重新核对")


async def _execute_until_verified(result_id: int, user_id: int, owner: str) -> None:
    while True:
        try:
            await _execute(result_id, user_id, owner)
            return
        except (*DATABASE_UNAVAILABLE, RecoveryPending, TimeoutError) as exc:
            await _wait_to_verify_again(result_id, owner, exc)
        except TransitionMatrixError as exc:
            if exc.error_code != IDENTIFICATION_RESULT_BUSY:
                raise
            await _wait_to_verify_again(result_id, owner, exc)


async def _wait_to_verify_again(result_id: int, owner: str, error: Exception) -> None:
    set_checking(result_id, owner, True)
    logger.warning("分类对比正在核对原任务 result_id=%s: %s", result_id, error)
    await asyncio.sleep(STALE_SCAN_INTERVAL_SECONDS)


async def run_change_orchestration(result_id: int, user_id: int, owner: str) -> None:
    with track_verification(result_id, owner):
        await _run_change_orchestration(result_id, user_id, owner)


async def _run_change_orchestration(result_id: int, user_id: int, owner: str) -> None:
    try:
        await _execute_until_verified(result_id, user_id, owner)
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
    except TransitionMatrixError as exc:
        if exc.public_message is not None:
            logger.warning("变化面积统计无法完成 result_id=%s code=%s", result_id, exc.error_code, exc_info=exc)
        await _mark_failure(
            result_id,
            user_id,
            owner,
            error_code=exc.error_code,
            message=exc.public_message or str(exc),
            error_data={"retryable": False},
            http_status=422,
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


async def scan_stale_changes(*, include_recent: bool = False) -> None:
    # The Web application runs in one process. Its local tasks own their work
    # even when a long operation has no new progress to persist.
    cutoff = None if include_recent else _now() - change_crud.STALE_AFTER
    async with AsyncSessionLocal() as db:
        candidates = await change_crud.list_recoverable_results(db, last_update_before=cutoff)
    for row in candidates:
        if row.id in _tasks or row.id in _claiming:
            continue
        _claiming.add(row.id)
        try:
            owner = uuid4().hex
            async with AsyncSessionLocal() as db:
                claimed = await change_crud.take_over_processing_result(db, previous=row, owner=owner)
                if claimed:
                    await db.commit()
            if claimed:
                logger.info("接续分类对比编排 result_id=%s phase=%s", row.id, row.phase)
                schedule_change_orchestration(row.id, row.user_id, owner)
        finally:
            _claiming.remove(row.id)


async def _stale_scan_loop() -> None:
    while True:
        await asyncio.sleep(STALE_SCAN_INTERVAL_SECONDS)
        try:
            await scan_stale_changes()
        except Exception:
            logger.exception("暂时无法核对分类对比任务，将在下轮继续查询")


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
