"""Accept a single-period identification and record its submission in the same transaction."""

import hashlib
import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.identification import requests, results
from crud.image.records import get_image_by_id
from crud.inference.jobs import cleanup_is_pending, get_classification_job
from crud.model.catalog import get_model_and_version
from crud.personal_tasks.attempts import current_identification_attempt, find_identification_attempt
from models.classification_results import ClassificationResult
from models.identification_requests import IdentificationRequest
from models.inference_jobs import InferenceJob
from models.personal_tasks import PersonalTask
from schemas.identification.contracts import IdentificationSelection, RetryIdentificationResultRequest
from services.identification.errors import (
    IdentificationBusyError, IdentificationConflictError, IdentificationError, IdentificationInvalidError, IdentificationNotFoundError,
)
from services.identification.submissions import classification_identity, prepare_classifications
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import lock_inputs, prepare_inputs
from services.model.availability import VersionAction, assess_version, inspect_version
from services.model.storage import get_model_asset_store
from services.personal_tasks.attempts import accept_task

if TYPE_CHECKING:
    from services.inference.queue import QueuedInferenceRuntime


_PERMANENT_INPUT_REJECTIONS = {
    "INPUT_CONTENT_CHANGED", "INPUT_MASK_CHANGED", "INPUT_VERSION_UNAVAILABLE",
    "MODEL_NO_CURRENT_VERSION", "MODEL_VERSION_NOT_FOUND", "MODEL_VERSION_OFFLINE", "MODEL_VERSION_UNAVAILABLE",
}


def _fingerprint(values: dict) -> str:
    data = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


async def _lock_account(db: AsyncSession, user_id: int) -> None:
    if await get_user_by_id(db, user_id, lock=True) is None:
        raise IdentificationNotFoundError("未找到当前账号，无法提交识别任务，请重新登录")


def deleted_submission(request_id: UUID) -> IdentificationConflictError:
    return IdentificationConflictError(
        "这次提交对应的识别记录已删除", request_id=str(request_id), error_code="IDENTIFICATION_REQUEST_DELETED",
    )


async def rejection_error(
    db: AsyncSession, receipt: IdentificationRequest, *, verify_inputs: bool = False,
) -> IdentificationConflictError:
    rejection = receipt.rejection
    assert rejection is not None
    data = {"request_id": str(receipt.request_id), "resubmission_allowed": False}
    if "job_id" not in rejection:
        return IdentificationConflictError(rejection["message"], error_code=rejection["error_code"], **data)
    if await cleanup_is_pending(db, rejection["job_id"]):
        return IdentificationConflictError(
            rejection["message"], error_code="IDENTIFICATION_REQUEST_NOT_ACCEPTED", **data,
        )

    image = await get_image_by_id(db, rejection["image_id"], receipt.user_id)
    if image is None or not image.img_path or (
        rejection["content_version"] is not None and image.content_version != rejection["content_version"]
    ):
        return IdentificationConflictError(
            "原提交使用的影像已更新或不可用，请核对后新建任务", error_code="INPUT_VERSION_UNAVAILABLE", **data,
        )
    action = rejection["action"]
    exact = action != "new_task"
    model, version = await get_model_and_version(
        db, rejection["model_id"], version_id=rejection["version_id"] if exact else None,
    )
    decision = (await inspect_version(model, version, "land-cover", get_model_asset_store(), exact=exact)
                if verify_inputs else assess_version(model, version, "land-cover", exact=exact))
    if version is None or version.id != rejection["version_id"] or decision.rejection_for(action) is not None:
        return IdentificationConflictError(
            "原提交使用的模型版本已更新或不可用，请核对后新建任务", error_code="INPUT_VERSION_UNAVAILABLE", **data,
        )
    if verify_inputs:
        try:
            (source,) = await prepare_inputs(
                db, receipt.user_id, (rejection["image_id"],), expected_content_versions=(rejection["content_version"],),
            )
            original_images = (rejection["source_sha256"], rejection["mask_sha256"])
            unchanged = (source.sha256, source.mask_sha256) == original_images
        except (WorkflowNotFoundError, WorkflowInputError, WorkflowConflictError):
            unchanged = False
        if not unchanged:
            return IdentificationConflictError(
                "原提交使用的影像已更新或不可用，请核对后新建任务", error_code="INPUT_VERSION_UNAVAILABLE", **data,
            )
    data["resubmission_allowed"] = True
    return IdentificationConflictError(
        "这次提交尚未受理，清理已完成，可以使用原编号补交一次", error_code="IDENTIFICATION_REQUEST_NOT_ACCEPTED", **data,
    )


async def _replay(
    db: AsyncSession, receipt: IdentificationRequest, fingerprint: str,
) -> tuple[ClassificationResult, InferenceJob | None] | None:
    if receipt.fingerprint is None:
        raise deleted_submission(receipt.request_id)
    if receipt.fingerprint != fingerprint:
        raise IdentificationConflictError(
            "这次提交编号对应另一组识别输入，请核对原任务后重新提交",
            request_id=str(receipt.request_id), error_code="REQUEST_ID_CONFLICT",
        )
    if receipt.result_id is None:
        rejection = await rejection_error(db, receipt)
        if rejection.data["resubmission_allowed"]:
            return None
        raise rejection
    row = await results.get_result_by_id(db, receipt.result_id, receipt.user_id)
    if row is None:
        raise deleted_submission(receipt.request_id)
    return row, await get_classification_job(db, row.id)


async def _retry_reference(
    db: AsyncSession, user_id: int, result_id: str, retry: RetryIdentificationResultRequest, *, lock_job: bool = False,
) -> tuple[PersonalTask, ClassificationResult]:
    current = await current_identification_attempt(db, user_id, retry.task_id)
    original = await results.get_result_by_id(db, result_id, user_id)
    if current is None or original is None:
        raise IdentificationNotFoundError("未找到这项识别任务，请到个人任务核对")
    task, attempt = current
    if attempt.attempt_no != retry.attempt_no or attempt.business_id != result_id:
        raise IdentificationConflictError(
            "这项识别任务已有新的尝试，请先核对它的最新状态",
            error_code="IDENTIFICATION_ATTEMPT_CHANGED", request_id=str(retry.request_id),
        )
    job = await get_classification_job(db, result_id, lock=lock_job)
    if lock_job and job is not None and job.cleanup_pending:
        raise IdentificationBusyError("原识别任务的临时文件尚未清理，请稍后核对", blocking_job_id=job.id)
    if (task.legacy_unverified or attempt.status not in ("FAILED", "TIMEOUT") or original.status != "FAILED"
            or (job is not None and not job.has_failed)):
        raise IdentificationConflictError(
            "这项识别任务尚不能重试，请核对最新状态和清理进度",
            error_code="IDENTIFICATION_NOT_RETRYABLE", request_id=str(retry.request_id),
        )
    return task, original


async def retry_result(
    db: AsyncSession, runtime: "QueuedInferenceRuntime", user_id: int, result_id: str, retry: RetryIdentificationResultRequest,
) -> tuple[ClassificationResult, InferenceJob | None]:
    return await submit(db, runtime, None, None, user_id, retry=(result_id, retry))


async def submit(
    db: AsyncSession, runtime: "QueuedInferenceRuntime", image_id: int | None, model_id: int | None, user_id: int, *,
    repair_result_id: str | None = None, selection: IdentificationSelection | None = None,
    retry: tuple[str, RetryIdentificationResultRequest] | None = None,
) -> tuple[ClassificationResult, InferenceJob | None]:
    selected = selection.model_dump(
        include={"image_id", "model_id", "image_content_version", "selected_model_version_id", "selected_model_version"},
        exclude_none=True,
    ) if selection is not None else {}
    request_id = selection.request_id if selection is not None else None
    values = {**selected, "repair_result_id": repair_result_id}
    if retry is not None:
        retry_result_id, retry_payload = retry
        request_id = retry_payload.request_id
        values = {"retry_of": retry_result_id, "task_id": retry_payload.task_id, "attempt_no": retry_payload.attempt_no}
    fingerprint = _fingerprint(values) if request_id is not None else None
    if request_id is not None and await requests.get_request(db, user_id, request_id) is not None:
        await _lock_account(db, user_id)
        receipt = await requests.get_request(db, user_id, request_id)
        assert receipt is not None and fingerprint is not None
        replay = await _replay(db, receipt, fingerprint)
        if replay is not None:
            return replay
        await db.rollback()
    try:
        return await _accept(db, runtime, image_id, model_id, user_id, selected, request_id, fingerprint,
                             repair_result_id=repair_result_id, retry=retry)
    except IdentificationError as exc:
        if request_id is None or "resubmission_allowed" in exc.data or exc.data.get("error_code") in (
            "REQUEST_ID_CONFLICT", "IDENTIFICATION_REQUEST_DELETED",
        ):
            raise
        # A concurrent copy may have committed while this one was preparing the original files.
        await db.rollback()
        await _lock_account(db, user_id)
        receipt = await requests.get_request(db, user_id, request_id)
        assert fingerprint is not None
        if receipt is None:
            error_code = exc.data.get("error_code")
            if not isinstance(exc, IdentificationConflictError) or error_code not in _PERMANENT_INPUT_REJECTIONS:
                raise
            receipt = requests.add_request(db, user_id, request_id, fingerprint)
            if retry is not None:
                receipt.task_id = retry[1].task_id
        else:
            replay = await _replay(db, receipt, fingerprint)
            if replay is not None:
                return replay
            error_code = "INPUT_VERSION_UNAVAILABLE"
        receipt.rejection = {
            "message": str(exc), "error_code": error_code,
        }
        await db.commit()
        raise await rejection_error(db, receipt) from exc


async def _accept(
    db: AsyncSession, runtime: "QueuedInferenceRuntime", image_id: int | None, model_id: int | None, user_id: int,
    selected: dict, request_id: UUID | None, fingerprint: str | None, *, repair_result_id: str | None,
    retry: tuple[str, RetryIdentificationResultRequest] | None,
) -> tuple[ClassificationResult, InferenceJob | None]:
    receipt = None

    action: VersionAction = "new_task"
    original_identity = None
    expected_content_version = selected.get("image_content_version")
    version_id = None
    if retry is not None:
        _, original = await _retry_reference(db, user_id, *retry)
        snapshot = original.source_snapshot or {}
        model_snapshot = snapshot.get("model", {})
        image_id = cast(int | None, original.source_image_id)
        model_id, version_id = model_snapshot.get("id"), model_snapshot.get("version_id")
        if image_id is None:
            raise IdentificationConflictError("原影像文件已不可用，无法重试", error_code="INPUT_VERSION_UNAVAILABLE")
        if model_id is None or version_id is None:
            raise IdentificationConflictError("无法核实原识别模型版本，请选择当前版本新建任务", error_code="MODEL_VERSION_NOT_FOUND")
        original_identity = original.identity_sha256
        expected_content_version = snapshot.get("image_content_version")
        selected.update(selected_model_version_id=version_id, selected_model_version=model_snapshot.get("version"))
        action = "retry_original"
    assert image_id is not None and model_id is not None
    try:
        prepared = await prepare_inputs(
            db, user_id, (image_id,), expected_content_versions=(expected_content_version,),
        )
        if repair_result_id is not None:
            repair_source = await results.get_result_by_id(db, repair_result_id, user_id)
            if repair_source is None:
                raise IdentificationNotFoundError("未找到要补回文件的原识别结果")
            model_snapshot = (repair_source.source_snapshot or {}).get("model", {})
            version_id = model_snapshot.get("version_id")
            if (repair_source.source_image_id != image_id or model_snapshot.get("id") != model_id
                    or version_id is None or repair_source.status != "SUCCEEDED"):
                raise IdentificationConflictError("无法核实原识别使用的影像和模型版本，请核对历史资料")
            action = "repair_original"
        for resolution_pass in range(2):
            preparation = await prepare_classifications(db, user_id, model_id, prepared, version_id=version_id)
            await _lock_account(db, user_id)
            if request_id is not None:
                receipt = await requests.get_request(db, user_id, request_id)
                if receipt is not None:
                    assert fingerprint is not None
                    replay = await _replay(db, receipt, fingerprint)
                    if replay is not None:
                        return replay
            (image,) = await lock_inputs(db, user_id, prepared)
            try:
                model, version = await runtime.resolve_model(
                    db, model_id, preparation, version_id=version_id, action=action,
                )
            except IdentificationConflictError as exc:
                if not (resolution_pass == 0 and request_id is not None and receipt is None and action == "new_task"
                        and preparation.version_id is not None and exc.data.get("error_code") == "INPUT_VERSION_UNAVAILABLE"):
                    raise
                # Resolve and verify the new current version outside the account and model locks.
                await db.rollback()
                continue
            break
    except WorkflowNotFoundError as exc:
        raise IdentificationNotFoundError(str(exc)) from exc
    except WorkflowInputError as exc:
        raise IdentificationInvalidError(str(exc)) from exc
    except WorkflowConflictError as exc:
        raise IdentificationConflictError(str(exc), **exc.data) from exc

    await results.lock_classification_staging(db, user_id)
    task = None
    source = prepared[0]
    identity = classification_identity(user_id, source.sha256, version, mask_sha256=source.mask_sha256).sha256()
    if receipt is not None:
        rejection = receipt.rejection
        assert rejection is not None
        if identity != rejection["identity"] or source.content_version != rejection["content_version"]:
            message = "原提交的影像或模型文件已更新，请核对后新建任务"
            receipt.rejection = {"message": message, "error_code": "INPUT_VERSION_UNAVAILABLE"}
            await db.commit()
            raise IdentificationConflictError(
                message, error_code="INPUT_VERSION_UNAVAILABLE", request_id=str(receipt.request_id), resubmission_allowed=False,
            )
    try:
        if retry is not None:
            task, _ = await _retry_reference(db, user_id, *retry, lock_job=True)
            if identity != original_identity:
                raise IdentificationConflictError(
                    "原任务使用的影像或模型文件已更新，请核对后新建任务", error_code="INPUT_VERSION_UNAVAILABLE",
                )
        staged = await runtime.stage(
            db, image, model, version, user_id, source, preparation, repair_result_id=repair_result_id,
            for_identification=True,
        )
    except IdentificationBusyError as exc:
        if request_id is None or exc.blocking_job_id is None:
            raise
        assert fingerprint is not None
        if receipt is None:
            receipt = requests.add_request(db, user_id, request_id, fingerprint)
            if retry is not None:
                receipt.task_id = retry[1].task_id
            receipt.rejection = {
                "job_id": exc.blocking_job_id, "message": str(exc), "identity": identity,
                "content_version": source.content_version, "image_id": image.id, "model_id": model.id,
                "version_id": version.id, "action": action, "source_sha256": source.sha256, "mask_sha256": source.mask_sha256,
            }
        else:
            receipt.rejection = {
                "message": "原提交补交后仍未受理，请核对最新资料后手动发起", "error_code": "IDENTIFICATION_RESUBMISSION_EXHAUSTED",
            }
        error = await rejection_error(db, receipt)
        await db.commit()
        raise error from exc
    row, job = staged.result, staged.job
    if staged.disposition == "CREATED":
        job.created_at = datetime.now(timezone.utc)
    matched = await find_identification_attempt(db, user_id, row.id) if task is None and not staged.created_result else None
    if matched is None:
        reused = staged.disposition == "REUSED"
        attempt = await accept_task(
            db, user_id=user_id, kind="identification", business_id=row.id, inference_job_id=job.id,
            task=task, status="SUCCEEDED" if reused else "PROCESSING", notify=not reused,
        )
    else:
        attempt = matched
    if request_id is not None:
        assert fingerprint is not None
        primary = await requests.request_for_attempt(db, user_id, attempt.task_id, attempt.attempt_no) if matched is not None else None
        if receipt is None:
            receipt = requests.add_request(db, user_id, request_id, fingerprint)
        receipt.result_id = row.id
        receipt.task_id = attempt.task_id
        receipt.attempt_no = attempt.attempt_no
        receipt.is_primary = primary is None
        receipt.selection = {
            "image_content_version": source.content_version,
            "selected_model_version_id": selected.get("selected_model_version_id"),
            "selected_model_version": selected.get("selected_model_version"),
        }
        receipt.rejection = None
    await db.commit()
    return row, job
