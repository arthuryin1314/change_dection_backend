"""Run and publish one map batch using the comparison's saved matrix."""

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from uuid import uuid4

from affine import Affine
from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError as DatabaseTimeout
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import AsyncSessionLocal
from crud.change import mapping as mapping_crud, results as comparisons
from crud.notifications.operations import lock_recipient
from models.change_results import ChangeResult
from schemas.change.errors import CHANGE_MAPPING_FAILED
from schemas.change.status import ACTIVE_MAPPING_STATES
from schemas.change.versions import CALCULATION_VERSION, GRID_POLICY_VERSION
from services.change.artifact_access import artifact_source_key
from services.change.errors import ChangeResultError
from services.change.mapping import mapping_attempt_id
from services.change.recovery import PERIODS, InputVersionError, set_checking
from services.change.storage import artifact_root
from services.change.transition_matrix import TransitionMatrixResult
from services.identification.artifacts import ARTIFACT_NAMES, artifact_signatures
from services.notifications.operations import finish_operation
from services.personal_tasks.attempts import record_comparison_outcome
from services.resource.heavy_tasks import HeavyTaskSlot, heavy_tasks
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import RasterGrid
from utils.web.errors import INTERNAL_ERROR_MESSAGE


MAPPING_OPERATION = "change_mapping"
_STOPPED_MESSAGE = "转移图已停止生成，原转移矩阵仍可查看。"
_HISTORY_DELETED = "转移矩阵曾完成保存。历史已删除，制图已停止。"
_INTERNAL_FAILURE = f"{INTERNAL_ERROR_MESSAGE}。转移矩阵已保存，制图未完成。"
_RETRY_SECONDS = 5
_DATABASE_UNAVAILABLE = (OperationalError, InterfaceError, DatabaseTimeout, ConnectionError)
logger = logging.getLogger(__name__)


class MappingStopped(Exception):
    pass


@dataclass
class _Control:
    task: asyncio.Task
    owner: str
    stopping: Event = field(default_factory=Event)
    waiting: bool = False

    def checkpoint(self) -> None:
        if self.stopping.is_set():
            raise MappingStopped


_running: dict[int, _Control] = {}


def signal_mapping_stop(result_id: int, owner: str) -> None:
    control = _running.get(result_id)
    if control is not None and control.owner == owner and not control.stopping.is_set():
        control.stopping.set()
        if control.waiting:
            control.task.cancel()


def _saved_statistics(row: ChangeResult) -> TransitionMatrixResult:
    if (row.calculation_version != CALCULATION_VERSION or row.grid_policy_version != GRID_POLICY_VERSION
            or row.analysis_identity_sha256 is None or not isinstance(row.analysis_metadata, dict)
            or row.transition_pixel_counts is None or row.transform is None):
        raise InputVersionError("不能核实原转移矩阵的来源、网格和逐类统计，已保留原矩阵。")
    return TransitionMatrixResult(
        matrix_m2=row.matrix_m2, common_valid_area_m2=row.common_valid_area_m2,
        transition_pixel_counts=row.transition_pixel_counts, transition_area_m2=row.transition_area_m2,
        unchanged_pixel_count=row.unchanged_pixel_count, unchanged_area_m2=row.unchanged_area_m2,
        nodata_pixel_count=row.nodata_pixel_count, nodata_area_m2=row.nodata_area_m2, nodata_value=row.nodata_value,
        classification_scheme_version=row.classification_scheme_version,
        grid=RasterGrid(row.raster_width, row.raster_height, row.crs, Affine(*row.transform)),
        bounds=row.bounds, before_window=row.before_window, after_window=row.after_window, analysis=row.analysis_metadata,
    )


async def _source_evidence(db: AsyncSession, row: ChangeResult, *, lock: bool = False) -> tuple[tuple[Path, ...], dict]:
    source_version = {"analysis_identity_sha256": row.analysis_identity_sha256}
    result_ids = (row.before_result_id, row.after_result_id)
    records = {item.id: item for item in await mapping_crud.read_sources(db, row.user_id, {key for key in result_ids if key}, lock=lock)}
    paths: list[Path] = []
    for period, result_id in zip(PERIODS, result_ids, strict=True):
        label = "前期" if period == "before" else "后期"
        source = records.get(result_id)
        expected = getattr(row, f"{period}_snapshot")
        if source is None or source.status != "SUCCEEDED" or source.completed_at is None:
            raise InputVersionError(f"原{label}识别记录不可用。")
        completed = source.completed_at.isoformat()
        if (not isinstance(expected, dict) or result_id != expected.get("result_id")
                or source.identity_sha256 != getattr(row, f"{period}_identity_sha256")
                or source.identity_sha256 != expected.get("identity_sha256")
                or completed != expected.get("completed_at")):
            raise InputVersionError(f"原{label}识别结果已改变，不能用于补图。")
        expected_image = getattr(row, f"{period}_image_id")
        if expected_image is None or source.source_image_id != expected_image:
            raise InputVersionError(f"原{label}影像来源已改变，不能用于补图。")
        for name, stored_path in zip(ARTIFACT_NAMES, (source.classes_path, source.valid_mask_path), strict=True):
            if stored_path is None:
                raise InputVersionError(f"原{label}识别结果缺少 {name}。")
            paths.append(Path(stored_path))
        source_version[period] = {"result_id": result_id, "identity_sha256": source.identity_sha256, "completed_at": completed}
    frozen = row.analysis_metadata.get("source_file_signatures")
    if frozen is not None:
        source_version["file_signatures"] = frozen
    return tuple(paths), source_version


def capture_source_signatures(source_paths: tuple[Path, ...]) -> list[dict]:
    try:
        signatures = artifact_signatures(source_paths)
    except FileNotFoundError as exc:
        missing = next((path for path in source_paths if not path.is_file()), source_paths[0])
        label = "前期" if missing in source_paths[:2] else "后期"
        raise InputVersionError(f"原{label}识别结果缺少 {missing.name}。") from exc
    values = []
    for index, signature in enumerate(signatures):
        if signature is None:
            label = "前期" if index < 2 else "后期"
            raise InputVersionError(f"原{label}识别结果缺少 {source_paths[index].name}。")
        values.append(asdict(signature))
    return values


def _prepare(row: ChangeResult, statistics: TransitionMatrixResult, source_paths: tuple[Path, ...],
             source_version: dict, batch_id: str, checkpoint=None, *, verify_only: bool = False):
    from services.change.artifact_recovery import prepare_change_artifacts

    with classification_raster_read_lock(*source_paths, timeout_seconds=2):
        current = capture_source_signatures(source_paths)
        prepared = prepare_change_artifacts(
            artifact_root(), row.id, statistics, source_paths=source_paths, source_version=source_version,
            metadata=row.artifact_metadata, checkpoint=checkpoint, batch_id=batch_id, verify_only=verify_only,
        )
        try:
            if current != capture_source_signatures(source_paths):
                raise InputVersionError("制图期间原识别文件发生变化，未发布转移图。")
        except (InputVersionError, OSError):
            prepared.cleanup()
            raise
        return prepared, current


async def _prepare_in_slot(slot: HeavyTaskSlot, *args, **kwargs):
    preparation = asyncio.create_task(slot.run_sync(_prepare, *args, **kwargs))
    try:
        return await slot.complete(preparation)
    except asyncio.CancelledError:
        if not preparation.cancelled() and preparation.exception() is None:
            prepared, _ = preparation.result()
            prepared.release()
        raise


async def _finish(db: AsyncSession, row: ChangeResult, status: str, *, message: str | None = None,
                  metadata: dict | None = None) -> None:
    now = datetime.now(timezone.utc)
    error_code = ("CHANGE_MAPPING_STOPPED" if status == "STOPPED" else CHANGE_MAPPING_FAILED) if message is not None else None
    mapping_crud.finish_mapping(row, status, now, message=message, error_code=error_code, metadata=metadata)
    await _record_mapping_outcome(db, row, now, error_code=error_code, message=message)
    await db.commit()


async def settle_deleted_mapping(db: AsyncSession, row: ChangeResult) -> bool:
    if row.mapping_status not in ACTIVE_MAPPING_STATES:
        return False
    await _record_mapping_outcome(db, row, datetime.now(timezone.utc),
                                  error_code="CHANGE_MAPPING_HISTORY_DELETED", message=_HISTORY_DELETED)
    return True


async def _record_mapping_outcome(db: AsyncSession, row: ChangeResult, now: datetime, *,
                                  error_code: str | None, message: str | None) -> None:
    if row.mapping_operation_id is None:
        failure = {"code": error_code, "message": message} if error_code is not None else None
        await record_comparison_outcome(db, row.id, now, failure=failure, partial=error_code is not None)
    else:
        outcome, description = ("success", "已完成") if error_code is None else ("partial", "部分完成")
        await finish_operation(
            db, operation_type=MAPPING_OPERATION, operation_id=row.mapping_operation_id, outcome=outcome,
            title=f"转移图补图 #{row.id} {description}", reason=message, target_id=row.id,
            verified_initiator_id=row.user_id,
        )


async def _owned_active(db: AsyncSession, row: ChangeResult, owner: str) -> ChangeResult | None:
    if not await lock_recipient(db, row.user_id):
        return None
    current = await comparisons.get_by_id(db, row.id, lock=True)
    if current is None or current.lease_owner != owner or current.mapping_status not in ACTIVE_MAPPING_STATES:
        return None
    return current


async def _publish(row: ChangeResult, owner: str, prepared, paths: tuple[Path, ...], version: dict, signatures: list[dict]) -> None:
    async with AsyncSessionLocal() as db:
        current = await _owned_active(db, row, owner)
        if current is None:
            return
        if current.mapping_status == "STOPPING":
            prepared.cleanup()
            await _finish(db, current, "STOPPED", message=_STOPPED_MESSAGE)
            return
        if (paths, version) != await _source_evidence(db, current, lock=True):
            raise InputVersionError("发布前原识别文件发生变化，未发布转移图。")
        with classification_raster_read_lock(*paths, timeout_seconds=0):
            if signatures != capture_source_signatures(paths):
                raise InputVersionError("发布前原识别文件发生变化，未发布转移图。")
            published = prepared.publish()
        await _finish(db, current, "SUCCEEDED", metadata=published)


async def _settle_failure(row: ChangeResult, owner: str, message: str) -> None:
    from services.change.artifact_recovery import discard_mapping_stage

    attempt = mapping_attempt_id(row)
    assert attempt is not None
    await asyncio.to_thread(discard_mapping_stage, artifact_root(), row.id, attempt.hex)
    async with AsyncSessionLocal() as db:
        current = await _owned_active(db, row, owner)
        if current is not None:
            if current.mapping_status == "STOPPING":
                await _finish(db, current, "STOPPED", message=_STOPPED_MESSAGE)
            else:
                await _finish(db, current, "FAILED", message=message)


async def _run_batch(row: ChangeResult, owner: str, control: _Control) -> None:
    async with AsyncSessionLocal() as db:
        current = await comparisons.get_by_id(db, row.id)
        if current is None or current.lease_owner != owner or current.mapping_status not in ACTIVE_MAPPING_STATES:
            return
        row = current
        if row.mapping_status == "STOPPING":
            raise MappingStopped
        control.checkpoint()
        statistics = _saved_statistics(row)
        paths, version = await _source_evidence(db, row)
    attempt = mapping_attempt_id(row)
    assert attempt is not None
    control.waiting = True
    prepared = None
    try:
        async with heavy_tasks.slot("raster", row.user_id, attempt) as slot:
            control.waiting = False
            control.checkpoint()
            set_checking(row.id, owner, False)
            prepared, signatures = await _prepare_in_slot(slot, row, statistics, paths, version, attempt.hex, control.checkpoint)
        control.checkpoint()
        await _publish(row, owner, prepared, paths, version, signatures)
    except asyncio.CancelledError:
        # A Web shutdown leaves this attempt's verified files available for startup recovery.
        if prepared is not None:
            prepared.release()
            prepared = None
        raise
    finally:
        control.waiting = False
        if prepared is not None:
            await asyncio.to_thread(prepared.cleanup)


async def run_saved_mapping(row: ChangeResult, owner: str) -> None:
    from services.change.artifacts import InvalidChangeArtifacts, UnverifiedChangeArtifacts

    task = asyncio.current_task()
    assert task is not None
    control = _Control(task, owner)
    _running[row.id] = control
    pending_failure: str | None = None
    try:
        while True:
            try:
                if pending_failure is None:
                    try:
                        await _run_batch(row, owner, control)
                        return
                    except asyncio.CancelledError:
                        if not control.stopping.is_set():
                            raise
                        pending_failure = _STOPPED_MESSAGE
                    except MappingStopped:
                        pending_failure = _STOPPED_MESSAGE
                    except InputVersionError as exc:
                        pending_failure = f"{exc} 转移矩阵已保留。"
                    except (InvalidChangeArtifacts, UnverifiedChangeArtifacts) as exc:
                        detail = f"（{'、'.join(exc.missing_items)}）" if exc.missing_items else ""
                        pending_failure = f"{exc}{detail}。转移矩阵已保留。"
                    except (*_DATABASE_UNAVAILABLE, TimeoutError):
                        raise
                    except Exception:
                        logger.exception("转移图制图失败 result_id=%s", row.id)
                        pending_failure = _INTERNAL_FAILURE
                await _settle_failure(row, owner, pending_failure)
                return
            except (*_DATABASE_UNAVAILABLE, TimeoutError):
                logger.warning("暂未确认制图结果 result_id=%s", row.id, exc_info=True)
                set_checking(row.id, owner, True)
                control.waiting = True
                try:
                    await asyncio.sleep(_RETRY_SECONDS)
                except asyncio.CancelledError:
                    if not control.stopping.is_set():
                        raise
                    pending_failure = _STOPPED_MESSAGE
                finally:
                    control.waiting = False
    finally:
        _running.pop(row.id, None)


async def verify_legacy_mapping(db: AsyncSession, row: ChangeResult) -> dict:
    """Record verified provenance for a pre-version map before a new derived product."""
    from services.change.artifacts import InvalidChangeArtifacts, UnverifiedChangeArtifacts

    try:
        statistics = _saved_statistics(row)
        paths, version = await _source_evidence(db, row)
        metadata = row.artifact_metadata
        result_id, user_id = row.id, row.user_id
        db.expunge(row)
        await db.rollback()
        async with heavy_tasks.slot("raster", user_id) as slot:
            prepared, signatures = await _prepare_in_slot(slot, row, statistics, paths, version, uuid4().hex, verify_only=True)
        try:
            if not await lock_recipient(db, user_id):
                raise InputVersionError("原分类对比记录已不存在。")
            current = await comparisons.get_by_id(db, result_id, lock=True)
            if (current is None or current.user_id != user_id or current.mapping_status in ACTIVE_MAPPING_STATES
                    or (paths, version) != await _source_evidence(db, current, lock=True)):
                raise InputVersionError("原分类对比记录或文件已变化，请刷新后重新核实。")
            if current.artifact_metadata != metadata:
                from services.change.artifacts import VERIFICATION_VERSION

                if (current.artifact_metadata.get("verification_version") == VERIFICATION_VERSION
                        and current.artifact_metadata.get("source_version") == version):
                    verified = current.artifact_metadata
                    await db.rollback()
                    return verified
                raise InputVersionError("原转移图版本已变化，请刷新后重新核实。")
            with classification_raster_read_lock(*paths, timeout_seconds=0):
                if signatures != capture_source_signatures(paths):
                    raise InputVersionError("原识别文件已变化，请刷新后重新核实。")
                verified = prepared.publish()
            # Verification-only preserves the existing product. Record the exact previous version for accepted work.
            verified["verified_from_source_key"] = artifact_source_key(current)
            mapping_crud.record_verified_artifacts(current, verified)
            await db.commit()
            return verified
        finally:
            await asyncio.to_thread(prepared.cleanup)
    except (InvalidChangeArtifacts, UnverifiedChangeArtifacts, InputVersionError, OSError) as exc:
        await db.rollback()
        missing = getattr(exc, "missing_items", [])
        message = "暂不能核实旧转移图及其来源。" if isinstance(exc, OSError) else str(exc)
        raise ChangeResultError(409, message, {"error_code": "CHANGE_MAPPING_UNVERIFIED", "missing_items": missing}) from exc
