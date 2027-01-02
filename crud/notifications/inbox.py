from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.notifications import NotificationOutcome, NotificationReminderProgress, OperationNotification


READ_RETENTION = timedelta(days=30)


def _active(user_id: int):
    return (
        OperationNotification.recipient_id == user_id,
        or_(OperationNotification.read_at.is_(None), OperationNotification.read_at > _expiry_cutoff()),
    )


def _expiry_cutoff():
    return func.statement_timestamp() - READ_RETENTION


def _unread_count(user_id: int):
    return select(func.count()).select_from(OperationNotification).where(
        OperationNotification.recipient_id == user_id, OperationNotification.read_at.is_(None),
    )


async def unread_count(db: AsyncSession, user_id: int) -> int:
    return (await db.execute(_unread_count(user_id))).scalar_one()


async def unread_summary(
    db: AsyncSession, user_id: int, *, include_active_count: bool = False,
) -> tuple[int, int, int | None]:
    if include_active_count:
        # A visible list needs to detect removal of older read rows even when the badge and newest row stay the same.
        result = (await db.execute(select(
            func.count().filter(OperationNotification.read_at.is_(None)),
            func.coalesce(func.max(OperationNotification.id), 0),
            func.count(),
        ).where(*_active(user_id)))).one()
        return result[0], result[1], result[2]
    latest = select(OperationNotification.id).where(*_active(user_id)).order_by(
        OperationNotification.id.desc(),
    ).limit(1).scalar_subquery()
    result = (await db.execute(select(_unread_count(user_id).scalar_subquery(), func.coalesce(latest, 0)))).one()
    return result[0], result[1], None


async def list_page(
    db: AsyncSession, user_id: int, *, limit: int, before_id: int | None,
) -> Sequence[OperationNotification]:
    query = select(OperationNotification).where(*_active(user_id))
    if before_id is not None:
        query = query.where(OperationNotification.id < before_id)
    return (await db.scalars(query.order_by(OperationNotification.id.desc()).limit(limit))).all()


async def mark_one_read(db: AsyncSession, user_id: int, notification_id: int) -> OperationNotification | None:
    query = update(OperationNotification).where(
        *_active(user_id), OperationNotification.id == notification_id, OperationNotification.read_at.is_(None),
    ).values(read_at=func.clock_timestamp()).returning(OperationNotification)
    changed = (await db.execute(query)).scalar_one_or_none()
    if changed is not None:
        return changed
    return await db.scalar(select(OperationNotification).where(*_active(user_id), OperationNotification.id == notification_id))


async def mark_all_read(db: AsyncSession, user_id: int) -> None:
    await db.execute(update(OperationNotification).where(
        OperationNotification.recipient_id == user_id, OperationNotification.read_at.is_(None),
    ).values(read_at=func.clock_timestamp()))


async def read_clear_preview(db: AsyncSession, user_id: int) -> tuple[int, datetime]:
    query = select(func.count(), func.statement_timestamp()).select_from(OperationNotification).where(
        OperationNotification.recipient_id == user_id, OperationNotification.read_at > _expiry_cutoff(),
        OperationNotification.read_at <= func.statement_timestamp(),
    )
    result = (await db.execute(query)).one()
    return result[0], result[1]


async def clear_read_before(db: AsyncSession, user_id: int, before: datetime) -> int:
    deletion = delete(OperationNotification).where(
        OperationNotification.recipient_id == user_id, OperationNotification.read_at > _expiry_cutoff(),
        OperationNotification.read_at <= func.least(before, func.statement_timestamp()),
    ).returning(OperationNotification.id).cte()
    return (await db.execute(select(func.count()).select_from(deletion))).scalar_one()


async def delete_expired_read(db: AsyncSession) -> None:
    await db.execute(delete(OperationNotification).where(OperationNotification.read_at <= _expiry_cutoff()))


async def get_reminder_progress(db: AsyncSession, user_id: int) -> NotificationReminderProgress:
    progress = await db.get(NotificationReminderProgress, user_id)
    if progress is None:
        progress = NotificationReminderProgress(user_id=user_id, cursor=0)
        db.add(progress)
    return progress


async def list_reminders(
    db: AsyncSession, user_id: int, *, after_id: int, limit: int,
) -> Sequence[OperationNotification]:
    query = select(OperationNotification).where(
        *_active(user_id), OperationNotification.id > after_id,
    ).order_by(OperationNotification.id).limit(limit)
    return (await db.scalars(query)).all()


async def count_reminders(
    db: AsyncSession, user_id: int, *, after_id: int,
) -> Sequence[tuple[str, NotificationOutcome, int, int]]:
    query = select(
        OperationNotification.operation_type, OperationNotification.outcome,
        func.count(), func.max(OperationNotification.id),
    ).where(*_active(user_id), OperationNotification.id > after_id).group_by(
        OperationNotification.operation_type, OperationNotification.outcome,
    )
    groups = await db.execute(query)
    return [(operation_type, outcome, count, newest_id) for operation_type, outcome, count, newest_id in groups]
