from collections.abc import Collection, Sequence
from datetime import datetime, timezone

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.change_zip_exports import ChangeZipExport
from models.users import User
from schemas.exports.contracts import ExportStatus


ACTIVE_STATUSES = ("queued", "running")
EXPIRED_REASON = "ZIP 已超过 24 小时，请重新打包。"
SOURCE_DELETED = "原分类对比结果已删除或无权访问。"


async def get_owned(db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False) -> ChangeZipExport | None:
    query = select(ChangeZipExport).where(ChangeZipExport.id == export_id, ChangeZipExport.user_id == user_id)
    return await db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)


async def get_for_task(db: AsyncSession, user_id: int, task_id: int) -> ChangeZipExport | None:
    return await db.scalar(select(ChangeZipExport).where(
        ChangeZipExport.user_id == user_id, ChangeZipExport.task_id == task_id,
    ))


async def latest(db: AsyncSession, user_id: int, result_id: int, *, lock: bool = False) -> ChangeZipExport | None:
    query = select(ChangeZipExport).where(
        ChangeZipExport.user_id == user_id, ChangeZipExport.result_id == result_id,
    ).order_by(ChangeZipExport.id.desc()).limit(1)
    return await db.scalar(query.with_for_update() if lock else query)


async def has_active(db: AsyncSession, user_id: int, downloading_ids: tuple[int, ...]) -> bool:
    return bool(await db.scalar(select(ChangeZipExport.id).where(
        ChangeZipExport.user_id == user_id,
        or_(ChangeZipExport.status.in_(ACTIVE_STATUSES), ChangeZipExport.id.in_(downloading_ids)),
    ).limit(1)))


async def deletion_scope(
    db: AsyncSession, user_id: int, result_ids: Collection[int], *, lock: bool,
) -> list[ChangeZipExport]:
    if not result_ids:
        return []
    query = select(ChangeZipExport).where(
        ChangeZipExport.user_id == user_id, ChangeZipExport.result_id.in_(result_ids),
        ChangeZipExport.status.in_(ACTIVE_STATUSES)
        | (ChangeZipExport.cleaned_at.is_(None)
           & ((ChangeZipExport.status == "ready") | ChangeZipExport.content_sha256.is_not(None))),
    ).order_by(ChangeZipExport.id)
    return list(await db.scalars(query.with_for_update() if lock else query))


async def invalidate_results(
    db: AsyncSession, user_id: int, result_ids: Collection[int],
) -> list[tuple[ChangeZipExport, ExportStatus]]:
    if not result_ids:
        return []
    rows = await db.scalars(select(ChangeZipExport).where(
        ChangeZipExport.user_id == user_id, ChangeZipExport.result_id.in_(result_ids),
    ).with_for_update())
    now = datetime.now(timezone.utc)
    retired = []
    for row in rows:
        retired.append((row, row.status))
        row.status, row.reason, row.updated_at = "unavailable", SOURCE_DELETED, now
    return retired


async def invalidate_user(db: AsyncSession, user_id: int) -> None:
    await db.execute(update(ChangeZipExport).where(ChangeZipExport.user_id == user_id).values(
        status="unavailable", reason=SOURCE_DELETED, updated_at=datetime.now(timezone.utc),
    ))


async def next_pending(db: AsyncSession) -> tuple[int, int, int] | None:
    row = (await db.execute(select(ChangeZipExport.id, ChangeZipExport.user_id, ChangeZipExport.result_id).where(
        ChangeZipExport.status.in_(ACTIVE_STATUSES),
    ).order_by(ChangeZipExport.id).limit(1))).one_or_none()
    return None if row is None else (row.id, row.user_id, row.result_id)


async def requeue_interrupted(db: AsyncSession, now: datetime) -> None:
    await db.execute(update(ChangeZipExport).where(ChangeZipExport.status == "running").values(
        status="queued", progress=0, updated_at=now,
    ))


async def update_progress(db: AsyncSession, export_id: int, progress: int, now: datetime) -> bool:
    result = await db.execute(update(ChangeZipExport).where(
        ChangeZipExport.id == export_id, ChangeZipExport.status == "running",
    ).values(progress=progress, updated_at=now).returning(ChangeZipExport.id))
    return result.scalar_one_or_none() is not None


async def expire_ready(db: AsyncSession, now: datetime) -> None:
    await db.execute(update(ChangeZipExport).where(
        ChangeZipExport.status == "ready", ChangeZipExport.expires_at <= now,
    ).values(status="expired", reason=EXPIRED_REASON, updated_at=now))


async def needing_cleanup(db: AsyncSession) -> list[ChangeZipExport]:
    return list(await db.scalars(select(ChangeZipExport).where(
        ChangeZipExport.cleaned_at.is_(None), ChangeZipExport.status.in_(("failed", "expired", "unavailable")),
    ).order_by(ChangeZipExport.id)))


async def record_cleaned(db: AsyncSession, products: Sequence[tuple[int, str, str | None]], now: datetime) -> None:
    await db.execute(update(ChangeZipExport).where(or_(*(
        and_(ChangeZipExport.id == export_id, ChangeZipExport.status == status,
             ChangeZipExport.reason.is_not_distinct_from(reason))
        for export_id, status, reason in products
    ))).values(cleaned_at=now, cleanup_snapshot=None))


async def remove_orphans(db: AsyncSession) -> None:
    await db.execute(delete(ChangeZipExport).where(
        ChangeZipExport.cleaned_at.is_not(None), ~exists(select(User.id).where(User.id == ChangeZipExport.user_id)),
    ))
