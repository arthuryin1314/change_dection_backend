"""Database reads for PDF thumbnail preparation and cleanup."""

from datetime import datetime
from typing import Literal, cast

from sqlalchemy import ColumnElement, SQLColumnExpression, literal_column, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult
from models.classification_results import ClassificationResult
from models.images import Image


ThumbnailKind = Literal["original", "classification", "binary"]
ThumbnailSource = Image | ClassificationResult | BinaryChangeResult
SourceModel = type[Image] | type[ClassificationResult] | type[BinaryChangeResult]
SourceId = int | str
RecentCursor = tuple[datetime, SourceId]

_SOURCES: dict[ThumbnailKind, tuple[SourceModel, SQLColumnExpression[datetime | None], tuple[ColumnElement[bool], ...]]] = {
    "original": (Image, Image.upload_time, (Image.img_path.is_not(None), Image.content_sha256.is_not(None))),
    "classification": (
        ClassificationResult, ClassificationResult.completed_at,
        (ClassificationResult.status == literal_column("'SUCCEEDED'"), ClassificationResult.classes_path.is_not(None),
         ClassificationResult.valid_mask_path.is_not(None)),
    ),
    "binary": (BinaryChangeResult, BinaryChangeResult.succeeded_at, (BinaryChangeResult.succeeded_at.is_not(None),)),
}


async def next_recent(
    db: AsyncSession, kind: ThumbnailKind, after: RecentCursor,
) -> tuple[ThumbnailSource, datetime] | None:
    model, published, eligible = _SOURCES[kind]
    query = select(model, published).where(
        *eligible, published.is_not(None), tuple_(published, model.id) > tuple_(*after),
    ).order_by(published, model.id).limit(1)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        return None
    source, published_at = row
    assert published_at is not None
    return cast(ThumbnailSource, source), published_at


async def next_existing(db: AsyncSession, kind: ThumbnailKind, after: SourceId) -> ThumbnailSource | None:
    model, _, eligible = _SOURCES[kind]
    query = select(model).where(*eligible, model.id > after).order_by(model.id).limit(1)
    return await db.scalar(query)


async def get_scope_source(
    db: AsyncSession, user_id: int, kind: ThumbnailKind, owner_id: SourceId,
) -> ThumbnailSource | None:
    model, _, _ = _SOURCES[kind]
    return await db.scalar(select(model).where(model.id == owner_id, model.user_id == user_id))


async def referenced_binary_originals(
    db: AsyncSession, user_id: int, image_id: SourceId,
) -> set[tuple[str, str | None]]:
    before, after = BinaryChangeResult.inputs[0], BinaryChangeResult.inputs[1]
    before_matches = before["id"].as_string() == str(image_id)
    after_matches = after["id"].as_string() == str(image_id)
    rows = await db.execute(select(
        before["sha256"].as_string(), before["mask_sha256"].as_string(), before_matches,
        after["sha256"].as_string(), after["mask_sha256"].as_string(), after_matches,
    ).where(BinaryChangeResult.user_id == user_id, or_(before_matches, after_matches)))
    sources = set()
    for before_sha, before_mask, before_found, after_sha, after_mask, after_found in rows:
        if before_found and before_sha is not None:
            sources.add((before_sha, before_mask))
        if after_found and after_sha is not None:
            sources.add((after_sha, after_mask))
    return sources
