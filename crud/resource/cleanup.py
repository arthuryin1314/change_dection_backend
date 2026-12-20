from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult


async def try_asset_record_lock(db: AsyncSession, record_id: str) -> bool:
    # The lock is released by PostgreSQL only after the writing transaction ends.
    return bool(await db.scalar(select(func.pg_try_advisory_xact_lock(
        func.hashtextextended(f"image-asset:{record_id}", 0),
    ))))


async def lock_history_result_if_present(
    db: AsyncSession, identification_result_ids: Sequence[str], comparison_result_ids: Sequence[int],
    binary_result_ids: Sequence[str],
) -> bool:
    for model, result_ids in (
        (ClassificationResult, identification_result_ids),
        (ChangeResult, comparison_result_ids),
        (BinaryChangeResult, binary_result_ids),
    ):
        if result_ids and await db.scalar(
            select(model.id).where(model.id.in_(result_ids)).order_by(model.id).limit(1).with_for_update()
        ) is not None:
            return True
    return False
