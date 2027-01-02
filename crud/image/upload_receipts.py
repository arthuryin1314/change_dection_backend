from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.images import ImageUploadReceipt
from schemas.image.upload_id import UploadId


async def get_receipt(db: AsyncSession, user_id: int, upload_id: UploadId) -> ImageUploadReceipt | None:
    return await db.get(ImageUploadReceipt, (user_id, upload_id), populate_existing=True)


async def get_receipt_for_storage(db: AsyncSession, storage_id: UploadId) -> ImageUploadReceipt | None:
    return await db.scalar(select(ImageUploadReceipt).where(ImageUploadReceipt.storage_id == storage_id))


async def open_for_owner(db: AsyncSession, user_id: int) -> list[ImageUploadReceipt]:
    rows = await db.scalars(select(ImageUploadReceipt).where(
        ImageUploadReceipt.user_id == user_id, ImageUploadReceipt.status == "open",
    ))
    return list(rows)


async def storage_ids_for_owner(db: AsyncSession, user_id: int) -> list[UploadId]:
    rows = await db.scalars(select(ImageUploadReceipt.storage_id).where(ImageUploadReceipt.user_id == user_id))
    return [UploadId(storage_id) for storage_id in rows]


async def insert_receipt(
    db: AsyncSession, user_id: int, upload_id: UploadId, storage_id: UploadId, binding: dict[str, Any],
) -> ImageUploadReceipt | None:
    return await db.scalar(
        insert(ImageUploadReceipt)
        .values(user_id=user_id, upload_id=upload_id, storage_id=storage_id, **binding)
        .on_conflict_do_nothing(index_elements=[ImageUploadReceipt.user_id, ImageUploadReceipt.upload_id])
        .returning(ImageUploadReceipt),
    )


async def expire_replacements(db: AsyncSession, user_id: int, image_id: int) -> list[UploadId]:
    retired = await db.scalars(
        update(ImageUploadReceipt).where(
            ImageUploadReceipt.user_id == user_id,
            ImageUploadReceipt.target_image_id == image_id,
            ImageUploadReceipt.status == "open",
        ).values(status="expired").returning(ImageUploadReceipt.storage_id),
    )
    return [UploadId(storage_id) for storage_id in retired]


async def close_open_receipt(
    db: AsyncSession, user_id: int, upload_id: UploadId, status: Literal["cancelled", "expired"],
) -> None:
    await db.execute(update(ImageUploadReceipt).where(
        ImageUploadReceipt.user_id == user_id, ImageUploadReceipt.upload_id == upload_id,
        ImageUploadReceipt.status == "open",
    ).values(status=status))
