from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeRepair, BinaryChangeRepairRequest, BinaryChangeResult
from models.inference_jobs import InferenceJob
from models.personal_tasks import PersonalTask, PersonalTaskAttempt


async def get_repair(db: AsyncSession, repair_id: str) -> BinaryChangeRepair | None:
    return await db.get(BinaryChangeRepair, repair_id)


async def get_history(
    db: AsyncSession, user_id: int, result_id: str, *, lock: bool = False,
) -> BinaryChangeResult | None:
    query = select(BinaryChangeResult).where(
        BinaryChangeResult.id == result_id, BinaryChangeResult.user_id == user_id,
        BinaryChangeResult.succeeded_at.is_not(None),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


def add_repair_request(db: AsyncSession, repair: BinaryChangeRepair, request_id: UUID) -> None:
    db.add(BinaryChangeRepairRequest(user_id=repair.user_id, request_id=request_id, repair_id=repair.id))


def _owner_repairs(user_id: int):
    return select(BinaryChangeRepair, InferenceJob).join(
        InferenceJob, InferenceJob.binary_repair_id == BinaryChangeRepair.id,
    ).where(BinaryChangeRepair.user_id == user_id)


async def get_request(
    db: AsyncSession, user_id: int, request_id: UUID,
) -> tuple[BinaryChangeRepair, InferenceJob] | None:
    row = (await db.execute(_owner_repairs(user_id).join(
        BinaryChangeRepairRequest, BinaryChangeRepairRequest.repair_id == BinaryChangeRepair.id,
    ).where(BinaryChangeRepairRequest.user_id == user_id, BinaryChangeRepairRequest.request_id == request_id)
        .execution_options(populate_existing=True))).one_or_none()
    return (row[0], row[1]) if row is not None else None


async def latest_repair(
    db: AsyncSession, user_id: int, result_id: str,
) -> tuple[BinaryChangeRepair, InferenceJob] | None:
    row = (await db.execute(_owner_repairs(user_id).where(BinaryChangeRepair.result_id == result_id)
                           .order_by(InferenceJob.created_at.desc(), InferenceJob.id.desc()).limit(1)
                           .execution_options(populate_existing=True))).one_or_none()
    return (row[0], row[1]) if row is not None else None


async def same_source_copies(db: AsyncSession, row: BinaryChangeResult, digest: str) -> Sequence[str]:
    return (await db.scalars(select(BinaryChangeResult.id).where(
        BinaryChangeResult.id != row.id, BinaryChangeResult.user_id == row.user_id,
        BinaryChangeResult.identity_sha256 == row.identity_sha256, BinaryChangeResult.succeeded_at.is_not(None),
        BinaryChangeResult.artifact["sha256"].as_string() == digest,
    ).order_by(BinaryChangeResult.succeeded_at.desc(), BinaryChangeResult.id))).all()


async def deletion_scope(
    db: AsyncSession, user_id: int, result_ids: Sequence[str],
) -> tuple[list[int], list[int]]:
    task_id = BinaryChangeRepair.personal_task_id
    active = InferenceJob.status.in_(("QUEUED", "RUNNING", "STOPPING"))
    published = InferenceJob.status == "SUCCEEDED"
    rows = (await db.execute(select(
        func.max(task_id).filter(active), func.max(task_id).filter(published),
    ).select_from(BinaryChangeRepair).join(InferenceJob, InferenceJob.binary_repair_id == BinaryChangeRepair.id).where(
        BinaryChangeRepair.user_id == user_id, BinaryChangeRepair.result_id.in_(result_ids),
        active | published,
    ).group_by(BinaryChangeRepair.result_id))).all()
    return ([active_id for active_id, _ in rows if active_id is not None],
            [published_id for _, published_id in rows if published_id is not None])


async def lock_processing_attempts(
    db: AsyncSession, user_id: int, result_ids: Sequence[str],
) -> list[tuple[InferenceJob, PersonalTask, PersonalTaskAttempt]]:
    job, task, attempt = InferenceJob, PersonalTask, PersonalTaskAttempt
    rows = await db.execute(select(job, task, attempt).select_from(BinaryChangeRepair).join(
        job, job.binary_repair_id == BinaryChangeRepair.id,
    ).join(task, task.id == BinaryChangeRepair.personal_task_id).join(
        attempt, (attempt.task_id == task.id) & (attempt.attempt_no == task.current_attempt_no),
    ).where(
        BinaryChangeRepair.user_id == user_id, BinaryChangeRepair.result_id.in_(result_ids),
        task.user_id == user_id, task.kind == "binary_repair", attempt.status == "PROCESSING",
    ).order_by(job.id).with_for_update(of=(job, attempt)).execution_options(populate_existing=True))
    return [(job, task, attempt) for job, task, attempt in rows]
