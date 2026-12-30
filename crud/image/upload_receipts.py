from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.images import ImageUploadReceipt
from schemas.image.upload_id import UploadId


async def get_receipt(db: AsyncSession, user_id: int, upload_id: UploadId) -> ImageUploadReceipt | None:
    return await db.get(ImageUploadReceipt, (user_id, upload_id), populate_existing=True)


async def get_receipt_for_storage(db: AsyncSession, storage_id: UploadId) -> ImageUploadReceipt | None:
    return await db.scalar(select(ImageUploadReceipt).where(ImageUploadReceipt.storage_id == storage_id))


async def insert_receipt(
    db: AsyncSession, user_id: int, upload_id: UploadId, storage_id: UploadId, binding: dict[str, Any],
) -> ImageUploadReceipt | None:
    return await db.scalar(
        insert(ImageUploadReceipt)
        .values(user_id=user_id, upload_id=upload_id, storage_id=storage_id, **binding)
        .on_conflict_do_nothing(index_elements=[ImageUploadReceipt.user_id, ImageUploadReceipt.upload_id])
        .returning(ImageUploadReceipt),
    )
