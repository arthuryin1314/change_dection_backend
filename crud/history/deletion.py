from collections.abc import Collection, Iterable, Sequence
from typing import cast

from sqlalchemy import ColumnElement, and_, case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from crud.inference.jobs import classification_job_reference
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.personal_tasks import PersonalTask, PersonalTaskAttempt, TaskKind


def _snapshot_name(period: str):
    snapshot = getattr(ChangeResult, f"{period}_snapshot")
    return func.coalesce(
        snapshot["source"]["image"]["name"].as_string(),
        ChangeResult.submitted_inputs["snapshot_metadata"][period]["name"].as_string(),
    )


async def list_identification_references(db: AsyncSession, result_ids: Collection[str | int]):
    before = ChangeResult.before_result_id
    after = ChangeResult.after_result_id
    processing: ColumnElement[bool] = ChangeResult.status == "PROCESSING"
    staged_before = case((processing, ChangeResult.submitted_inputs["before"]["result_id"].as_string()))
    staged_after = case((processing, ChangeResult.submitted_inputs["after"]["result_id"].as_string()))
    sources = (before, after, staged_before, staged_after)
    rows = await db.execute(select(
        ChangeResult.id, ChangeResult.user_id, *sources, _snapshot_name("before"), _snapshot_name("after"),
    ).where(
        ChangeResult.status.in_(("PROCESSING", "SUCCEEDED")),
        before.in_(result_ids) | after.in_(result_ids) | staged_before.in_(result_ids) | staged_after.in_(result_ids),
    ).order_by(ChangeResult.id))
    return rows.all()


async def list_owned_succeeded(
    db: AsyncSession, model: type[ClassificationResult] | type[ChangeResult], user_id: int,
    result_ids: Sequence[str | int], *, lock: bool,
) -> Sequence[ClassificationResult | ChangeResult]:
    statement = select(model).where(
        model.id.in_(result_ids), model.user_id == user_id, model.status == "SUCCEEDED",
    ).order_by(model.id)
    if lock:
        statement = statement.with_for_update()
    return cast(Sequence[ClassificationResult | ChangeResult], (await db.scalars(statement)).all())


async def list_owned_succeeded_binary(
    db: AsyncSession, user_id: int, result_ids: list[str], *, lock: bool,
) -> Sequence[BinaryChangeResult]:
    statement = select(BinaryChangeResult).join(
        InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
    ).where(
        BinaryChangeResult.id.in_(result_ids), BinaryChangeResult.user_id == user_id,
        BinaryChangeResult.succeeded_at.is_not(None),
        # Successful publication commits before the worker clears its workspace.
        or_(
            InferenceJob.status == "SUCCEEDED",
            and_(InferenceJob.status.in_(("FAILED", "TIMEOUT")), InferenceJob.finished_at.is_not(None)),
        ),
    ).order_by(BinaryChangeResult.id)
    if lock:
        statement = statement.with_for_update(of=(BinaryChangeResult, InferenceJob))
    return (await db.scalars(statement)).all()


async def keep_shared_identification_jobs(db: AsyncSession, user_id: int, deleted_ids: Sequence[str]) -> None:
    # The job's primary record is a cascading FK. Move it before deleting that record.
    remaining = (
        select(ClassificationResult.id)
        .where(
            ClassificationResult.inference_job_id == InferenceJob.id,
            ClassificationResult.user_id == user_id,
            ClassificationResult.id.not_in(deleted_ids),
        )
        .order_by((ClassificationResult.status == "SUCCEEDED").desc(), ClassificationResult.id)
        .limit(1)
        .correlate(InferenceJob)
        .scalar_subquery()
    )
    await db.execute(
        update(InferenceJob).where(InferenceJob.result_id.in_(deleted_ids), remaining.is_not(None))
        .values(result_id=remaining)
    )


async def tasks_ending_at(
    db: AsyncSession, user_id: int, kind: TaskKind, result_ids: Sequence[str],
) -> set[int]:
    task, attempt = PersonalTask, PersonalTaskAttempt
    rows = await db.execute(select(task.id).join(attempt, and_(
        attempt.task_id == task.id, attempt.attempt_no == task.current_attempt_no,
    )).where(task.user_id == user_id, task.kind == kind, attempt.business_id.in_(result_ids)))
    return {task_id for (task_id,) in rows.all()}


async def cancelled_task_results(
    db: AsyncSession, user_id: int, kind: TaskKind, result_ids: Sequence[str],
) -> set[str]:
    task, attempt = PersonalTask, PersonalTaskAttempt
    return set(await db.scalars(select(attempt.business_id).join(task).where(
        task.user_id == user_id, task.kind == kind, attempt.attempt_no == task.current_attempt_no,
        attempt.status == "CANCELLED", attempt.business_id.in_(result_ids),
    )))


async def exclusive_failed_identification_results(
    db: AsyncSession, user_id: int, task_ids: set[int],
) -> Sequence[ClassificationResult]:
    task, attempt, result, job = PersonalTask, PersonalTaskAttempt, ClassificationResult, InferenceJob
    former = select(attempt.business_id).where(attempt.task_id.in_(task_ids))
    retained = select(attempt.business_id).join(task).where(
        task.user_id == user_id, task.kind == "identification", task.id.not_in(task_ids), attempt.business_id == result.id,
    ).exists()
    return (await db.scalars(select(result).outerjoin(job, classification_job_reference()).where(
        result.user_id == user_id, result.status == "FAILED", result.id.in_(former), ~retained,
        or_(job.id.is_(None), job.finished_at.is_not(None)),
    ).order_by(result.id).with_for_update(of=result))).all()


async def exclusive_failed_binary_results(
    db: AsyncSession, user_id: int, task_ids: set[int],
) -> Sequence[BinaryChangeResult]:
    task, attempt, result, job = PersonalTask, PersonalTaskAttempt, BinaryChangeResult, InferenceJob
    former = select(attempt.business_id).where(attempt.task_id.in_(task_ids))
    retained = select(attempt.business_id).join(task).where(
        task.user_id == user_id, task.kind == "binary_change", task.id.not_in(task_ids), attempt.business_id == result.id,
    ).exists()
    return (await db.scalars(select(result).join(job, job.binary_result_id == result.id).where(
        result.user_id == user_id, result.succeeded_at.is_(None), result.id.in_(former), ~retained,
        job.status.in_(("FAILED", "TIMEOUT")), job.finished_at.is_not(None),
    ).order_by(result.id).with_for_update(of=(result, job)))).all()


async def delete_owned_tasks(db: AsyncSession, user_id: int, kind: TaskKind, task_ids: set[int]) -> None:
    await db.execute(delete(PersonalTask).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == kind, PersonalTask.id.in_(task_ids),
    ))


async def delete_results(
    db: AsyncSession, rows: Iterable[ClassificationResult | ChangeResult | BinaryChangeResult],
) -> None:
    for row in rows:
        await db.delete(row)
