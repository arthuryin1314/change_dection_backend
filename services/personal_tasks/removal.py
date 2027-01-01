import binascii
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.binary_change.requests import mark_deleted as retire_binary_requests
from crud.binary_change import tasks as binary_tasks
from crud.change import results as comparisons
from crud.history.deletion import delete_results, keep_shared_identification_jobs
from crud.identification.requests import mark_deleted as retire_identification_requests
from crud.identification import results as identifications
from crud.image.records import list_owned_image_names
from crud.inference.jobs import get_classification_job
from crud.personal_tasks import attempts as task_crud
from models.binary_change_results import BinaryChangeResult
from models.change_results import has_saved_matrix
from models.classification_results import ClassificationResult
from models.personal_tasks import PersonalTask, PersonalTaskAttempt
from schemas.personal_tasks.contracts import RetainedIdentificationResult, TaskRemovalImage, TaskRemovalPreview
from utils.security.jwt_utils import sign_token, verify_signed_token


_REMOVAL_TOKEN_TYPE = "task-removal"
REMOVABLE_ATTEMPTS = ("FAILED", "TIMEOUT", "CANCELLED", "STOPPED")


class TaskRemovalError(Exception):
    def __init__(
        self, code: Literal["TASK_NOT_FOUND", "TASK_NOT_REMOVABLE", "TASK_REMOVAL_PENDING", "TASK_REMOVAL_PREVIEW_EXPIRED"],
        message: str,
    ):
        super().__init__(message)
        self.code = code


def _not_found() -> TaskRemovalError:
    return TaskRemovalError("TASK_NOT_FOUND", "找不到这条任务，请返回个人任务页核对")


def _not_removable() -> TaskRemovalError:
    return TaskRemovalError("TASK_NOT_REMOVABLE", "当前任务无法移除，请核对最新状态和清理进度")


@dataclass
class RemovalPlan:
    task: PersonalTask
    images: list[TaskRemovalImage] = field(default_factory=list)
    retained_results: list[RetainedIdentificationResult] = field(default_factory=list)
    binary_results: list[BinaryChangeResult] = field(default_factory=list)
    identification_results: list[ClassificationResult] = field(default_factory=list)
    comparison_ids: list[int] = field(default_factory=list)


def _retain_classification(plan: RemovalPlan, record: ClassificationResult) -> None:
    image = (record.source_snapshot or {}).get("image", {})
    plan.retained_results.append(RetainedIdentificationResult(
        id=record.id, name=image.get("name") or f"识别成果 #{record.id}",
    ))


async def _protected_classification_ids(db: AsyncSession, plan: RemovalPlan, result_ids: set[str]) -> set[str]:
    task = plan.task
    comparison_sources = await comparisons.list_classification_sources_in_use(
        db, task.user_id, result_ids, excluding=plan.comparison_ids,
    )
    personal_sources = await task_crud.results_with_other_task(
        db, task.user_id, "identification", result_ids, except_task_id=task.id,
    )
    return comparison_sources | personal_sources


async def _binary_plan(
    db: AsyncSession, plan: RemovalPlan, current: PersonalTaskAttempt, business_ids: set[str], *, lock: bool,
) -> set[int]:
    image_ids: set[int] = set()
    task = plan.task
    current_removable = current.status in REMOVABLE_ATTEMPTS
    shared_ids = await task_crud.results_with_other_task(
        db, task.user_id, "binary_change", business_ids, except_task_id=task.id,
    )
    for business_id in sorted(business_ids):
        owned = await binary_tasks.get_for_owner(db, task.user_id, business_id, lock=lock)
        if owned is None:
            continue
        result, job = owned
        is_current = business_id == current.business_id
        if is_current and result.succeeded_at is not None and current.status not in ("CANCELLED", "STOPPED"):
            raise _not_removable()
        if is_current:
            current_removable = current_removable or job.can_remove
        if result.succeeded_at is None and business_id not in shared_ids:
            if not job.can_remove:
                raise _not_removable()
            plan.binary_results.append(result)
        image_ids.update(int(source["id"]) for source in result.inputs)
    if not current_removable:
        raise _not_removable()
    return image_ids


async def _comparison_plan(
    db: AsyncSession, plan: RemovalPlan, current: PersonalTaskAttempt, business_ids: set[str], *, lock: bool,
) -> set[int]:
    task = plan.task
    image_ids: set[int] = set()
    classification_ids: set[str] = set()
    current_removable = current.status in REMOVABLE_ATTEMPTS
    rows = await comparisons.list_comparison_removal_rows(
        db, task.user_id, sorted(int(business_id) for business_id in business_ids), lock=lock,
    )
    for row in rows:
        if (row.status not in ("FAILED", "CANCELLED", "STOPPED") or has_saved_matrix(row)
                or row.calculated_at is not None or row.matrix_m2 is not None):
            raise _not_removable()
        if str(row.id) == current.business_id:
            if row.phase in ("MERGED", "STOPPING"):
                raise _not_removable()
            current_removable = True
        plan.comparison_ids.append(row.id)
        if row.phase != "MERGED":
            image_ids.update(image_id for image_id in (row.before_image_id, row.after_image_id) if image_id is not None)
        for period, actual_id in (("before", row.before_result_id), ("after", row.after_result_id)):
            staged_id = row.submitted_inputs.get(period, {}).get("result_id")
            classification_ids.update(result_id for result_id in (actual_id, staged_id) if result_id is not None)
    if not current_removable:
        raise _not_removable()

    records = await identifications.list_owned_classification_results(db, task.user_id, classification_ids)
    protected = await _protected_classification_ids(db, plan, classification_ids)
    for record in records:
        if record.status == "SUCCEEDED":
            _retain_classification(plan, record)
        elif record.id not in protected:
            job = await get_classification_job(db, record.id, lock=lock)
            if (current.stop_preserves_shared_work and job is not None and record.id == job.result_id
                    and job.status in ("QUEUED", "RUNNING")):
                continue
            if (record.status not in ("CANCELLED", "STOPPED")
                    and not (job.can_remove if job is not None else record.status == "FAILED")):
                # A job that succeeded after the result read needs a fresh preview of the saved result.
                raise TaskRemovalError("TASK_REMOVAL_PENDING", "这条任务的单期识别仍在处理，请稍后重新预览。")
            plan.identification_results.append(record)
    return image_ids


async def _identification_plan(
    db: AsyncSession, plan: RemovalPlan, current: PersonalTaskAttempt, business_ids: set[str], *, lock: bool,
) -> set[int]:
    task = plan.task
    image_ids: set[int] = set()
    current_removable = current.status in REMOVABLE_ATTEMPTS
    records = await identifications.list_owned_classification_results(db, task.user_id, business_ids)
    protected = await _protected_classification_ids(db, plan, business_ids)
    for record in records:
        is_current = record.id == current.business_id
        is_withdrawn = is_current and current.status in ("CANCELLED", "STOPPED")
        image_id = cast(int | None, record.source_image_id)
        if image_id is not None:
            image_ids.add(image_id)
        if record.status == "SUCCEEDED" and is_withdrawn:
            _retain_classification(plan, record)
            continue
        job = await get_classification_job(db, record.id, lock=lock)
        removable = record.status in ("CANCELLED", "STOPPED") or (job.can_remove if job is not None else record.status == "FAILED")
        if not removable or record.status == "SUCCEEDED":
            # A shared job may still need its primary result row while running.
            if is_withdrawn and (record.id in protected or (
                current.stop_preserves_shared_work and job is not None and record.id == job.result_id
                and job.status in ("QUEUED", "RUNNING")
            )):
                continue
            raise _not_removable()
        current_removable = current_removable or is_current
        if record.id not in protected:
            plan.identification_results.append(record)
    if not current_removable:
        raise _not_removable()
    return image_ids


async def _plan(db: AsyncSession, user_id: int, task_id: int, *, lock: bool) -> tuple[RemovalPlan, str]:
    attempts = await task_crud.list_owned_task_attempts(db, user_id, task_id)
    if not attempts:
        raise _not_found()
    task, current_attempt = attempts[-1]
    if task.kind in ("vector_export", "binary_repair", "pdf_report", "change_zip") or current_attempt.status in ("SUCCEEDED", "STOPPING"):
        raise _not_removable()
    business_ids = {attempt.business_id for _, attempt in attempts}
    plan = RemovalPlan(task)
    if task.kind == "binary_change":
        image_ids = await _binary_plan(db, plan, current_attempt, business_ids, lock=lock)
    else:
        if lock:
            await identifications.lock_classification_staging(db, user_id)
        if task.kind == "classification_change":
            image_ids = await _comparison_plan(db, plan, current_attempt, business_ids, lock=lock)
        else:
            image_ids = await _identification_plan(db, plan, current_attempt, business_ids, lock=lock)

    plan.images = [TaskRemovalImage(id=image_id, name=name)
                   for image_id, name in (await list_owned_image_names(db, user_id, image_ids)).items()]
    fingerprint = sha256(json.dumps([
        [(attempt.attempt_no, attempt.business_id) for _, attempt in attempts],
        [image.model_dump() for image in plan.images],
        [result.model_dump() for result in plan.retained_results],
    ], sort_keys=True).encode()).hexdigest()
    return plan, fingerprint


async def preview_removal(db: AsyncSession, user_id: int, task_id: int) -> TaskRemovalPreview:
    plan, fingerprint = await _plan(db, user_id, task_id, lock=False)
    token = sign_token(_REMOVAL_TOKEN_TYPE, {
        "sub": str(user_id), "task_id": task_id, "preview": fingerprint,
        "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
    })
    return TaskRemovalPreview(
        confirmation_token=token, images=plan.images, retained_results=plan.retained_results,
    )


async def confirm_removal(db: AsyncSession, user_id: int, task_id: int, token: str) -> None:
    if await get_user_by_id(db, user_id, lock=True) is None:
        raise _not_found()
    plan, fingerprint = await _plan(db, user_id, task_id, lock=True)
    try:
        claims = verify_signed_token(token, _REMOVAL_TOKEN_TYPE)
    except (ValueError, binascii.Error):
        claims = {}
    if (claims.get("sub"), claims.get("task_id"), claims.get("preview")) != (str(user_id), task_id, fingerprint):
        raise TaskRemovalError("TASK_REMOVAL_PREVIEW_EXPIRED", "任务移除预览已失效，请重新预览")
    if plan.comparison_ids:
        await comparisons.mark_submissions_deleted(db, user_id, plan.comparison_ids, retire_redirected_retries=True)
        await comparisons.delete_removable_attempts(db, user_id, plan.comparison_ids)
    if plan.identification_results:
        await keep_shared_identification_jobs(db, user_id, [record.id for record in plan.identification_results])
    if plan.task.kind == "binary_change":
        await retire_binary_requests(db, user_id, result_ids=[record.id for record in plan.binary_results],
                                     task_ids=(plan.task.id,))
    await retire_identification_requests(
        db, user_id, result_ids=[record.id for record in plan.identification_results],
        task_ids=(plan.task.id,) if plan.task.kind == "identification" else (),
    )
    await delete_results(db, (*plan.identification_results, *plan.binary_results))
    await task_crud.delete_task(db, plan.task)
    await db.commit()
