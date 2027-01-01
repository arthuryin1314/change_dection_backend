"""Stop the current business attempt and confirm its own resources have settled."""

from datetime import datetime, timezone
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.binary_change import tasks as binary_tasks
from crud.change import results as comparisons
from crud.identification import results as identifications
from crud.inference import jobs as inference
from crud.personal_tasks import attempts as task_crud
from models.change_results import ChangeResult, has_saved_matrix
from models.inference_jobs import InferenceJob
from models.personal_tasks import PersonalTask, PersonalTaskAttempt
from services.change.cancellation import comparison_can_stop, lock_stop_periods
from services.change.mapping import mapping_attempt_id
from services.identification.cancellation import stop_classification_if_unused
from services.notifications.operations import register_operation
from services.personal_tasks.attempts import finish_attempt


class TaskStopError(Exception):
    def __init__(self, code: Literal["TASK_NOT_FOUND", "TASK_NOT_STOPPABLE"], message: str):
        super().__init__(message)
        self.code = code


def _not_stoppable() -> TaskStopError:
    return TaskStopError("TASK_NOT_STOPPABLE", "这项任务已无法停止或尝试已变化，请刷新并核对最新进度")


async def request_stop(db: AsyncSession, user_id: int, task_id: int, expected_attempt_no: int) -> None:
    from services.change.mapping_actions import request_stop as stop_mapping
    from services.change.orchestration import schedule_comparison_stop

    account = await get_user_by_id(db, user_id, lock=True)
    owned = await task_crud.get_owned_current_attempt(db, user_id, task_id) if account is not None else None
    if owned is None:
        raise TaskStopError("TASK_NOT_FOUND", "找不到这条任务，请返回个人任务页核对")
    task, attempt = owned
    if attempt.attempt_no != expected_attempt_no or task.legacy_unverified or task.kind in ("vector_export", "binary_repair", "pdf_report", "change_zip"):
        raise _not_stoppable()
    if attempt.status == "STOPPING":
        await db.commit()
        if task.kind == "classification_change":
            schedule_comparison_stop(int(attempt.business_id), user_id)
        return
    if attempt.status in ("STOPPED", "SUCCEEDED", "FAILED", "TIMEOUT"):
        await db.commit()
        return
    if attempt.status != "PROCESSING":
        raise _not_stoppable()

    comparison: ChangeResult | None = None
    if task.kind == "classification_change":
        await identifications.lock_classification_staging(db, user_id)
        comparison = await comparisons.get_by_id(db, int(attempt.business_id), lock=True)
        if comparison is None or comparison.user_id != user_id:
            raise _not_stoppable()
        if comparison.status in ("SUCCEEDED", "FAILED"):
            await db.commit()
            return
        if comparison.status != "PROCESSING":
            raise _not_stoppable()
        if has_saved_matrix(comparison):
            # The same attempt won the matrix race. A separately accepted map
            # regeneration has its own operation and confirmation contract.
            mapping = mapping_attempt_id(comparison)
            if mapping is not None and comparison.mapping_operation_id is None:
                await stop_mapping(db, user_id, comparison.id, mapping)
            else:
                await db.commit()
            return
        jobs, can_cancel = await lock_stop_periods(db, comparison)
        if not comparison_can_stop(comparison, can_cancel=can_cancel):
            raise _not_stoppable()
    elif task.kind == "identification":
        await identifications.lock_classification_staging(db, user_id)
        record = await identifications.get_result_by_id(db, attempt.business_id, user_id)
        job = await inference.get_classification_job(db, record.id, lock=True) if record is not None else None
        if record is not None and record.status in ("SUCCEEDED", "FAILED"):
            await db.commit()
            return
        if record is None or record.status != "PROCESSING" or job is None or not job.can_request_stop:
            raise _not_stoppable()
        jobs = {job.id: job}
    else:
        binary = await binary_tasks.get_for_owner(db, user_id, attempt.business_id, lock=True)
        if binary is not None and (binary[0].succeeded_at is not None or binary[1].has_failed):
            await db.commit()
            return
        if binary is None or not binary[1].can_request_stop:
            raise _not_stoppable()
        jobs = {binary[1].id: binary[1]}

    now = datetime.now(timezone.utc)
    attempt.status = "STOPPING"
    attempt.stop_requested_at = now
    attempt.stop_waits_for_orchestration = comparison is not None
    if comparison is not None:
        comparison.status = comparison.phase = "STOPPING"
        comparison.heartbeat_at = now
    await db.flush()

    pending = []
    for job in jobs.values():
        if job.result_id is not None:
            shared = await stop_classification_if_unused(db, user_id, job, now)
        else:
            shared = await task_crud.has_active_job_user(db, job.id)
            if not shared:
                job.request_stop(now)
        attempt.stop_preserves_shared_work |= shared
        if not shared and (job.status == "STOPPING" or job.cleanup_pending):
            pending.append(job.id)
    attempt.stop_pending_job_ids = pending
    await _finish_if_released(db, attempt, task, now)
    await db.commit()
    if comparison is not None:
        schedule_comparison_stop(comparison.id, user_id)


async def _finish_if_released(
    db: AsyncSession, attempt: PersonalTaskAttempt, task: PersonalTask, now: datetime,
) -> None:
    if attempt.stop_pending_job_ids or attempt.stop_waits_for_orchestration:
        return
    if task.kind == "classification_change":
        comparison = await comparisons.get_by_id(db, int(attempt.business_id), lock=True)
        assert comparison is not None and comparison.status == "STOPPING"
        comparison.status = comparison.phase = "STOPPED"
        comparison.completed_at = comparison.heartbeat_at = now
    if attempt.operation_id is None:
        # Legacy attempts and attempts merged into existing work may have no operation ID.
        # As with queued cancellation, register the terminal notice for this same attempt.
        attempt.operation_id = await register_operation(db, operation_type=task.kind, initiator_id=task.user_id)
    await finish_attempt(db, attempt, task, "STOPPED", now, None)


async def confirm_inference_release(db: AsyncSession, job: InferenceJob, now: datetime) -> None:
    """Called by the worker in the transaction recording confirmed cleanup."""
    if job.status == "STOPPED" and job.result_id is not None:
        for record in await identifications.pending_job_records(db, job, status="STOPPING"):
            record.status, record.completed_at = "STOPPED", now
    for attempt, task in await task_crud.stopping_attempts_for_job(db, job.id):
        attempt.stop_pending_job_ids = [pending for pending in attempt.stop_pending_job_ids or [] if pending != job.id]
        await _finish_if_released(db, attempt, task, now)


async def confirm_comparison_stop(db: AsyncSession, user_id: int, result_id: int) -> None:
    """Called after the local orchestration has exited, including any CPU work."""
    if await get_user_by_id(db, user_id, lock=True) is None:
        return
    owned = await task_crud.stopping_comparison_attempt(db, result_id)
    if owned is None:
        return
    attempt, task = owned
    assert task.user_id == user_id
    attempt.stop_waits_for_orchestration = False
    await _finish_if_released(db, attempt, task, datetime.now(timezone.utc))
    await db.commit()
