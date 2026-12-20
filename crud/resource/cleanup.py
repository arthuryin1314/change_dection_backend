from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult


async def try_asset_record_lock(db: AsyncSession, record_id: str) -> bool:
    # The lock is released by PostgreSQL only after the writing transaction ends.
    return bool(await db.scalar(select(func.pg_try_advisory_xact_lock(
        func.hashtextextended(f"image-asset:{record_id}", 0),
    ))))


async def lock_binary_results_if_present(db: AsyncSession, result_ids: list[str]) -> bool:
    results = await db.scalars(
        select(BinaryChangeResult.id)
        .where(BinaryChangeResult.id.in_(result_ids))
        .order_by(BinaryChangeResult.id)
        .with_for_update()
    )
    return bool(results.first())
