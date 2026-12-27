"""Accept independent work and preserve its outcome in the business transaction."""
from datetime import datetime, timezone
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.personal_tasks import attempts
from models.inference_jobs import InferenceJob
from models.notifications import NotificationOperation
from models.personal_tasks import AttemptStatus, PersonalTask, PersonalTaskAttempt, TASK_TITLES, TaskKind
from services.inference.errors import inference_failure_message
from services.notifications.operations import finish_operation, register_operation


async def accept_task(
    db: AsyncSession, *, user_id: int, kind: TaskKind, business_id: str,
    inference_job_id: str | None = None, task: PersonalTask | None = None,
) -> None:
    # The submission transaction already holds the initiating account lock.
    now = datetime.now(timezone.utc)
    if task is None:
        task = PersonalTask(user_id=user_id, kind=kind, current_attempt_no=1, created_at=now)
        db.add(task)
        await db.flush()
    else:
        task.current_attempt_no += 1
    operation_id = await register_operation(db, operation_type=kind, initiator_id=user_id)
    db.add(PersonalTaskAttempt(
        task_id=task.id, attempt_no=task.current_attempt_no, business_id=business_id,
        inference_job_id=inference_job_id, operation_id=operation_id, status="PROCESSING", started_at=now,
    ))


async def record_inference_outcome(db: AsyncSession, job: InferenceJob) -> None:
    assert job.status in ("SUCCEEDED", "FAILED", "TIMEOUT")
    failure = None
    if job.failure is not None:
        code = job.failure["code"]
        failure = {"code": code, "message": inference_failure_message(code, binary=job.binary_result_id is not None)}
    rows = await db.execute(attempts.pending_attempts(inference_job_id=job.id))
    for attempt, task in rows:
        await _finish_attempt(db, attempt, task, cast(AttemptStatus, job.status),
                              job.finished_at or datetime.now(timezone.utc), failure)


async def record_comparison_outcome(
    db: AsyncSession, result_id: int, now: datetime, *, failure: dict | None = None,
) -> None:
    rows = await db.execute(attempts.pending_attempts(comparison_id=result_id))
    for attempt, task in rows:
        await _finish_attempt(db, attempt, task, "SUCCEEDED" if failure is None else "FAILED", now, failure)


async def _finish_attempt(
    db: AsyncSession, attempt: PersonalTaskAttempt, task: PersonalTask, status: AttemptStatus,
    finished_at: datetime, failure: dict | None,
) -> None:
    attempt.status = status
    attempt.finished_at = finished_at
    attempt.failure = failure
    if attempt.operation_id is None:
        return
    success = status == "SUCCEEDED"
    await finish_operation(
        db, operation_type=task.kind, operation_id=attempt.operation_id, verified_initiator_id=task.user_id,
        outcome="success" if success else "failed",
        title=f"{TASK_TITLES[task.kind]}任务 #{task.id} {'已完成' if success else '失败'}",
        reason=failure["message"] if failure is not None else None, target_id=task.id,
    )


async def discard_merged_comparison(db: AsyncSession, user_id: int, result_id: int) -> None:
    task = await attempts.find_task_for_result(db, user_id, "classification_change", str(result_id))
    if task is None:
        return
    attempt = await db.get(PersonalTaskAttempt, (task.id, task.current_attempt_no))
    assert attempt is not None and attempt.business_id == str(result_id) and attempt.status == "PROCESSING"
    if attempt.operation_id is not None:
        operation = await db.get(NotificationOperation, (task.kind, attempt.operation_id))
        if operation is not None:
            await db.delete(operation)
    if task.current_attempt_no == 1:
        await db.delete(task)
    else:
        await db.delete(attempt)
        task.current_attempt_no -= 1
