"""Admit binary detection with a stable input, version and submission identity."""

from collections.abc import Sequence
from datetime import datetime, timezone
from hashlib import sha256
import json
from typing import TypeAlias
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from crud.accounts.users import get_user_by_id
from crud.binary_change import requests, tasks as task_crud
from crud.model.catalog import get_model_and_version
from crud.personal_tasks.attempts import get_current_attempt, results_with_other_task
from models.binary_change_results import BinaryChangeRequest, BinaryChangeResult
from models.inference_jobs import InferenceJob
from models.personal_tasks import PersonalTask, PersonalTaskAttempt
from schemas.binary_change.contracts import CreateBinaryChangeTask, RetryBinaryChangeTask
from schemas.model.manifest import ModelManifest
from services.binary_change.artifacts import binary_artifact_path, binary_storage_root, inspect_binary_artifact
from services.binary_change.errors import BinaryTaskError
from services.binary_change.receipts import check_fingerprint, rejection_error, request_result, source_identity, temporarily_rejected
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import lock_inputs, prepare_inputs
from services.model.availability import prepare_version_assets, recheck_version
from services.model.storage import VerifiedModelAssets, get_model_asset_store
from services.personal_tasks.attempts import accept_task


BinaryTask: TypeAlias = tuple[BinaryChangeResult, InferenceJob]
Retry: TypeAlias = tuple[str, RetryBinaryChangeTask]


def _hash(values: object) -> str:
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


async def _lock_account(db: AsyncSession, user_id: int) -> None:
    if await get_user_by_id(db, user_id, lock=True) is None:
        raise BinaryTaskError(404, "未找到当前账号，请重新登录")


async def _resolve_model(
    db: AsyncSession, model_id: int, assets: VerifiedModelAssets | None, *, exact_version_id: int | None = None,
) -> dict:
    # Production switching, offlining and deletion take the same model lock.
    model, version = await get_model_and_version(db, model_id, version_id=exact_version_id, lock=True)
    if model is None:
        raise BinaryTaskError(404, "未找到所选模型，请重新选择检测模型", error_code="MODEL_VERSION_NOT_FOUND")
    exact = exact_version_id is not None
    decision = await recheck_version(model, version, "change-detection", get_model_asset_store(), assets, exact=exact)
    rejection = decision.rejection_for("retry_original" if exact else "new_task")
    if rejection is not None:
        status = 422 if rejection.code == "MODEL_VERSION_INCOMPATIBLE" else 409
        raise BinaryTaskError(status, rejection.message, error_code=rejection.code)
    assert version is not None
    return {
        "id": model.id,
        "name": model.model_name,
        "version_id": version.id,
        "version": version.version,
        "threshold": ModelManifest.model_validate(version.manifest).threshold,
        "package_sha256": version.package_sha256,
        "weight_sha256": version.weight_sha256,
        "code_config_sha256": version.code_config_sha256,
        "image_digest": version.image_digest,
    }


async def submit_binary_task(
    db: AsyncSession, user_id: int, payload: CreateBinaryChangeTask,
) -> BinaryTask:
    return await _submit(db, user_id, payload.request_id, selection=payload)


async def retry_binary_task(db: AsyncSession, user_id: int, result_id: str, payload: RetryBinaryChangeTask) -> BinaryTask:
    return await _submit(db, user_id, payload.request_id, retry=(result_id, payload))


async def _replay(db: AsyncSession, receipt: BinaryChangeRequest, fingerprint: str) -> BinaryTask | None:
    check_fingerprint(receipt, fingerprint)
    if receipt.rejection is not None:
        rejection = await rejection_error(db, receipt, verify_inputs=False)
        if rejection.data["resubmission_allowed"]:
            return None
        raise rejection
    matched = await request_result(db, receipt)
    await db.commit()
    return matched


async def _submit(
    db: AsyncSession, user_id: int, request_id: UUID | None, *,
    selection: CreateBinaryChangeTask | None = None, retry: Retry | None = None,
) -> BinaryTask:
    fingerprint = ""
    if request_id is not None:
        if retry is not None:
            fingerprint = _hash([retry[0], retry[1].personal_task_id, retry[1].expected_attempt_no])
        else:
            assert selection is not None
            fingerprint = _hash(selection.model_dump(exclude={"request_id"}))
        if await requests.get_request(db, user_id, request_id) is not None:
            await _lock_account(db, user_id)
            receipt = await requests.get_request(db, user_id, request_id)
            assert receipt is not None
            replay = await _replay(db, receipt, fingerprint)
            if replay is not None:
                return replay
            await db.rollback()
    try:
        return await _accept(db, user_id, request_id, fingerprint, selection, retry)
    except BinaryTaskError as exc:
        if request_id is None or "request_id" in exc.data:
            raise
        # Another copy may have committed while this copy was checking files.
        await db.rollback()
        await _lock_account(db, user_id)
        receipt = await requests.get_request(db, user_id, request_id)
        if receipt is not None:
            replay = await _replay(db, receipt, fingerprint)
            if replay is not None:
                return replay
        else:
            receipt = requests.add_request(db, user_id, request_id, fingerprint)
        if retry is not None:
            personal = await task_crud.task_for_result(db, user_id, retry[0], retry[1].personal_task_id)
            if personal is not None:
                receipt.personal_task_id = personal.id
        receipt.rejection = {"message": str(exc), "status": exc.status,
                             "data": {"error_code": "BINARY_REQUEST_REJECTED", **exc.data}}
        rejection = await rejection_error(db, receipt, verify_inputs=False)
        await db.commit()
        raise rejection from exc


async def _retry_target(
    db: AsyncSession, user_id: int, retry: Retry,
) -> tuple[PersonalTask, BinaryChangeResult, InferenceJob]:
    result_id, payload = retry
    personal = await task_crud.task_for_result(db, user_id, result_id, payload.personal_task_id)
    target = await task_crud.get_for_owner(db, user_id, result_id)
    if personal is None or target is None:
        raise BinaryTaskError(404, "未找到这项二值检测任务")
    current = await get_current_attempt(db, personal)
    if current.attempt_no != payload.expected_attempt_no or current.business_id != result_id:
        raise BinaryTaskError(409, "此任务已有新的尝试，请核对最新进度", error_code="BINARY_ATTEMPT_CHANGED")
    row, job = target
    if (personal.legacy_unverified or row.succeeded_at is not None or not job.has_failed
            or current.status not in ("FAILED", "TIMEOUT")):
        raise BinaryTaskError(409, "此任务当前无法重试，请核对最新进度", error_code="BINARY_NOT_RETRYABLE")
    return personal, row, job


async def _accept(
    db: AsyncSession, user_id: int, request_id: UUID | None, fingerprint: str,
    selection: CreateBinaryChangeTask | None, retry: Retry | None,
) -> BinaryTask:
    exact_version_id = None
    if retry is not None:
        _, old, _ = await _retry_target(db, user_id, retry)
        image_ids = tuple(source["id"] for source in old.inputs)
        content_versions = tuple(source.get("content_version") for source in old.inputs)
        model_id, exact_version_id = old.model["id"], old.model["version_id"]
    else:
        assert selection is not None
        image_ids = (selection.before_image_id, selection.after_image_id)
        content_versions = (selection.before_content_version, selection.after_content_version)
        model_id = selection.model_id
    if image_ids[0] == image_ids[1]:
        raise BinaryTaskError(422, "请选择两条不同的影像记录")

    receipt = None
    try:
        prepared = await prepare_inputs(db, user_id, image_ids, expected_content_versions=content_versions)
        # A switch between the file precheck and the catalog lock can require checking the new current version.
        for resolution in range(2):
            catalog, version = await get_model_and_version(db, model_id, version_id=exact_version_id)
            checked_version_id = version.id if version is not None else None
            assets = await prepare_version_assets(db, catalog, version, "change-detection", exact=retry is not None)
            await _lock_account(db, user_id)
            if request_id is not None:
                receipt = await requests.get_request(db, user_id, request_id)
                if receipt is not None:
                    replay = await _replay(db, receipt, fingerprint)
                    if replay is not None:
                        return replay
            images = await lock_inputs(db, user_id, prepared)
            try:
                model = await _resolve_model(db, model_id, assets, exact_version_id=exact_version_id)
            except BinaryTaskError as exc:
                if resolution or retry is not None or exc.data.get("error_code") != "MODEL_VERSION_UNAVAILABLE":
                    raise
                _, current = await get_model_and_version(db, model_id)
                if current is None or current.id == checked_version_id:
                    raise
                await db.rollback()
            else:
                break
        else:
            raise AssertionError("model resolution requires a snapshot")
    except WorkflowNotFoundError as exc:
        raise BinaryTaskError(404, str(exc)) from exc
    except WorkflowInputError as exc:
        raise BinaryTaskError(422, str(exc)) from exc
    except WorkflowConflictError as exc:
        raise BinaryTaskError(409, str(exc), **exc.data) from exc

    inputs = [{
        "id": source.image_id, "name": image.image_name,
        "capture_date": image.capture_date.isoformat() if image.capture_date is not None else None,
        "path": str(source.path), "sha256": source.sha256, "mask_sha256": source.mask_sha256,
        "content_version": source.content_version,
    } for image, source in zip(images, prepared, strict=True)]
    identity = _hash([*((source["id"], source["sha256"], source["mask_sha256"]) for source in inputs),
                      model["version_id"], model["threshold"]])
    sources = source_identity(prepared)
    pinned_model = [model_id, model["version_id"]]
    if receipt is not None:
        rejection = receipt.rejection
        assert rejection is not None
        if rejection["sources"] != sources or rejection["model"] != pinned_model:
            raise BinaryTaskError(409, "原提交使用的影像或模型已更新，请核对后新建任务",
                                  error_code="INPUT_VERSION_UNAVAILABLE")

    personal, original, original_job = None, None, None
    if retry is not None:
        personal, original, original_job = await _retry_target(db, user_id, retry)
        if (identity != original.identity_sha256
                or any(left["path"] != right["path"] for left, right in zip(original.inputs, inputs, strict=True))
                or any(model[key] != original.model[key] for key in (
                    "package_sha256", "weight_sha256", "code_config_sha256", "image_digest",
                ))):
            raise BinaryTaskError(409, "原任务使用的影像或模型文件已更新，请核对后新建任务",
                                  error_code="INPUT_VERSION_UNAVAILABLE")

    # The account lock serializes admissions and Worker outcomes. Reading a shared
    # job should not wait for the Worker to release its container cleanup lock.
    matching = await task_crud.matching_tasks(db, user_id, identity)
    reusable, blocker = await _find_match(matching, retry=retry is not None)
    if original_job is not None and original_job.cleanup_pending:
        reusable, blocker = None, original_job
    if reusable is None and blocker is not None:
        if request_id is None:
            # Compatibility for the pre-recovery endpoint with no submission number.
            return next((row, job) for row, job in matching if job.id == blocker.id)
        if receipt is None:
            receipt = requests.add_request(db, user_id, request_id, fingerprint)
            receipt.personal_task_id = personal.id if personal is not None else None
            receipt.rejection = {"job_id": blocker.id, "sources": sources, "model": pinned_model, "retry": retry is not None}
            if retry is not None:
                receipt.rejection.update(result_id=retry[0], attempt_no=retry[1].expected_attempt_no)
            await db.commit()
            raise temporarily_rejected(request_id, can_resubmit=False)
        raise BinaryTaskError(409, "这次提交补交后仍未受理，请核对后重新发起",
                              error_code="BINARY_RESUBMISSION_EXHAUSTED")

    attempt = None
    if reusable is not None:
        row, job = reusable
        if personal is None:
            attached = await task_crud.task_for_result(db, user_id, row.id, current_only=True)
            if attached is not None:
                attempt = await get_current_attempt(db, attached)
        if attempt is None:
            attempt = await accept_task(db, user_id=user_id, kind="binary_change", business_id=row.id,
                                        inference_job_id=job.id, task=personal,
                                        status="SUCCEEDED" if row.succeeded_at is not None else "PROCESSING", notify=False)
    else:
        shared = (original is not None and personal is not None and await results_with_other_task(
            db, user_id, "binary_change", {original.id}, except_task_id=personal.id,
        ))
        if original is not None and not shared:
            target = await task_crud.get_for_owner(db, user_id, original.id, lock=True)
            assert target is not None
            row, job = target
            task_crud.requeue_task(job, row)
        else:
            if original is not None:
                inputs, model = original.inputs, original.model
            row, job = task_crud.add_task(db, user_id, identity, inputs, model)
            job.created_at = datetime.now(timezone.utc)
        attempt = await accept_task(db, user_id=user_id, kind="binary_change", business_id=row.id,
                                    inference_job_id=job.id, task=personal)
    if request_id is not None:
        await _record_receipt(db, row, attempt, request_id, fingerprint, receipt, selection)
    await db.commit()
    return row, job


async def _find_match(matching: Sequence[BinaryTask], *, retry: bool) -> tuple[BinaryTask | None, InferenceJob | None]:
    active = blocker = None
    completed = []
    for row, job in matching:
        if row.succeeded_at is not None:
            completed.append((row, job))
        elif job.status in ("QUEUED", "RUNNING") and active is None:
            active = (row, job)
        elif job.cleanup_pending and blocker is None:
            blocker = job
    # Ordinary submission can return its only history without checking the file.
    if not retry and len(completed) == 1 and active is None:
        return completed[0], None
    # When a choice matters, check newer saved outputs first and stop at the first usable one.
    for row, job in reversed(completed):
        path = binary_artifact_path(binary_storage_root(), row.id)
        inspection = await run_in_threadpool(inspect_binary_artifact, path, row.artifact)
        if inspection.path is not None:
            return (row, job), None
    if not retry and active is None and completed:
        return completed[0], None
    return active, blocker


async def _record_receipt(
    db: AsyncSession, row: BinaryChangeResult, attempt: PersonalTaskAttempt, request_id: UUID, fingerprint: str,
    receipt: BinaryChangeRequest | None, selection: CreateBinaryChangeTask | None,
) -> None:
    primary = await requests.request_for_attempt(db, row.user_id, attempt.task_id, attempt.attempt_no)
    if receipt is None:
        receipt = requests.add_request(db, row.user_id, request_id, fingerprint)
    receipt.result_id, receipt.personal_task_id, receipt.attempt_no = row.id, attempt.task_id, attempt.attempt_no
    receipt.is_primary = primary is None
    receipt.selection = {"selected_version_id": selection.selected_version_id if selection is not None else None,
                         "selected_version": selection.selected_version if selection is not None else None}
    receipt.rejection = None
