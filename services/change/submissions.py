import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.change import results as crud_results
from crud.identification.results import lock_classification_staging
from models.change_results import ChangeResult
from schemas.change.contracts import CreateChangeResultRequest, RetryChangeResultRequest
from schemas.change.status import FAILED
from schemas.change.errors import (
    CHANGE_RESULT_NOT_RETRYABLE,
    INPUT_VERSION_UNAVAILABLE,
    REQUEST_ID_CONFLICT,
)
from services.change.errors import ChangeResultError
from services.change.orchestration import schedule_change_orchestration
from services.change.results import get_current_result, serialize_request
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import PreparedInput, lock_inputs, prepare_inputs
from schemas.change.versions import (
    CALCULATION_VERSION as ANALYSIS_CALCULATION_VERSION,
    GRID_POLICY_VERSION as ANALYSIS_GRID_POLICY_VERSION,
)
from services.inference.queue import QueuedInferenceRuntime


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_sha256(payload: dict) -> str:
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _request_fingerprint(payload: CreateChangeResultRequest) -> str:
    return _canonical_sha256(
        {
            "before_image_id": payload.before_image_id,
            "after_image_id": payload.after_image_id,
            "model_id": payload.model_id,
        }
    )


def _snapshot_resolution(value) -> str | None:
    if value is None:
        return None
    return format(Decimal(str(value)).quantize(Decimal("0.0001")), "f")


def _snapshot_metadata(row) -> dict:
    return {
        "name": row.image_name,
        "capture_date": row.capture_date.isoformat() if row.capture_date is not None else None,
        "satellite": row.satellite,
        "resolution": _snapshot_resolution(row.resolution),
    }


async def _submitted_registry_inputs(
    db: AsyncSession, user_id: int, model_id: int, prepared: tuple[PreparedInput, ...],
    runtime: QueuedInferenceRuntime, *, version_id: int | None = None,
) -> tuple[dict, tuple[str, str]]:
    try:
        before, after = await lock_inputs(db, user_id, prepared)
    except WorkflowNotFoundError as exc:
        raise ChangeResultError(404, str(exc)) from exc
    except WorkflowConflictError as exc:
        raise ChangeResultError(409, str(exc)) from exc
    model, version = await runtime.resolve_model(db, model_id, version_id=version_id)
    await lock_classification_staging(db, user_id)
    before_result, _, before_source = await runtime.stage(db, before, model, version, user_id, prepared[0])
    after_result, _, after_source = await runtime.stage(db, after, model, version, user_id, prepared[1])
    return {
        "before_image_id": before.id,
        "after_image_id": after.id,
        "model_id": model.id,
        "snapshot_metadata": {"before": _snapshot_metadata(before), "after": _snapshot_metadata(after)},
        "before": {"result_id": before_result.id, "identity_sha256": before_result.identity_sha256},
        "after": {"result_id": after_result.id, "identity_sha256": after_result.identity_sha256},
        "model": {
            "id": model.id, "name": model.model_name,
            "version": version.version, "version_id": version.id,
        },
        "analysis_contract": {
            "calculation_version": ANALYSIS_CALCULATION_VERSION,
            "grid_policy_version": ANALYSIS_GRID_POLICY_VERSION,
        },
    }, (before_source, after_source)


def _preparation_key(user_id: int, submitted: dict) -> str:
    inputs = {
        key: value
        for key, value in submitted.items()
        if key != "snapshot_metadata"
    }
    return _canonical_sha256({"user_id": user_id, "inputs": inputs})


@dataclass(frozen=True)
class SubmissionClaim:
    row: ChangeResult
    should_start: bool
    request_conflict: bool = False


async def claim_submission(
    db: AsyncSession,
    *,
    request_id: str,
    request_fingerprint: str,
    preparation_key: str,
    submitted_inputs: dict,
    user_id: int,
    owner: str,
    now: datetime,
    retry_of_request_id: str | None = None,
    period_sources: tuple[str | None, str | None] = (None, None),
    before_result_id: str | None = None,
    before_identity_sha256: str | None = None,
    after_result_id: str | None = None,
    after_identity_sha256: str | None = None,
) -> SubmissionClaim:
    binding = await crud_results.get_request_binding(db, request_id, user_id)
    if binding is not None:
        return await _existing_claim(db, binding, request_fingerprint)

    staged_ids = [submitted_inputs.get(period, {}).get("result_id") for period in ("before", "after")]
    await crud_results.lock_classification_sources(
        db, user_id, (*staged_ids, before_result_id, after_result_id), staged=True,
    )
    for _ in range(2):
        created = await crud_results.try_insert_processing_result(
            db,
            request_id=request_id,
            preparation_key=preparation_key,
            submitted_inputs=submitted_inputs,
            source_model_id=None if "version_id" in submitted_inputs.get("model", {}) else submitted_inputs["model_id"],
            user_id=user_id,
            owner=owner,
            now=now,
            before_result_id=before_result_id,
            before_identity_sha256=before_identity_sha256,
            after_result_id=after_result_id,
            after_identity_sha256=after_identity_sha256,
        )
        row = created if created is not None else await crud_results.get_processing_result(db, user_id, preparation_key)
        # The existing request can finish between the INSERT conflict and the lookup.
        if row is not None:
            break
    else:
        raise ChangeResultError(409, "变化分析状态已更新，请重新提交")

    inserted_binding = await crud_results.try_insert_request_binding(
        db,
        user_id=user_id,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        change_result_id=row.id,
        retry_of_request_id=retry_of_request_id,
        before_source=period_sources[0],
        after_source=period_sources[1],
    )
    if not inserted_binding:
        binding = await crud_results.get_request_binding(db, request_id, user_id)
        return await _existing_claim(db, binding, request_fingerprint)
    return SubmissionClaim(row=row, should_start=created is not None)


async def _existing_claim(db: AsyncSession, binding, request_fingerprint: str) -> SubmissionClaim:
    return SubmissionClaim(
        row=await crud_results.get_by_id(db, binding.change_result_id),
        should_start=False,
        request_conflict=binding.request_fingerprint != request_fingerprint,
    )


async def _claim(
    db: AsyncSession,
    *,
    request_id: str,
    request_fingerprint: str,
    submitted: dict,
    user_id: int,
    period_sources: tuple[str, str],
    retry_of_request_id: str | None = None,
    before_result_id: str | None = None,
    before_identity_sha256: str | None = None,
    after_result_id: str | None = None,
    after_identity_sha256: str | None = None,
) -> ChangeResult:
    owner = f"{uuid4().hex}"
    try:
        claim = await claim_submission(
            db,
            request_id=request_id,
            request_fingerprint=request_fingerprint,
            preparation_key=_preparation_key(user_id, submitted),
            submitted_inputs=submitted,
            user_id=user_id,
            owner=owner,
            now=_now(),
            retry_of_request_id=retry_of_request_id,
            period_sources=period_sources,
            before_result_id=before_result_id,
            before_identity_sha256=before_identity_sha256,
            after_result_id=after_result_id,
            after_identity_sha256=after_identity_sha256,
        )
    except crud_results.ClassificationSourceUnavailable as exc:
        raise ChangeResultError(409, str(exc), {"request_id": request_id, "error_code": INPUT_VERSION_UNAVAILABLE}) from exc
    if claim.request_conflict:
        raise _request_conflict(request_id)
    await db.commit()
    if claim.should_start:
        schedule_change_orchestration(
            claim.row.id,
            user_id,
            claim.row.lease_owner,
        )
    return claim.row


def _request_conflict(request_id: str) -> ChangeResultError:
    return ChangeResultError(
        409, "request_id 已用于另一组变化分析输入",
        {"request_id": request_id, "error_code": REQUEST_ID_CONFLICT},
    )


async def _prepare_change_inputs(db: AsyncSession, user_id: int, payload: CreateChangeResultRequest):
    if payload.before_image_id == payload.after_image_id:
        raise ChangeResultError(422, "请选择两条不同的影像记录")
    try:
        return await prepare_inputs(db, user_id, (payload.before_image_id, payload.after_image_id))
    except WorkflowNotFoundError as exc:
        raise ChangeResultError(404, str(exc)) from exc
    except WorkflowInputError as exc:
        raise ChangeResultError(422, str(exc)) from exc
    except WorkflowConflictError as exc:
        raise ChangeResultError(409, str(exc)) from exc


async def _lock_and_replay_submission(
    db: AsyncSession, user_id: int, request_id: str, *, payload: CreateChangeResultRequest | None = None,
    retry_of_request_id: str | None = None, before_preparation: bool = False,
) -> ChangeResult | None:
    if before_preparation and not await crud_results.has_request_record(db, request_id, user_id):
        return None
    if await get_user_by_id(db, user_id, lock=True) is None:
        raise ChangeResultError(404, "用户不存在")
    bound = await crud_results.get_bound_submission(db, request_id, user_id, lock=True)
    if bound is None:
        if await crud_results.has_merged_request(db, request_id, user_id):
            raise ChangeResultError(
                409, "原请求的变化分析结果已删除，请使用新的 request_id 提交",
                {"request_id": request_id, "error_code": REQUEST_ID_CONFLICT},
            )
        # Release the account before preparing inputs if history deletion won the race.
        if before_preparation:
            await db.rollback()
        return None
    binding, row = bound
    if payload is not None:
        fingerprint = _request_fingerprint(payload)
        if binding.request_fingerprint != fingerprint:
            if not (
                binding.request_fingerprint.startswith("legacy:")
                and row.before_image_id == payload.before_image_id
                and row.after_image_id == payload.after_image_id
                and row.source_model_id == payload.model_id
            ):
                raise _request_conflict(request_id)
            crud_results.set_request_fingerprint(binding, fingerprint)
    elif binding.retry_of_request_id != retry_of_request_id:
        raise _request_conflict(request_id)
    await db.commit()
    return row


async def create_change_result(
    db: AsyncSession,
    user_id: int,
    payload: CreateChangeResultRequest,
    runtime: QueuedInferenceRuntime,
) -> dict:
    request_id = str(payload.request_id)
    try:
        replay = await _lock_and_replay_submission(db, user_id, request_id, payload=payload, before_preparation=True)
        if replay is not None:
            return await serialize_request(db, replay, request_id)
        prepared = await _prepare_change_inputs(db, user_id, payload)
        replay = await _lock_and_replay_submission(db, user_id, request_id, payload=payload)
        if replay is not None:
            return await serialize_request(db, replay, request_id)
        submitted, period_sources = await _submitted_registry_inputs(db, user_id, payload.model_id, prepared, runtime)
        row = await _claim(
            db, request_id=request_id, request_fingerprint=_request_fingerprint(payload),
            submitted=submitted, user_id=user_id, period_sources=period_sources,
        )
        return await serialize_request(db, row, request_id)
    except ChangeResultError:
        await db.rollback()
        raise


async def retry_change_result(
    db: AsyncSession,
    user_id: int,
    original_request_id: str,
    payload: RetryChangeResultRequest,
    runtime: QueuedInferenceRuntime,
) -> dict:
    new_request_id = str(payload.request_id)
    if new_request_id == original_request_id:
        raise ChangeResultError(
            409,
            "重试必须使用新的 request_id",
            {"request_id": original_request_id, "error_code": REQUEST_ID_CONFLICT},
        )
    try:
        replay = await _lock_and_replay_submission(
            db, user_id, new_request_id, retry_of_request_id=original_request_id, before_preparation=True,
        )
        if replay is not None:
            return await serialize_request(db, replay, new_request_id)

        row = await get_current_result(db, original_request_id, user_id)
        if row.status != FAILED:
            raise ChangeResultError(
                409, "只有失败的变化分析可以重试",
                {"request_id": original_request_id, "error_code": CHANGE_RESULT_NOT_RETRYABLE},
            )
        submitted = dict(row.submitted_inputs)
        if "before" not in submitted or "after" not in submitted or "model" not in submitted:
            raise ChangeResultError(
                409, "原任务没有可重试的冻结输入描述",
                {"request_id": original_request_id, "error_code": CHANGE_RESULT_NOT_RETRYABLE},
            )
        version_id = submitted["model"].get("version_id")
        if version_id is None:
            raise ChangeResultError(409, "原任务所用模型版本已不可用，请重新提交")
        retry_payload = CreateChangeResultRequest(
            request_id=payload.request_id, before_image_id=submitted["before_image_id"],
            after_image_id=submitted["after_image_id"], model_id=submitted["model_id"],
        )
        period_refs = {
            "before_result_id": row.before_result_id, "before_identity_sha256": row.before_identity_sha256,
            "after_result_id": row.after_result_id, "after_identity_sha256": row.after_identity_sha256,
        }
        prepared = await _prepare_change_inputs(db, user_id, retry_payload)
        replay = await _lock_and_replay_submission(db, user_id, new_request_id, retry_of_request_id=original_request_id)
        if replay is not None:
            return await serialize_request(db, replay, new_request_id)
        restaged, period_sources = await _submitted_registry_inputs(
            db, user_id, retry_payload.model_id, prepared, runtime, version_id=version_id,
        )
        if any(restaged[period]["identity_sha256"] != submitted[period]["identity_sha256"]
               for period in ("before", "after")):
            raise ChangeResultError(409, "原任务的影像内容已变化，请重新提交")
        submitted = {**submitted, "before": restaged["before"], "after": restaged["after"]}
        result = await _claim(
            db, request_id=new_request_id, request_fingerprint=_request_fingerprint(retry_payload),
            submitted=submitted, user_id=user_id, retry_of_request_id=original_request_id,
            period_sources=period_sources,
            **period_refs,
        )
        return await serialize_request(db, result, new_request_id)
    except ChangeResultError:
        await db.rollback()
        raise
