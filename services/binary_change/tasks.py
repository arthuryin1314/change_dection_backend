"""Query binary tasks and show the latest attempt without hiding saved outputs."""

from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from crud.binary_change import requests, tasks as task_crud
from crud.image.records import get_image_by_id
from crud.model.catalog import get_model_and_version, get_version
from crud.personal_tasks.attempts import get_current_attempt, list_owned_task_attempts
from models.binary_change_results import BinaryChangeRequest, BinaryChangeResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModel, SystemModelVersion
from services.binary_change.errors import BinaryTaskError
from services.binary_change.receipts import request_result
from services.inference.errors import inference_failure_message
from services.inference.progress import get_wait_reason
from services.model.availability import VersionDecision, assess_version, inspect_version
from services.model.storage import get_model_asset_store
from services.personal_tasks.attempts import stop_progress


async def get_task(db: AsyncSession, user_id: int, task_id: str) -> tuple[BinaryChangeResult, InferenceJob]:
    task = await task_crud.get_for_owner(db, user_id, task_id)
    if task is None:
        raise BinaryTaskError(404, "暂未找到这次二值检测任务，请稍后到“变化历史”核对，先不要重复提交")
    return task


async def get_request(db: AsyncSession, user_id: int, request_id: UUID) -> dict:
    receipt = await requests.get_request(db, user_id, request_id)
    if receipt is None:
        raise BinaryTaskError(404, "尚未查到这次提交，请继续核对", request_id=str(request_id),
                              error_code="BINARY_REQUEST_UNKNOWN", resubmission_allowed=False)
    row, job = await request_result(db, receipt, verify_inputs=True)
    return await serialize_task_progress(db, row, job, receipt=receipt)


async def serialize_task_progress(
    db: AsyncSession, row: BinaryChangeResult, job: InferenceJob, *,
    personal_task_id: int | None = None, receipt: BinaryChangeRequest | None = None,
) -> dict:
    if receipt is not None:
        personal_task_id = receipt.personal_task_id
    personal = await task_crud.task_for_result(db, row.user_id, row.id, personal_task_id)
    if personal_task_id is not None and personal is None:
        raise BinaryTaskError(404, "未找到这项二值检测任务")
    attempts = []
    current = None
    history_task_id = row.id if row.succeeded_at is not None else None
    if personal is not None:
        current = await get_current_attempt(db, personal)
        if current.business_id != row.id:
            row, job = await get_task(db, row.user_id, current.business_id)
        attempts = [{
            "attempt_no": attempt.attempt_no, "task_id": attempt.business_id, "status": attempt.status,
            "started_at": attempt.started_at, "finished_at": attempt.finished_at,
            "failure": _public_failure(attempt.failure),
        } for _, attempt in await list_owned_task_attempts(db, personal.user_id, personal.id)]
        history_task_id = await task_crud.latest_success_for_task(db, row.user_id, personal.id)
        if receipt is None:
            receipt = await requests.request_for_attempt(db, row.user_id, personal.id, current.attempt_no)

    data = {**serialize_task(row, job), **await binary_task_options(db, row, job)}
    data["can_cancel"] = (personal is not None and not personal.legacy_unverified and current is not None
                          and current.status == "PROCESSING" and job.can_cancel_queued and row.succeeded_at is None)
    data.update(stop_progress(current, can_stop=(
        personal is not None and not personal.legacy_unverified and current is not None
        and current.status == "PROCESSING" and job.can_request_stop and row.succeeded_at is None
    )).model_dump(mode="json"))
    if personal is None:
        data["retry_original_allowed"] = False
    elif current is not None and current.status == "CANCELLED":
        data.update(status="CANCELLED", failure=None, cleanup_pending=False, started_at=None, finished_at=current.finished_at,
                    retry_original_allowed=False, retry_unavailable_reason=None, input_unavailable_reason=None)
    elif current is not None and current.status in ("STOPPING", "STOPPED"):
        data.update(status=current.status, failure=None, cleanup_pending=current.status == "STOPPING",
                    finished_at=current.finished_at, retry_original_allowed=False,
                    retry_unavailable_reason=None, input_unavailable_reason=None)
    data.update(personal_task_id=personal.id if personal is not None else None,
                attempt_no=personal.current_attempt_no if personal is not None else None, attempts=attempts,
                history_succeeded=history_task_id is not None, history_task_id=history_task_id)
    reason = await get_wait_reason(db, job) if data["status"] not in ("CANCELLED", "STOPPING", "STOPPED") else None
    if reason is not None:
        data["wait_reason"] = reason
    if receipt is not None:
        data.update(receipt.selection or {}, request_id=str(receipt.request_id),
                    request_task_id=receipt.result_id, request_attempt_no=receipt.attempt_no)
    return data


async def binary_model_versions(
    db: AsyncSession, saved_model: dict, *, verify_assets: bool,
) -> tuple[SystemModel | None, SystemModelVersion | None, VersionDecision]:
    model, current = await get_model_and_version(db, saved_model["id"])
    version_id = saved_model["version_id"]
    original = current if current is not None and current.id == version_id else await get_version(db, version_id)
    decision = (await inspect_version(model, original, "change-detection", get_model_asset_store(), exact=True)
                if verify_assets else assess_version(model, original, "change-detection", exact=True))
    return model, current, decision


async def binary_task_options(db: AsyncSession, row: BinaryChangeResult, job: InferenceJob) -> dict:
    eligible = job.has_failed and row.succeeded_at is None
    model, current, options = await binary_model_versions(db, row.model, verify_assets=eligible)
    rejection = options.rejection_for("retry_original")
    input_reason = None
    retry_reason = None
    if eligible:
        for source in row.inputs:
            image = await get_image_by_id(db, source["id"], row.user_id)
            if image is None or not image.img_path or (
                source.get("content_version") is not None and source["content_version"] != image.content_version
            ) or not await run_in_threadpool(Path(image.img_path).is_file):
                input_reason = "原任务使用的影像已更新或不可用，请核对后新建任务"
                break
        if job.cleanup_pending:
            retry_reason = "原任务的临时文件尚未清理，请稍后核对"
        elif rejection is not None:
            retry_reason = rejection.message
    current_model = current_binary_model(model, current, options if current is not None and
                                         current.id == row.model["version_id"] else None)
    return {"original_version_status": options.status, "current_model": current_model,
            "input_unavailable_reason": input_reason, "retry_unavailable_reason": retry_reason or input_reason,
            "retry_original_allowed": eligible and job.can_retry and retry_reason is None and input_reason is None}


def current_binary_model(
    model: SystemModel | None, current: SystemModelVersion | None, decision: VersionDecision | None = None,
) -> dict | None:
    if model is not None and current is not None:
        current_options = decision if decision is not None else assess_version(model, current, "change-detection")
        if "new_task" in current_options.allowed_actions:
            assert current.manifest is not None
            return {"id": model.id, "name": model.model_name, "version_id": current.id, "version": current.version,
                    "threshold": current.manifest["threshold"], "status": "CURRENT"}
    return None


def serialize_task(row: BinaryChangeResult, job: InferenceJob) -> dict:
    sources = [{
        "id": source["id"], "name": source["name"], "capture_date": source["capture_date"],
        "content_version": source.get("content_version"),
    } for source in row.inputs]
    return {
        "task_id": row.id,
        "status": job.status,
        "source": {
            "before": sources[0],
            "after": sources[1],
            "model": {key: row.model[key] for key in ("id", "name", "version_id", "version", "threshold")},
        },
        "failure": _public_failure(job.failure),
        "cleanup_pending": job.cleanup_pending,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "history_succeeded": row.succeeded_at is not None,
        "history_task_id": row.id if row.succeeded_at is not None else None,
    }


def _public_failure(failure: dict | None) -> dict | None:
    if failure is None:
        return None
    code = failure["code"]
    return {"code": code, "message": inference_failure_message(code, binary=True)}


def serialize_history_task(row: BinaryChangeResult, job: InferenceJob) -> dict:
    assert row.succeeded_at is not None
    started_at = job.started_at
    if started_at is not None and started_at > row.succeeded_at:
        started_at = None
    return {**serialize_task(row, job), "status": "SUCCEEDED", "failure": None, "cleanup_pending": False,
            "started_at": started_at, "finished_at": row.succeeded_at}


async def list_history(db: AsyncSession, user_id: int, page: int, page_size: int) -> dict:
    tasks, total = await task_crud.list_succeeded(db, user_id, offset=(page - 1) * page_size, limit=page_size)
    return {
        "items": [serialize_history_task(row, job) for row, job in tasks], "total": total, "page": page, "pageSize": page_size,
    }
