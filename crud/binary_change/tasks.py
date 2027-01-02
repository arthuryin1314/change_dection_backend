from collections.abc import Sequence
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import SQLColumnExpression

from crud.inference.jobs import add_job
from models.binary_change_results import BinaryAreaSummary, BinaryArtifactMetadata, BinaryChangeRepair, BinaryChangeResult
from models.inference_jobs import InferenceJob
from models.personal_tasks import PersonalTask, PersonalTaskAttempt


def _owner_tasks(user_id: int):
    return select(BinaryChangeResult, InferenceJob).join(
        InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
    ).where(BinaryChangeResult.user_id == user_id)


async def get_for_owner(
    db: AsyncSession, user_id: int, task_id: str, *, lock: bool = False,
) -> tuple[BinaryChangeResult, InferenceJob] | None:
    query = _owner_tasks(user_id).where(BinaryChangeResult.id == task_id).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update(of=InferenceJob)
    task = (await db.execute(query)).one_or_none()
    return (task[0], task[1]) if task is not None else None


async def list_succeeded(db: AsyncSession, user_id: int, *, offset: int, limit: int):
    query = _owner_tasks(user_id).where(BinaryChangeResult.succeeded_at.is_not(None))
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    tasks = (await db.execute(query.order_by(BinaryChangeResult.succeeded_at.desc(), BinaryChangeResult.id.desc())
                              .limit(limit).offset(offset))).all()
    return tasks, total


async def get_inference_result(db: AsyncSession, result_id: str, *, lock: bool = False) -> BinaryChangeResult | None:
    return await db.get(BinaryChangeResult, result_id, with_for_update=lock, populate_existing=lock)


def save_inference_artifact(row: BinaryChangeResult, artifact: BinaryArtifactMetadata) -> None:
    row.artifact = artifact


async def backfill_result_areas(
    db: AsyncSession, task_id: str, artifact: BinaryArtifactMetadata, areas: BinaryAreaSummary,
) -> None:
    await db.execute(update(BinaryChangeResult).where(
        BinaryChangeResult.id == task_id,
        BinaryChangeResult.artifact["sha256"].as_string() == artifact["sha256"],
        BinaryChangeResult.artifact["areas"].as_string().is_(None),
    ).values(artifact={**artifact, "areas": areas}).execution_options(synchronize_session=False))


async def matching_tasks(
    db: AsyncSession, user_id: int, identity: str,
) -> Sequence[tuple[BinaryChangeResult, InferenceJob]]:
    query = (_owner_tasks(user_id).where(BinaryChangeResult.identity_sha256 == identity, or_(
        BinaryChangeResult.succeeded_at.is_not(None), InferenceJob.finished_at.is_(None), InferenceJob.status == "SUCCEEDED",
    )).order_by(InferenceJob.created_at, InferenceJob.id).execution_options(populate_existing=True))
    return [(row, job) for row, job in await db.execute(query)]


def _select_task_for_result(user_id: int, result_id: str, personal_task_id: int | None, *, current_only: bool = False):
    query = select(PersonalTask).join(PersonalTaskAttempt).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == "binary_change", PersonalTaskAttempt.business_id == result_id,
    )
    is_current = PersonalTask.current_attempt_no == PersonalTaskAttempt.attempt_no
    uses_result_now = is_current & PersonalTaskAttempt.status.not_in(("CANCELLED", "STOPPING", "STOPPED"))
    if personal_task_id is not None:
        query = query.where(PersonalTask.id == personal_task_id)
    if current_only:
        query = query.where(uses_result_now)
    elif personal_task_id is None:
        # A result-only lookup reports the task that still uses the shared job.
        query = query.order_by(uses_result_now.desc())
    return query.order_by(is_current.desc(), PersonalTaskAttempt.attempt_no, PersonalTask.id).limit(1)


async def task_for_result(
    db: AsyncSession, user_id: int, result_id: str, personal_task_id: int | None = None, *, current_only: bool = False,
) -> PersonalTask | None:
    query = _select_task_for_result(user_id, result_id, personal_task_id, current_only=current_only)
    return await db.scalar(query.execution_options(populate_existing=True))


def _select_latest_success(user_id: int, personal_task_id: int | SQLColumnExpression[int]):
    return (select(BinaryChangeResult.id).join(
        PersonalTaskAttempt, PersonalTaskAttempt.business_id == BinaryChangeResult.id,
    ).where(BinaryChangeResult.user_id == user_id, BinaryChangeResult.succeeded_at.is_not(None),
            PersonalTaskAttempt.task_id == personal_task_id,
            PersonalTaskAttempt.status.not_in(("CANCELLED", "STOPPING", "STOPPED")))
        .order_by(PersonalTaskAttempt.attempt_no.desc()).limit(1))


async def latest_success_for_task(db: AsyncSession, user_id: int, personal_task_id: int) -> str | None:
    return await db.scalar(_select_latest_success(user_id, personal_task_id))


async def task_progress(
    db: AsyncSession, user_id: int, result_id: str, personal_task_id: int | None,
) -> tuple[PersonalTask, list[PersonalTaskAttempt], str | None] | None:
    latest_success = _select_latest_success(user_id, PersonalTask.id).correlate(PersonalTask).scalar_subquery()
    selected_task = _select_task_for_result(user_id, result_id, personal_task_id).add_columns(
        latest_success.label("history_task_id"),
    ).subquery()
    personal = aliased(PersonalTask, selected_task)
    attempt = PersonalTaskAttempt
    query = (select(personal, attempt, selected_task.c.history_task_id).join(attempt, attempt.task_id == personal.id)
             .order_by(attempt.attempt_no).execution_options(populate_existing=True))
    rows = (await db.execute(query)).all()
    if not rows:
        return None
    task, _, history_task_id = rows[0]
    return task, [saved_attempt for _, saved_attempt, _ in rows], history_task_id


def add_task(
    db: AsyncSession, user_id: int, identity: str, inputs: list[dict], model: dict,
) -> tuple[BinaryChangeResult, InferenceJob]:
    row = BinaryChangeResult(id=uuid4().hex, user_id=user_id, identity_sha256=identity, inputs=inputs, model=model)
    db.add(row)
    job = add_job(db, model["version_id"], inputs[0]["path"], binary_result_id=row.id)
    return row, job


def requeue_task(job: InferenceJob, row: BinaryChangeResult) -> None:
    job.requeue(version_id=row.model["version_id"], image_path=row.inputs[0]["path"])
    job.created_at = datetime.now(timezone.utc)


async def unfinished_results_and_repairs(
    db: AsyncSession, user_id: int,
) -> tuple[list[tuple[str, str, str]], list[tuple[int, str, str]]]:
    results = await db.execute(select(BinaryChangeResult.id, InferenceJob.id, InferenceJob.status).join(
        InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
    ).where(BinaryChangeResult.user_id == user_id, InferenceJob.finished_at.is_(None)))
    repairs = await db.execute(select(BinaryChangeRepair.personal_task_id, InferenceJob.id, InferenceJob.status).join(
        InferenceJob, InferenceJob.binary_repair_id == BinaryChangeRepair.id,
    ).where(BinaryChangeRepair.user_id == user_id, InferenceJob.finished_at.is_(None)))
    return ([(result_id, job_id, status) for result_id, job_id, status in results],
            [(task_id, job_id, status) for task_id, job_id, status in repairs])
