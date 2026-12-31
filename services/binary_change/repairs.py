"""Check binary history and independently accept an explicitly requested repair."""

import asyncio
from datetime import datetime, timezone
import logging
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.binary_change import repairs as records
from crud.binary_change.tasks import get_inference_result
from crud.inference.jobs import add_job
from crud.model.catalog import get_model_and_version
from models.binary_change_results import BinaryArtifactMetadata, BinaryChangeRepair, BinaryChangeResult
from models.inference_jobs import InferenceJob
from schemas.binary_change.contracts import BinaryRepairFailure, BinaryRepairStatus
from services.binary_change.artifacts import BinaryRasterStatus, binary_artifact_path, binary_storage_root
from services.binary_change.errors import BinaryTaskError
from services.binary_change.receipts import binary_result_identity
from services.binary_change.repair_artifacts import (
    BinaryRepairArtifactError, binary_target_signature, has_binary_repair_evidence, prepare_binary_repair,
)
from services.binary_change.results import get_completed_task, inspect_saved_raster, summarize
from services.binary_change.submissions import lock_account, resolve_model
from services.binary_change.tasks import binary_model_versions, current_binary_model
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import PreparedInput, lock_inputs, prepare_inputs
from services.inference.errors import inference_failure_message
from services.model.availability import inspect_version, prepare_version_assets
from services.model.storage import VerifiedModelAssets, get_model_asset_store
from services.personal_tasks.attempts import accept_task, finish_attempt


logger = logging.getLogger(__name__)
DAMAGED = {"missing", "corrupt"}
_MODEL_EVIDENCE = ("id", "version_id", "version", "threshold", "package_sha256", "weight_sha256", "code_config_sha256",
                   "image_digest")
_INPUT_UNAVAILABLE = "原影像或有效掩膜已改变或不可用，无法按原条件修复。"


def _status(repair: BinaryChangeRepair, job: InferenceJob, request_id: UUID | None = None) -> BinaryRepairStatus:
    failure = None
    if job.failure is not None:
        code = job.failure["code"]
        message = inference_failure_message(code, binary=True, binary_repair=True)
        if code == "BINARY_REPAIR_MISMATCH" and repair.comparison is not None:
            differences = [name for key, name in (
                ("bytes_match", "文件字节"), ("spatial_match", "空间范围"), ("statistics_match", "变化统计"),
            ) if repair.comparison.get(key) is False]
            if differences:
                message = f"重推栅格的{'、'.join(differences)}与原成果不一致。已保留原历史。"
        failure = BinaryRepairFailure(code=code, message=message)
    return BinaryRepairStatus.model_validate({
        "id": repair.id, "task_id": repair.result_id,
        "request_id": request_id if request_id is not None else repair.primary_request_id,
        "personal_task_id": repair.personal_task_id, "status": job.status, "execution_stage": job.execution_stage,
        "failure": failure, "created_at": job.created_at, "finished_at": job.finished_at,
    })


def _require_evidence(inputs: list[dict], model: dict, artifact: BinaryArtifactMetadata | None, identity: str) -> None:
    if not has_binary_repair_evidence(artifact):
        raise BinaryTaskError(409, "原成果缺少完整校验资料，无法确认重推结果的一致性。",
                              error_code="BINARY_REPAIR_EVIDENCE_MISSING")
    if (len(inputs) != 2 or any(not {"id", "path", "sha256", "mask_sha256"} <= source.keys() for source in inputs)
            or any(key not in model for key in _MODEL_EVIDENCE) or binary_result_identity(inputs, model) != identity):
        raise BinaryTaskError(409, "原记录缺少可核实的影像、有效掩膜或模型参数，无法按原条件重推。",
                              error_code="BINARY_REPAIR_EVIDENCE_MISSING")


async def _prepare_sources(db: AsyncSession, user_id: int, inputs: list[dict]) -> tuple[PreparedInput, ...]:
    try:
        prepared = await prepare_inputs(
            db, user_id, (source["id"] for source in inputs),
            expected_content_versions=(source.get("content_version") for source in inputs),
        )
    except (WorkflowNotFoundError, WorkflowInputError, WorkflowConflictError) as exc:
        raise BinaryTaskError(409, _INPUT_UNAVAILABLE, error_code="BINARY_REPAIR_INPUT_UNAVAILABLE") from exc
    if any((str(source.path), source.sha256, source.mask_sha256) !=
           (saved["path"], saved["sha256"], saved["mask_sha256"])
           for source, saved in zip(prepared, inputs, strict=True)):
        raise BinaryTaskError(409, _INPUT_UNAVAILABLE, error_code="BINARY_REPAIR_INPUT_UNAVAILABLE")
    return prepared


def _check_status(status: BinaryRasterStatus) -> None:
    if status == "available":
        raise BinaryTaskError(409, "二值检测成果已可读取，无需重推。", error_code="BINARY_REPAIR_NOT_NEEDED")
    if status not in DAMAGED:
        raise BinaryTaskError(409, "暂时无法确认成果缺损，请重新检查。", error_code="BINARY_REPAIR_RECHECK")


async def _restore_same_source_copy(db: AsyncSession, row: BinaryChangeResult) -> bool:
    result_id, user_id, artifact = row.id, row.user_id, row.artifact
    if artifact is None or not has_binary_repair_evidence(artifact, require_areas=False):
        return False
    candidates = await records.same_source_copies(db, row, artifact["sha256"])
    if not candidates:
        return False
    root = binary_storage_root()
    target = binary_artifact_path(root, result_id)
    await db.rollback()
    for candidate in candidates:
        try:
            prepared = await asyncio.to_thread(
                prepare_binary_repair, binary_artifact_path(root, candidate), target,
                attempt_name=f"copy-{uuid4().hex}", expected=artifact,
            )
        except (OSError, BinaryRepairArtifactError) as exc:
            logger.info("同源副本未恢复 result_id=%s candidate_id=%s reason=%s", result_id, candidate, type(exc).__name__)
            continue
        try:
            await lock_account(db, user_id)
            current = await _history(db, user_id, result_id, lock=True)
            if current.artifact != artifact:
                return False
            await asyncio.to_thread(prepared.publish)
            logger.info("核实同源副本 result_id=%s candidate_id=%s comparison=%s", result_id, candidate, prepared.comparison)
            return True
        except (OSError, BinaryRepairArtifactError):
            return False
        finally:
            await db.rollback()
            await asyncio.to_thread(prepared.cleanup)
    return False


async def get_result(db: AsyncSession, user_id: int, result_id: str, *, recheck: bool = False) -> dict:
    row, original_job = await get_completed_task(db, user_id, result_id)
    summary = await summarize(db, row, original_job)
    if recheck and summary["raster_status"] in DAMAGED:
        await _restore_same_source_copy(db, row)
        row, original_job = await get_completed_task(db, user_id, result_id)
        summary = await summarize(db, row, original_job)

    latest = await records.latest_repair(db, user_id, result_id)
    repair = _status(*latest) if latest is not None else None
    model, current, original = await binary_model_versions(db, row.model, verify_assets=True)
    current_model = None
    if summary["raster_status"] in DAMAGED and current is not None and current.id != row.model["version_id"]:
        decision = await inspect_version(model, current, "change-detection", get_model_asset_store())
        current_model = current_binary_model(model, current, decision)

    repair_allowed = False
    reason = None
    try:
        if summary["raster_status"] != "available":
            _check_status(summary["raster_status"])
            if latest is not None and latest[1].finished_at is None:
                raise BinaryTaskError(409, "上一项修复仍在处理，请查看最新状态。")
            rejection = original.rejection_for("repair_original")
            if rejection is not None:
                raise BinaryTaskError(409, rejection.message, error_code=rejection.code)
            _require_evidence(row.inputs, row.model, row.artifact, row.identity_sha256)
            await _prepare_sources(db, user_id, row.inputs)
            repair_allowed = True
    except BinaryTaskError as exc:
        reason = str(exc)
    return {**summary, "original_version_status": original.status, "current_model": current_model,
            "repair_allowed": repair_allowed, "repair_unavailable_reason": reason, "repair": repair}


async def _history(db: AsyncSession, user_id: int, result_id: str, *, lock: bool = False) -> BinaryChangeResult:
    row = await records.get_history(db, user_id, result_id, lock=lock)
    if row is None:
        raise BinaryTaskError(404, "未找到可修复的二值检测历史。", error_code="BINARY_REPAIR_HISTORY_NOT_FOUND",
                              resubmission_allowed=False)
    return row


async def _replay(
    db: AsyncSession, user_id: int, result_id: str, request_id: UUID,
    previous: tuple[BinaryChangeRepair, InferenceJob],
) -> BinaryRepairStatus:
    repair, job = previous
    if repair.result_id != result_id:
        raise BinaryTaskError(409, "这次修复编号已用于另一条二值检测历史。", error_code="REQUEST_ID_CONFLICT")
    row = await get_inference_result(db, result_id)
    if row is None:
        raise BinaryTaskError(410, "这次修复对应的二值检测历史已删除。",
                              request_id=str(request_id), error_code="BINARY_REPAIR_HISTORY_DELETED")
    if row.user_id != user_id or row.succeeded_at is None:
        raise BinaryTaskError(404, "未找到可修复的二值检测历史。", error_code="BINARY_REPAIR_HISTORY_NOT_FOUND",
                              resubmission_allowed=False)
    return _status(repair, job, request_id)


async def get_request(db: AsyncSession, user_id: int, result_id: str, request_id: UUID) -> BinaryRepairStatus:
    previous = await records.get_request(db, user_id, request_id)
    if previous is None:
        await _history(db, user_id, result_id)
        raise BinaryTaskError(404, "尚未查到这次修复，请继续核对。", request_id=str(request_id),
                              error_code="BINARY_REPAIR_REQUEST_UNKNOWN", resubmission_allowed=True)
    return await _replay(db, user_id, result_id, request_id, previous)


async def submit(db: AsyncSession, user_id: int, result_id: str, request_id: UUID) -> BinaryRepairStatus:
    previous = await records.get_request(db, user_id, request_id)
    if previous is not None:
        return await _replay(db, user_id, result_id, request_id, previous)
    row = await _history(db, user_id, result_id)
    initial = await records.latest_repair(db, user_id, result_id)
    initial_id = initial[0].id if initial is not None else None
    initial_pending = initial is not None and initial[1].finished_at is None

    prepared: tuple[PreparedInput, ...] | None = None
    assets: VerifiedModelAssets | None = None
    rejection: BinaryTaskError | None = None
    inputs, model, artifact, identity = row.inputs, row.model, row.artifact, row.identity_sha256
    if not initial_pending:
        try:
            target = binary_artifact_path(binary_storage_root(), result_id)
            target_identity = await asyncio.to_thread(binary_target_signature, target)
            inspection = await asyncio.to_thread(inspect_saved_raster, result_id, artifact)
            _check_status(inspection.status)
            if await _restore_same_source_copy(db, row):
                _check_status("available")
            _require_evidence(inputs, model, artifact, identity)
            prepared = await _prepare_sources(db, user_id, inputs)
            catalog, version = await get_model_and_version(db, model["id"], version_id=model["version_id"])
            assets = await prepare_version_assets(db, catalog, version, "change-detection", exact=True)
        except BinaryTaskError as exc:
            rejection = exc
        except (OSError, BinaryRepairArtifactError):
            rejection = BinaryTaskError(409, "暂时无法读取成果文件，请重新检查。", error_code="BINARY_REPAIR_RECHECK")
    await db.rollback()
    await lock_account(db, user_id)
    previous = await records.get_request(db, user_id, request_id)
    if previous is not None:
        return await _replay(db, user_id, result_id, request_id, previous)
    row = await _history(db, user_id, result_id, lock=True)
    latest = await records.latest_repair(db, user_id, result_id)
    if latest is not None and (initial_pending or latest[0].id != initial_id or latest[1].finished_at is None):
        repair, job = latest
        records.add_repair_request(db, repair, request_id)
        status = _status(repair, job, request_id)
        await db.commit()
        return status
    if rejection is not None:
        raise rejection
    assert prepared is not None
    try:
        target_unchanged = await asyncio.to_thread(binary_target_signature, target) == target_identity
    except (OSError, BinaryRepairArtifactError):
        target_unchanged = False
    if not target_unchanged or (row.inputs, row.model, row.artifact, row.identity_sha256) != (inputs, model, artifact, identity):
        raise BinaryTaskError(409, "成果或校验资料已有变化，请重新检查。", error_code="BINARY_REPAIR_RECHECK")
    try:
        await lock_inputs(db, user_id, prepared)
    except (WorkflowNotFoundError, WorkflowInputError, WorkflowConflictError) as exc:
        raise BinaryTaskError(409, _INPUT_UNAVAILABLE, error_code="BINARY_REPAIR_INPUT_UNAVAILABLE") from exc
    resolved = await resolve_model(db, model["id"], assets, exact_version_id=model["version_id"], action="repair_original")
    if any(resolved[key] != model[key] for key in _MODEL_EVIDENCE):
        raise BinaryTaskError(409, "原模型版本的文件或参数已变化，无法按原条件修复。",
                              error_code="BINARY_REPAIR_MODEL_CHANGED")

    attempt = await accept_task(db, user_id=user_id, kind="binary_repair", business_id=result_id)
    repair = BinaryChangeRepair(id=uuid4().hex, user_id=user_id, result_id=result_id,
                                personal_task_id=attempt.task_id, primary_request_id=request_id)
    db.add(repair)
    await db.flush()
    job = add_job(db, model["version_id"], inputs[0]["path"], binary_repair_id=repair.id)
    attempt.inference_job_id = job.id
    records.add_repair_request(db, repair, request_id)
    await db.commit()
    return _status(repair, job, request_id)


async def stop_deleted_repairs(db: AsyncSession, user_id: int, result_ids: list[str]) -> None:
    now = datetime.now(timezone.utc)
    for job, task, attempt in await records.lock_processing_attempts(db, user_id, result_ids):
        if job.can_cancel_queued:
            job.cancel_queued(now)
            await finish_attempt(db, attempt, task, "CANCELLED", now, None)
        elif job.can_request_stop:
            job.request_stop(now)
            attempt.status = "STOPPING"
            attempt.stop_requested_at = now
            attempt.stop_pending_job_ids = [job.id]
