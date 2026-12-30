from collections.abc import Collection, Sequence
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import String, and_, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.change_results import ChangeResult
from models.personal_tasks import AttemptStatus, PersonalTask, PersonalTaskAttempt, TaskKind


async def add_attempt(
    db: AsyncSession, *, user_id: int, kind: TaskKind, business_id: str, inference_job_id: str | None,
    task: PersonalTask | None, operation_id: UUID | None, status: AttemptStatus, now: datetime,
) -> PersonalTaskAttempt:
    if task is None:
        task = PersonalTask(user_id=user_id, kind=kind, current_attempt_no=1, created_at=now)
        db.add(task)
        await db.flush()
    else:
        task.current_attempt_no += 1
    attempt = PersonalTaskAttempt(
        task_id=task.id, attempt_no=task.current_attempt_no, business_id=business_id, inference_job_id=inference_job_id,
        operation_id=operation_id, status=status, started_at=now, finished_at=None if status == "PROCESSING" else now,
    )
    db.add(attempt)
    return attempt


async def find_task_for_result(db: AsyncSession, user_id: int, kind: TaskKind, business_id: str) -> PersonalTask | None:
    return await db.scalar(select(PersonalTask).join(PersonalTaskAttempt).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == kind, PersonalTaskAttempt.business_id == business_id,
    ).limit(1))


async def find_identification_attempt(
    db: AsyncSession, user_id: int, result_id: str,
) -> PersonalTaskAttempt | None:
    return await db.scalar(select(PersonalTaskAttempt).join(PersonalTask).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == "identification", PersonalTaskAttempt.business_id == result_id,
    ).order_by(PersonalTask.id, PersonalTaskAttempt.attempt_no.desc()).limit(1))


async def cancelled_task_results(
    db: AsyncSession, user_id: int, kind: TaskKind, result_ids: Collection[str],
) -> set[str]:
    task, attempt = PersonalTask, PersonalTaskAttempt
    return set(await db.scalars(select(attempt.business_id).join(task).where(
        task.user_id == user_id, task.kind == kind, attempt.attempt_no == task.current_attempt_no,
        attempt.status == "CANCELLED", attempt.business_id.in_(result_ids),
    )))


async def current_identification_attempt(
    db: AsyncSession, user_id: int, task_id: int,
) -> tuple[PersonalTask, PersonalTaskAttempt] | None:
    row = (await db.execute(select(PersonalTask, PersonalTaskAttempt).join(PersonalTaskAttempt, and_(
        PersonalTaskAttempt.task_id == PersonalTask.id,
        PersonalTaskAttempt.attempt_no == PersonalTask.current_attempt_no,
    )).where(PersonalTask.id == task_id, PersonalTask.user_id == user_id, PersonalTask.kind == "identification")
        .execution_options(populate_existing=True))).one_or_none()
    return (row[0], row[1]) if row is not None else None


class ComparisonAttempt(NamedTuple):
    task_id: int
    result_id: int
    request_id: str
    attempt_no: int
    status: AttemptStatus
    legacy_unverified: bool


async def latest_comparison_attempt(db: AsyncSession, user_id: int, result_id: int) -> ComparisonAttempt | None:
    current = aliased(PersonalTaskAttempt)
    query = (select(PersonalTask.id, ChangeResult.id, ChangeResult.request_id, current.attempt_no, current.status,
                    PersonalTask.legacy_unverified)
             .join(PersonalTaskAttempt, PersonalTaskAttempt.task_id == PersonalTask.id)
             .join(current, and_(current.task_id == PersonalTask.id, current.attempt_no == PersonalTask.current_attempt_no))
             .join(ChangeResult, and_(cast(ChangeResult.id, String) == current.business_id, ChangeResult.user_id == user_id))
             .where(PersonalTask.user_id == user_id, PersonalTask.kind == "classification_change",
                    PersonalTaskAttempt.business_id == str(result_id)))
    matched = (await db.execute(query)).one_or_none()
    return ComparisonAttempt(*matched) if matched is not None else None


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


async def get_owned_current_attempt(
    db: AsyncSession, user_id: int, task_id: int,
) -> tuple[PersonalTask, PersonalTaskAttempt] | None:
    row = (await db.execute(select(PersonalTask, PersonalTaskAttempt).join(PersonalTaskAttempt, and_(
        PersonalTaskAttempt.task_id == PersonalTask.id,
        PersonalTaskAttempt.attempt_no == PersonalTask.current_attempt_no,
    )).where(PersonalTask.id == task_id, PersonalTask.user_id == user_id))).one_or_none()
    return (row[0], row[1]) if row is not None else None


async def has_active_job_user(db: AsyncSession, job_id: str) -> bool:
    return (await db.execute(pending_attempts(inference_job_id=job_id).limit(1))).first() is not None


async def active_identification_results(db: AsyncSession, user_id: int, result_ids: set[str]) -> set[str]:
    return set(await db.scalars(select(PersonalTaskAttempt.business_id).join(PersonalTask).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == "identification",
        PersonalTaskAttempt.attempt_no == PersonalTask.current_attempt_no, PersonalTaskAttempt.status == "PROCESSING",
        PersonalTaskAttempt.business_id.in_(result_ids),
    )))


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


async def results_with_other_task(
    db: AsyncSession, user_id: int, kind: TaskKind, result_ids: set[str], *, except_task_id: int,
) -> set[str]:
    return set(await db.scalars(select(PersonalTaskAttempt.business_id).join(PersonalTask).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == kind, PersonalTask.id != except_task_id,
        PersonalTaskAttempt.business_id.in_(result_ids),
    )))
