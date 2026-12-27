import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.change import results as crud_results
from crud.identification.results import lock_classification_staging
from crud.personal_tasks.attempts import find_task_for_result
from models.change_results import ChangeRequest, ChangeResult, DELETED_REQUEST_FINGERPRINT
from schemas.change.contracts import CreateChangeResultRequest, RetryChangeResultRequest
from schemas.change.status import FAILED
from schemas.change.errors import (
    CHANGE_RESULT_DELETED,
    CHANGE_RESULT_NOT_RETRYABLE,
    INPUT_VERSION_UNAVAILABLE,
    REQUEST_ID_CONFLICT,
)
from services.change.errors import (
    ChangeResultError, deleted_submission, submission_rejection, temporarily_rejected_submission, unbound_submission_error,
)
from services.change.orchestration import schedule_change_orchestration
from services.change.results import get_current_submission, serialize_request
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowInputFileMissingError, WorkflowNotFoundError
from services.image.inputs import PreparedInput, lock_inputs, prepare_inputs
from services.identification.errors import IdentificationConflictError, IdentificationInvalidError, IdentificationNotFoundError
from services.identification.submissions import ClassificationPreparation, image_snapshot, prepare_classifications
from schemas.change.versions import (
    CALCULATION_VERSION as ANALYSIS_CALCULATION_VERSION,
    GRID_POLICY_VERSION as ANALYSIS_GRID_POLICY_VERSION,
)
from services.inference.queue import QueuedInferenceRuntime
from services.personal_tasks.attempts import accept_task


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


async def _submitted_registry_inputs(
    db: AsyncSession, user_id: int, model_id: int, prepared: tuple[PreparedInput, ...],
    runtime: QueuedInferenceRuntime, preparation: ClassificationPreparation, *, version_id: int | None = None,
) -> tuple[dict, tuple[str, str]]:
    try:
        before, after = await lock_inputs(db, user_id, prepared)
    except WorkflowNotFoundError as exc:
        raise _InvalidSubmissionInputs(404, str(exc)) from exc
    except WorkflowConflictError as exc:
        raise ChangeResultError(409, str(exc)) from exc
    try:
        model, version = await runtime.resolve_model(
            db, model_id, preparation, version_id=version_id, action="retry_original" if version_id is not None else "new_task",
        )
    except IdentificationConflictError as exc:
        if exc.data["error_code"] == INPUT_VERSION_UNAVAILABLE:
            raise
        raise _InvalidSubmissionInputs(409, str(exc), error_code=exc.data["error_code"]) from exc
    except IdentificationInvalidError as exc:
        raise _InvalidSubmissionInputs(422, str(exc), error_code=exc.data["error_code"]) from exc
    await lock_classification_staging(db, user_id)
    before_staged = await runtime.stage(db, before, model, version, user_id, prepared[0], preparation)
    after_staged = await runtime.stage(db, after, model, version, user_id, prepared[1], preparation)
    before_result, after_result = before_staged.result, after_staged.result
    return {
        "before_image_id": before.id,
        "after_image_id": after.id,
        "model_id": model.id,
        "snapshot_metadata": {"before": image_snapshot(before), "after": image_snapshot(after)},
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
    }, (before_staged.disposition, after_staged.disposition)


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
    binding: ChangeRequest
    should_start: bool
    request_conflict: bool = False


class _PreparationRace(Exception):
    """The competing result finished before the submission could reuse it."""


class _InvalidSubmissionInputs(ChangeResultError):
    def __init__(self, status: int, message: str, *, error_code: str = INPUT_VERSION_UNAVAILABLE):
        super().__init__(status, message, {"error_code": error_code})


@dataclass(frozen=True)
class _RetrySource:
    request_id: str
    result_id: int
    submitted_inputs: dict
    before_result_id: str | None
    before_identity_sha256: str | None
    after_result_id: str | None
    after_identity_sha256: str | None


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
    unaccepted_input_hash: str | None = None,
) -> SubmissionClaim:
    binding = await crud_results.get_request_binding(db, request_id, user_id)
    if binding is not None:
        if binding.unaccepted_inputs_sha256 is None:
            return await _existing_claim(db, binding, request_fingerprint)
        if binding.unaccepted_inputs_sha256 != unaccepted_input_hash:
            raise _request_conflict(request_id)

    staged_ids = [submitted_inputs.get(period, {}).get("result_id") for period in ("before", "after")]
    await crud_results.lock_classification_sources(
        db, user_id, (*staged_ids, before_result_id, after_result_id), staged=True,
    )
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
    if row is None:
        # The competing result may finish between the insert conflict and this lookup.
        raise _PreparationRace

    if binding is not None:
        crud_results.bind_resubmitted_request(binding, row.id, period_sources)
        return SubmissionClaim(row=row, binding=binding, should_start=created is not None)

    binding = await crud_results.try_insert_request_binding(
        db,
        user_id=user_id,
        request_id=request_id,
        request_fingerprint=request_fingerprint,
        change_result_id=row.id,
        retry_of_request_id=retry_of_request_id,
        before_source=period_sources[0],
        after_source=period_sources[1],
    )
    if binding is None:
        binding = await crud_results.get_request_binding(db, request_id, user_id)
        return await _existing_claim(db, binding, request_fingerprint)
    return SubmissionClaim(row=row, binding=binding, should_start=created is not None)


async def _existing_claim(db: AsyncSession, binding, request_fingerprint: str) -> SubmissionClaim:
    if binding.change_result_id is None:
        raise unbound_submission_error(binding)
    return SubmissionClaim(
        row=await crud_results.get_by_id(db, binding.change_result_id),
        binding=binding,
        should_start=False,
        request_conflict=binding.request_fingerprint != request_fingerprint,
    )


async def _claim(
    db: AsyncSession,
    *,
    request_id: str,
    request_fingerprint: str,
    user_id: int,
    model_id: int,
    prepared: tuple[PreparedInput, ...],
    preparation: ClassificationPreparation,
    runtime: QueuedInferenceRuntime,
    unaccepted_input_hash: str | None,
    retry: _RetrySource | None,
) -> dict:
    owner = f"{uuid4().hex}"
    try:
        async with db.begin_nested():
            version_id = retry.submitted_inputs["model"]["version_id"] if retry is not None else None
            submitted, period_sources = await _submitted_registry_inputs(
                db, user_id, model_id, prepared, runtime, preparation, version_id=version_id,
            )
            staged_hash = _canonical_sha256({
                "model_version_id": submitted["model"]["version_id"],
                "before_identity_sha256": submitted["before"]["identity_sha256"],
                "after_identity_sha256": submitted["after"]["identity_sha256"],
            })
            if unaccepted_input_hash is not None and staged_hash != unaccepted_input_hash:
                raise _InvalidSubmissionInputs(
                    409, "原影像内容或模型版本已更新。请核对最新资料，再开始新的检测。",
                )
            if retry is not None:
                original_inputs = retry.submitted_inputs
                if any(submitted[period]["identity_sha256"] != original_inputs[period]["identity_sha256"]
                       for period in ("before", "after")):
                    raise _InvalidSubmissionInputs(409, "原任务使用的影像已更新。请核对更新后的影像，再开始新的检测。")
                submitted = {**original_inputs, "before": submitted["before"], "after": submitted["after"]}
            claim = await claim_submission(
                db,
                request_id=request_id,
                request_fingerprint=request_fingerprint,
                preparation_key=_preparation_key(user_id, submitted),
                submitted_inputs=submitted,
                user_id=user_id,
                owner=owner,
                now=_now(),
                retry_of_request_id=retry.request_id if retry is not None else None,
                period_sources=period_sources,
                before_result_id=retry.before_result_id if retry is not None else None,
                before_identity_sha256=retry.before_identity_sha256 if retry is not None else None,
                after_result_id=retry.after_result_id if retry is not None else None,
                after_identity_sha256=retry.after_identity_sha256 if retry is not None else None,
                unaccepted_input_hash=unaccepted_input_hash,
            )
    except _PreparationRace:
        # The savepoint rolls back staged jobs while the account lock protects the rejection record.
        if unaccepted_input_hash is None:
            await crud_results.try_insert_request_binding(
                db, user_id=user_id, request_id=request_id, request_fingerprint=request_fingerprint,
                change_result_id=None, retry_of_request_id=retry.request_id if retry is not None else None,
                before_source=None, after_source=None,
                unaccepted_inputs_sha256=staged_hash,
            )
        await db.commit()
        raise temporarily_rejected_submission(request_id)
    except crud_results.ClassificationSourceUnavailable as exc:
        raise ChangeResultError(409, str(exc), {"request_id": request_id, "error_code": INPUT_VERSION_UNAVAILABLE}) from exc
    except IdentificationNotFoundError as exc:
        raise _InvalidSubmissionInputs(404, str(exc)) from exc
    except IdentificationConflictError as exc:
        raise ChangeResultError(409, str(exc), exc.data) from exc
    except IdentificationInvalidError as exc:
        raise _InvalidSubmissionInputs(422, str(exc)) from exc
    if claim.request_conflict:
        raise _request_conflict(request_id)
    if claim.should_start:
        task = None
        if retry is not None:
            task = await find_task_for_result(db, user_id, "classification_change", str(retry.result_id))
        await accept_task(db, user_id=user_id, kind="classification_change", business_id=str(claim.row.id), task=task)
    await db.commit()
    if claim.should_start:
        schedule_change_orchestration(
            claim.row.id,
            user_id,
            claim.row.lease_owner,
        )
    return await serialize_request(db, claim.row, request_id, claim.binding)


def _request_conflict(request_id: str) -> ChangeResultError:
    return ChangeResultError(
        409, "这次提交对应另一组影像或模型，当前选择未提交。请核对当前选择，再开始新的检测。",
        {"request_id": request_id, "error_code": REQUEST_ID_CONFLICT},
    )


async def _prepare_change_inputs(
    db: AsyncSession, user_id: int, payload: CreateChangeResultRequest,
) -> tuple[PreparedInput, ...]:
    if payload.before_image_id == payload.after_image_id:
        raise _InvalidSubmissionInputs(422, "请选择两条不同的影像记录")
    try:
        return await prepare_inputs(db, user_id, (payload.before_image_id, payload.after_image_id))
    except WorkflowNotFoundError as exc:
        raise _InvalidSubmissionInputs(404, str(exc)) from exc
    except WorkflowInputFileMissingError as exc:
        raise _InvalidSubmissionInputs(422, str(exc)) from exc
    except WorkflowInputError as exc:
        raise ChangeResultError(422, str(exc)) from exc
    except WorkflowConflictError as exc:
        raise ChangeResultError(409, str(exc)) from exc


async def _lock_and_replay_submission(
    db: AsyncSession, user_id: int, request_id: str, *, payload: CreateChangeResultRequest | None = None,
    retry_of_request_id: str | None = None, before_preparation: bool = False,
) -> tuple[dict | None, str | None]:
    if before_preparation and not await crud_results.has_request_record(db, request_id, user_id):
        return None, None
    if await get_user_by_id(db, user_id, lock=True) is None:
        raise ChangeResultError(404, "未找到当前账号，无法提交检测任务，请重新登录")
    bound = await crud_results.get_bound_submission(db, request_id, user_id, lock=True)
    if bound is None:
        binding = await crud_results.get_request_binding(db, request_id, user_id)
        if binding is not None and binding.change_result_id is None:
            if binding.request_fingerprint == DELETED_REQUEST_FINGERPRINT:
                raise deleted_submission(request_id)
            if (
                binding.retry_of_request_id != retry_of_request_id
                or (payload is not None and binding.request_fingerprint != _request_fingerprint(payload))
            ):
                raise _request_conflict(request_id)
            pending_hash = binding.unaccepted_inputs_sha256
            if pending_hash is None:
                raise unbound_submission_error(binding)
            if before_preparation:
                await db.rollback()
            return None, pending_hash
        if await crud_results.has_merged_request(db, request_id, user_id):
            raise deleted_submission(request_id)
        # Release the account before preparing inputs if history deletion won the race.
        if before_preparation:
            await db.rollback()
        return None, None
    binding, row = bound
    assert row is not None  # The locked lookup joins only live results.
    if row.phase == "MERGED":
        raise deleted_submission(request_id)
    if binding.retry_of_request_id != retry_of_request_id:
        raise _request_conflict(request_id)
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
    await db.commit()
    return await serialize_request(db, row, request_id, binding), None


async def _prepare_and_claim(
    db: AsyncSession, user_id: int, payload: CreateChangeResultRequest, runtime: QueuedInferenceRuntime,
    *, retry: _RetrySource | None = None,
) -> dict:
    request_id = str(payload.request_id)
    retry_of_request_id = retry.request_id if retry is not None else None
    try:
        prepared: tuple[PreparedInput, ...] | ChangeResultError = await _prepare_change_inputs(db, user_id, payload)
        version_id = retry.submitted_inputs["model"]["version_id"] if retry is not None else None
        preparation = await prepare_classifications(db, user_id, payload.model_id, prepared, version_id=version_id)
    except ChangeResultError as exc:
        prepared = exc
    replay, pending_hash = await _lock_and_replay_submission(
        db, user_id, request_id, payload=payload, retry_of_request_id=retry_of_request_id,
    )
    if replay is not None:
        return replay
    if retry_of_request_id is not None:
        _, current = await crud_results.get_request_submission(db, retry_of_request_id, user_id, refresh=True)
        if current is None:
            raise deleted_submission(request_id)
    request_fingerprint = _request_fingerprint(payload)
    try:
        if isinstance(prepared, ChangeResultError):
            raise prepared
        return await _claim(
            db, request_id=request_id, request_fingerprint=request_fingerprint,
            user_id=user_id, model_id=payload.model_id, prepared=prepared, preparation=preparation, runtime=runtime,
            unaccepted_input_hash=pending_hash, retry=retry,
        )
    except _InvalidSubmissionInputs:
        if pending_hash is not None:
            await crud_results.disable_resubmission(db, user_id, request_id)
        else:
            await crud_results.try_insert_request_binding(
                db, user_id=user_id, request_id=request_id, request_fingerprint=request_fingerprint,
                change_result_id=None, retry_of_request_id=retry_of_request_id, before_source=None, after_source=None,
            )
        await db.commit()
        raise


async def create_change_result(
    db: AsyncSession,
    user_id: int,
    payload: CreateChangeResultRequest,
    runtime: QueuedInferenceRuntime,
) -> dict:
    request_id = str(payload.request_id)
    try:
        replay, _ = await _lock_and_replay_submission(db, user_id, request_id, payload=payload, before_preparation=True)
        if replay is not None:
            return replay
        return await _prepare_and_claim(db, user_id, payload, runtime)
    except ChangeResultError as exc:
        await db.rollback()
        rejection = submission_rejection(exc, request_id)
        if rejection is exc:
            raise
        raise rejection from exc


async def retry_change_result(
    db: AsyncSession,
    user_id: int,
    original_request_id: str,
    payload: RetryChangeResultRequest,
    runtime: QueuedInferenceRuntime,
) -> dict:
    new_request_id = str(payload.request_id)
    try:
        replay, _ = await _lock_and_replay_submission(
            db, user_id, new_request_id, retry_of_request_id=original_request_id, before_preparation=True,
        )
        if replay is not None:
            return replay
        if new_request_id == original_request_id:
            raise _request_conflict(new_request_id)

        try:
            _, row = await get_current_submission(db, original_request_id, user_id)
        except ChangeResultError as exc:
            error_code = exc.data.get("error_code") if exc.data is not None else None
            if error_code == CHANGE_RESULT_DELETED:
                raise deleted_submission(new_request_id) from exc
            if exc.data is not None and exc.data.get("submission_status") == "not_accepted":
                raise ChangeResultError(409, "原任务尚未受理，请先核对原提交。",
                                        {"error_code": CHANGE_RESULT_NOT_RETRYABLE}) from exc
            raise
        if row.status != FAILED:
            raise ChangeResultError(
                409, "只有失败的变化分析任务才能重试，请先查看原任务的状态",
                {"request_id": original_request_id, "error_code": CHANGE_RESULT_NOT_RETRYABLE},
            )
        submitted = dict(row.submitted_inputs)
        if "before" not in submitted or "after" not in submitted or "model" not in submitted:
            raise ChangeResultError(
                409, "原任务没有保存完整的影像和模型信息，无法直接重试。请重新选择影像和模型，开始新的检测。",
                {"request_id": original_request_id, "error_code": CHANGE_RESULT_NOT_RETRYABLE},
            )
        version_id = submitted["model"].get("version_id")
        if version_id is None:
            raise ChangeResultError(409, "原任务使用的模型版本已不可用。请选择可用的模型后重新检测。")
        retry_payload = CreateChangeResultRequest(
            request_id=payload.request_id, before_image_id=submitted["before_image_id"],
            after_image_id=submitted["after_image_id"], model_id=submitted["model_id"],
        )
        retry = _RetrySource(
            request_id=original_request_id, result_id=row.id, submitted_inputs=submitted,
            before_result_id=row.before_result_id, before_identity_sha256=row.before_identity_sha256,
            after_result_id=row.after_result_id, after_identity_sha256=row.after_identity_sha256,
        )
        return await _prepare_and_claim(db, user_id, retry_payload, runtime, retry=retry)
    except ChangeResultError as exc:
        await db.rollback()
        rejection = submission_rejection(exc, new_request_id)
        if rejection is exc:
            raise
        raise rejection from exc
