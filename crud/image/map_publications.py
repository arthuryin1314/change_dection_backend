from collections.abc import Collection
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from models.image_map_publications import ImageMapPublication, SidecarFiles


def add(db: AsyncSession, publication: ImageMapPublication) -> None:
    db.add(publication)


async def get(db: AsyncSession, batch: UUID, *, lock: bool = False) -> ImageMapPublication | None:
    query = select(ImageMapPublication).where(ImageMapPublication.id == batch)
    if lock:
        query = query.with_for_update()
    return await db.scalar(query)


async def list_current(
    db: AsyncSession, user_id: int, versions: Collection[tuple[int, str]],
) -> list[ImageMapPublication]:
    if not versions:
        return []
    result = await db.scalars(select(ImageMapPublication).where(
        ImageMapPublication.user_id == user_id,
        tuple_(ImageMapPublication.image_id, ImageMapPublication.content_version).in_(versions),
    ))
    return list(result)


async def pending_image_ids(db: AsyncSession, user_id: int) -> list[int]:
    return list(await db.scalars(select(ImageMapPublication.image_id).where(
        ImageMapPublication.user_id == user_id,
        ImageMapPublication.status.in_(("pending", "publishing")),
    ).order_by(ImageMapPublication.image_id)))


async def sources_in_use(db: AsyncSession, paths: set[str]) -> set[str]:
    if not paths:
        return set()
    rows = await db.scalars(select(ImageMapPublication.source_path).where(
        ImageMapPublication.source_path.in_(paths), ImageMapPublication.status == "publishing",
    ))
    return set(rows)


async def layer_sidecars(db: AsyncSession, batches: set[UUID]) -> dict[UUID, SidecarFiles]:
    if not batches:
        return {}
    rows = await db.execute(select(ImageMapPublication.id, ImageMapPublication.sidecars).where(
        ImageMapPublication.id.in_(batches), ImageMapPublication.sidecars.is_not(None),
    ))
    return {batch: assets for batch, assets in rows if assets is not None}
