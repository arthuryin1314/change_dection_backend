"""Accept independent work and preserve its outcome in the business transaction."""
from datetime import datetime, timezone
from typing import Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.notifications.operations import discard_pending_operation
from crud.personal_tasks import attempts
from models.inference_jobs import InferenceJob
from models.notifications import NotificationOutcome
from models.personal_tasks import AttemptStatus, PersonalTask, PersonalTaskAttempt, TASK_TITLES, TaskKind
from schemas.personal_tasks.contracts import TaskStopProgress
from services.inference.errors import inference_failure_message
from services.notifications.operations import finish_operation, register_operation


async def accept_task(
    db: AsyncSession, *, user_id: int, kind: TaskKind, business_id: str,
    inference_job_id: str | None = None, task: PersonalTask | None = None,
    status: Literal["PROCESSING", "SUCCEEDED"] = "PROCESSING", notify: bool = True, now: datetime | None = None,
) -> PersonalTaskAttempt:
    # The submission transaction already holds the initiating account lock.
    operation_id = await register_operation(db, operation_type=kind, initiator_id=user_id) if notify else None
    attempt = await attempts.add_attempt(
        db, user_id=user_id, kind=kind, business_id=business_id, inference_job_id=inference_job_id,
        task=task, operation_id=operation_id, status=status, now=now if now is not None else datetime.now(timezone.utc),
    )
    return attempt


def stop_progress(
    attempt: PersonalTaskAttempt | attempts.ComparisonAttempt | None, *, can_stop: bool = False,
) -> TaskStopProgress:
    return TaskStopProgress(
        can_stop=can_stop,
        stop_requested_at=attempt.stop_requested_at if attempt is not None else None,
        stop_confirmed_at=attempt.finished_at if attempt is not None and attempt.status == "STOPPED" else None,
        stop_preserves_shared_work=attempt.stop_preserves_shared_work if attempt is not None else False,
    )


async def record_inference_outcome(db: AsyncSession, job: InferenceJob) -> None:
    assert job.status in ("SUCCEEDED", "FAILED", "TIMEOUT")
    failure = None
    if job.failure is not None:
        code = job.failure["code"]
        failure = {"code": code, "message": inference_failure_message(
            code, binary=job.binary_result_id is not None, binary_repair=job.binary_repair_id is not None,
        )}
    rows = await attempts.fetch_pending_attempts(db, inference_job_id=job.id)
    for attempt, task in rows:
        await finish_attempt(db, attempt, task, cast(AttemptStatus, job.status),
                             job.finished_at or datetime.now(timezone.utc), failure)


async def record_comparison_outcome(
    db: AsyncSession, result_id: int, now: datetime, *, failure: dict | None = None, partial: bool = False,
) -> None:
    rows = await attempts.fetch_pending_attempts(db, comparison_id=result_id)
    for attempt, task in rows:
        status: AttemptStatus = "SUCCEEDED" if failure is None and not partial else "FAILED"
        await finish_attempt(db, attempt, task, status, now, failure, partial=partial)


async def finish_attempt(
    db: AsyncSession, attempt: PersonalTaskAttempt, task: PersonalTask, status: AttemptStatus,
    finished_at: datetime, failure: dict | None, *, title: str | None = None, partial: bool = False,
) -> None:
    attempts.finish_attempt(attempt, status, finished_at, failure)
    if attempt.operation_id is None:
        return
    outcome: NotificationOutcome
    if partial:
        outcome, description = "partial", "部分完成"
    elif status == "CANCELLED":
        outcome, description = "cancelled", "已取消"
    elif status == "STOPPED":
        outcome, description = "stopped", "已停止"
    elif status == "SUCCEEDED":
        outcome, description = "success", "已完成"
    else:
        outcome, description = "failed", "失败"
    await finish_operation(
        db, operation_type=task.kind, operation_id=attempt.operation_id, verified_initiator_id=task.user_id,
        outcome=outcome,
        title=title if title is not None else f"{TASK_TITLES[task.kind]}任务 #{task.id} {description}",
        reason=failure["message"] if failure is not None else None, target_id=task.id,
    )


async def discard_merged_comparison(db: AsyncSession, user_id: int, result_id: int) -> None:
    task = await attempts.find_task_for_result(db, user_id, "classification_change", str(result_id))
    if task is None:
        return
    attempt = await attempts.get_current_attempt(db, task)
    assert attempt.business_id == str(result_id) and attempt.status == "PROCESSING"
    if attempt.operation_id is not None:
        await discard_pending_operation(db, task.kind, attempt.operation_id)
    await attempts.remove_current_attempt(db, task, attempt)
