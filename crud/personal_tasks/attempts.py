from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import String, and_, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from models.personal_tasks import AttemptStatus, PersonalTask, PersonalTaskAttempt, TaskKind


async def add_attempt(
    db: AsyncSession, *, user_id: int, kind: TaskKind, business_id: str, inference_job_id: str | None,
    task: PersonalTask | None, operation_id: UUID | None, status: AttemptStatus, now: datetime,
) -> None:
    if task is None:
        task = PersonalTask(user_id=user_id, kind=kind, current_attempt_no=1, created_at=now)
        db.add(task)
        await db.flush()
    else:
        task.current_attempt_no += 1
    db.add(PersonalTaskAttempt(
        task_id=task.id, attempt_no=task.current_attempt_no, business_id=business_id, inference_job_id=inference_job_id,
        operation_id=operation_id, status=status, started_at=now, finished_at=None if status == "PROCESSING" else now,
    ))


async def find_task_for_result(db: AsyncSession, user_id: int, kind: TaskKind, business_id: str) -> PersonalTask | None:
    return await db.scalar(select(PersonalTask).join(PersonalTaskAttempt).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == kind, PersonalTaskAttempt.business_id == business_id,
    ).limit(1))


async def latest_comparison_attempt(db: AsyncSession, user_id: int, result_id: int) -> tuple[int, int, str] | None:
    current = aliased(PersonalTaskAttempt)
    query = (select(PersonalTask.id, ChangeResult.id.label("result_id"), ChangeResult.request_id)
             .join(PersonalTaskAttempt, PersonalTaskAttempt.task_id == PersonalTask.id)
             .join(current, and_(current.task_id == PersonalTask.id, current.attempt_no == PersonalTask.current_attempt_no))
             .join(ChangeResult, and_(cast(ChangeResult.id, String) == current.business_id, ChangeResult.user_id == user_id))
             .where(PersonalTask.user_id == user_id, PersonalTask.kind == "classification_change",
                    PersonalTaskAttempt.business_id == str(result_id)))
    matched = (await db.execute(query)).one_or_none()
    return (matched.id, matched.result_id, matched.request_id) if matched is not None else None


async def find_identification_retry(db: AsyncSession, row: ClassificationResult) -> PersonalTask | None:
    return await db.scalar(select(PersonalTask).join(PersonalTaskAttempt, and_(
        PersonalTaskAttempt.task_id == PersonalTask.id,
        PersonalTaskAttempt.attempt_no == PersonalTask.current_attempt_no,
    )).join(ClassificationResult, ClassificationResult.id == PersonalTaskAttempt.business_id).where(
        PersonalTask.user_id == row.user_id, PersonalTask.kind == "identification",
        PersonalTask.legacy_unverified.is_(False), PersonalTaskAttempt.status.in_(("FAILED", "TIMEOUT")),
        ClassificationResult.user_id == row.user_id, ClassificationResult.source_image_id == row.source_image_id,
        ClassificationResult.identity_sha256 == row.identity_sha256,
    ).order_by(PersonalTaskAttempt.finished_at.desc(), PersonalTask.id.desc()).limit(1))


def pending_attempts(
    *,
    inference_job_id: str | None = None, comparison_id: int | None = None,
):
    statement = select(PersonalTaskAttempt, PersonalTask).join(PersonalTask).where(PersonalTaskAttempt.status == "PROCESSING")
    if inference_job_id is not None:
        statement = statement.where(PersonalTaskAttempt.inference_job_id == inference_job_id)
    else:
        statement = statement.where(
            PersonalTaskAttempt.business_id == str(comparison_id), PersonalTask.kind == "classification_change",
        )
    return statement


async def fetch_pending_attempts(db: AsyncSession, *, inference_job_id: str | None = None, comparison_id: int | None = None):
    return (await db.execute(pending_attempts(inference_job_id=inference_job_id, comparison_id=comparison_id))).all()


def finish_attempt(attempt: PersonalTaskAttempt, status: AttemptStatus, now: datetime, failure: dict | None) -> None:
    attempt.status = status
    attempt.finished_at = now
    attempt.failure = failure


async def get_current_attempt(db: AsyncSession, task: PersonalTask) -> PersonalTaskAttempt:
    attempt = await db.get(PersonalTaskAttempt, (task.id, task.current_attempt_no))
    assert attempt is not None
    return attempt


async def remove_current_attempt(db: AsyncSession, task: PersonalTask, attempt: PersonalTaskAttempt) -> None:
    if task.current_attempt_no == 1:
        await db.delete(task)
    else:
        await db.delete(attempt)
        task.current_attempt_no -= 1


async def list_owned_task_attempts(
    db: AsyncSession, user_id: int, task_id: int,
) -> Sequence[tuple[PersonalTask, PersonalTaskAttempt]]:
    rows = await db.execute(
        select(PersonalTask, PersonalTaskAttempt).join(PersonalTaskAttempt)
        .where(PersonalTask.id == task_id, PersonalTask.user_id == user_id)
        .order_by(PersonalTaskAttempt.attempt_no)
    )
    return [(task, attempt) for task, attempt in rows]


async def delete_task(db: AsyncSession, task: PersonalTask) -> None:
    await db.delete(task)


async def identification_results_with_other_task(
    db: AsyncSession, user_id: int, result_ids: set[str], *, except_task_id: int,
) -> set[str]:
    return set(await db.scalars(select(PersonalTaskAttempt.business_id).join(PersonalTask).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == "identification", PersonalTask.id != except_task_id,
        PersonalTaskAttempt.business_id.in_(result_ids),
    )))
