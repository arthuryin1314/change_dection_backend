from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult
from models.inference_jobs import InferenceJob


async def has_unfinished_binary_tasks(db: AsyncSession, user_id: int) -> bool:
    task_id = await db.scalar(select(InferenceJob.id).join(
        BinaryChangeResult, BinaryChangeResult.id == InferenceJob.binary_result_id,
    ).where(
        BinaryChangeResult.user_id == user_id, InferenceJob.finished_at.is_(None),
    ).limit(1))
    return task_id is not None


async def binary_result_ids_for_owner(db: AsyncSession, user_id: int) -> tuple[str, ...]:
    return tuple(await db.scalars(select(BinaryChangeResult.id).where(BinaryChangeResult.user_id == user_id)))
