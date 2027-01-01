"""Withdraw a queued business attempt and release unneeded inference jobs."""

from datetime import datetime, timezone
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.binary_change import tasks as binary_tasks
from crud.change import results as comparisons
from crud.identification import results as identifications
from crud.inference import jobs as inference
from crud.personal_tasks import attempts as task_crud
from models.change_results import ChangeResult
from models.inference_jobs import InferenceJob
from services.change.cancellation import lock_queued_periods
from services.identification.cancellation import release_classification_users
from services.notifications.operations import register_operation
from services.personal_tasks.attempts import finish_attempt


class TaskCancellationError(Exception):
    def __init__(self, code: Literal["TASK_NOT_FOUND", "TASK_NOT_CANCELLABLE"], message: str):
        super().__init__(message)
        self.code = code


def _not_cancellable() -> TaskCancellationError:
    return TaskCancellationError("TASK_NOT_CANCELLABLE", "这项任务已不在排队或尝试已变化，请刷新并核对最新进度")


async def _release_unused_job(db: AsyncSession, user_id: int, job: InferenceJob, now: datetime) -> None:
    if job.result_id is not None:
        await release_classification_users(db, user_id, job, now)
    elif not await task_crud.has_active_job_user(db, job.id):
        job.cancel_queued(now)


async def cancel_task(db: AsyncSession, user_id: int, task_id: int, expected_attempt_no: int) -> None:
    account = await get_user_by_id(db, user_id, lock=True)
    owned = await task_crud.get_owned_current_attempt(db, user_id, task_id) if account is not None else None
    if owned is None:
        raise TaskCancellationError("TASK_NOT_FOUND", "找不到这条任务，请返回个人任务页核对")
    task, attempt = owned
    if attempt.attempt_no != expected_attempt_no:
        raise _not_cancellable()
    if attempt.status == "CANCELLED":
        return
    if attempt.status != "PROCESSING" or task.legacy_unverified or task.kind in ("vector_export", "binary_repair", "pdf_report", "change_zip"):
        raise _not_cancellable()

    comparison: ChangeResult | None = None
    if task.kind == "classification_change":
        await identifications.lock_classification_staging(db, user_id)
        comparison = await comparisons.get_by_id(db, int(attempt.business_id), lock=True)
        if comparison is None or comparison.user_id != user_id or comparison.status != "PROCESSING":
            raise _not_cancellable()
        locked_jobs = await lock_queued_periods(db, comparison)
        if not locked_jobs:
            raise _not_cancellable()
    elif task.kind == "identification":
        await identifications.lock_classification_staging(db, user_id)
        record = await identifications.get_result_by_id(db, attempt.business_id, user_id)
        job = await inference.get_classification_job(db, record.id, lock=True) if record is not None else None
        if record is None or record.status != "PROCESSING" or job is None or not job.can_cancel_queued:
            raise _not_cancellable()
        locked_jobs = [job]
    else:
        binary = await binary_tasks.get_for_owner(db, user_id, attempt.business_id, lock=True)
        if binary is None or binary[0].succeeded_at is not None or not binary[1].can_cancel_queued:
            raise _not_cancellable()
        locked_jobs = [binary[1]]

    now = datetime.now(timezone.utc)
    if comparison is not None:
        comparison.status, comparison.phase, comparison.completed_at = "CANCELLED", "CANCELLED", now
    if attempt.operation_id is None:
        attempt.operation_id = await register_operation(db, operation_type=task.kind, initiator_id=user_id)
    await finish_attempt(db, attempt, task, "CANCELLED", now, None)
    for job in locked_jobs:
        await _release_unused_job(db, user_id, job, now)
    await db.commit()
