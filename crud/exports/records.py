from collections.abc import Collection, Sequence
from datetime import datetime, timezone

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.exports import VectorExport
from models.users import User
from schemas.exports.contracts import ExportSource, ExportStatus, VectorExportRequest


ACTIVE_STATUSES = ("queued", "running")
_CLEANUP_STATUSES = ("failed", "expired", "unavailable")
EXPIRED_REASON = "矢量文件已超过 24 小时，请重新生成。"
SOURCE_DELETED = "原结果已删除，矢量文件不可下载。"


async def get_owned(db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False) -> VectorExport | None:
    query = select(VectorExport).where(VectorExport.id == export_id, VectorExport.user_id == user_id)
    return await db.scalar(query.with_for_update() if lock else query)


async def get_for_task(db: AsyncSession, user_id: int, task_id: int) -> VectorExport | None:
    return await db.scalar(select(VectorExport).where(VectorExport.user_id == user_id, VectorExport.task_id == task_id))


async def latest(
    db: AsyncSession, user_id: int, request: VectorExportRequest, *, lock: bool = False,
) -> VectorExport | None:
    query = select(VectorExport).where(
        VectorExport.user_id == user_id, VectorExport.source == request.source,
        VectorExport.result_id == request.result_id, VectorExport.format == request.format,
    ).order_by(VectorExport.id.desc()).limit(1)
    return await db.scalar(query.with_for_update() if lock else query)


async def has_active_exports(db: AsyncSession, user_id: int) -> bool:
    return (await db.scalar(select(VectorExport.id).where(
        VectorExport.user_id == user_id, VectorExport.status.in_(ACTIVE_STATUSES),
    ).limit(1))) is not None


def _results_filter(user_id: int, source: ExportSource, result_ids: Collection[str | int]):
    return (
        VectorExport.user_id == user_id, VectorExport.source == source,
        VectorExport.result_id.in_([str(result_id) for result_id in result_ids]),
        VectorExport.reason.is_distinct_from(SOURCE_DELETED),
    )


async def deletion_scope(
    db: AsyncSession, user_id: int, source: ExportSource, result_ids: Collection[str | int], *, lock: bool,
) -> list[VectorExport]:
    if not result_ids:
        return []
    query = select(VectorExport).where(
        *_results_filter(user_id, source, result_ids),
        VectorExport.status.in_(ACTIVE_STATUSES)
        | (VectorExport.cleaned_at.is_(None)
           & ((VectorExport.status == "ready") | VectorExport.content_sha256.is_not(None))),
    ).order_by(VectorExport.id)
    return list((await db.scalars(query.with_for_update() if lock else query)).all())


async def invalidate_results(
    db: AsyncSession, user_id: int, source: ExportSource, result_ids: Collection[str | int],
) -> list[tuple[VectorExport, ExportStatus]]:
    if not result_ids:
        return []
    rows = await db.scalars(select(VectorExport).where(
        *_results_filter(user_id, source, result_ids),
    ).with_for_update())
    now = datetime.now(timezone.utc)
    retired = []
    for row in rows:
        retired.append((row, row.status))
        row.status, row.reason, row.updated_at = "unavailable", SOURCE_DELETED, now
    return retired


async def invalidate_user(db: AsyncSession, user_id: int) -> None:
    await db.execute(update(VectorExport).where(VectorExport.user_id == user_id).values(
        status="unavailable", reason=SOURCE_DELETED, source_name=None, updated_at=datetime.now(timezone.utc),
    ))


async def next_pending(db: AsyncSession) -> tuple[int, int] | None:
    row = (await db.execute(select(VectorExport.id, VectorExport.user_id)
                            .where(VectorExport.status.in_(ACTIVE_STATUSES))
                            .order_by(VectorExport.id).limit(1))).one_or_none()
    return None if row is None else (row.id, row.user_id)


async def requeue_interrupted(db: AsyncSession, now: datetime) -> None:
    await db.execute(update(VectorExport).where(VectorExport.status == "running").values(status="queued", updated_at=now))


async def expire_ready(db: AsyncSession, now: datetime) -> None:
    await db.execute(update(VectorExport).where(VectorExport.status == "ready", VectorExport.expires_at <= now)
                     .values(status="expired", reason=EXPIRED_REASON, updated_at=now))


async def needing_cleanup(db: AsyncSession) -> list[VectorExport]:
    return list(await db.scalars(select(VectorExport).where(
        VectorExport.cleaned_at.is_(None), VectorExport.status.in_(_CLEANUP_STATUSES),
    ).order_by(VectorExport.id)))


async def record_cleaned(db: AsyncSession, products: Sequence[tuple[int, str, str | None]], now: datetime) -> None:
    await db.execute(update(VectorExport).where(or_(*(
        and_(VectorExport.id == export_id, VectorExport.status == status,
             VectorExport.reason.is_not_distinct_from(reason))
        for export_id, status, reason in products
    ))).values(cleaned_at=now, cleanup_snapshot=None))


async def remove_orphan_records(db: AsyncSession) -> None:
    await db.execute(delete(VectorExport).where(
        VectorExport.cleaned_at.is_not(None), ~exists(select(User.id).where(User.id == VectorExport.user_id)),
    ))
