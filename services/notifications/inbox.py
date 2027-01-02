from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import lock_user_admin_status
from crud.notifications import inbox
from models.notifications import OperationNotification
from schemas.notifications.contracts import (
    NotificationChangeMappingTarget, NotificationImageTarget, NotificationItem, NotificationPage, NotificationReminders,
    NotificationTarget, NotificationTaskTarget,
    OpenedNotification, ReminderCounts,
)


REMINDER_PAGE_SIZE = 20
OpenedTarget = NotificationTarget | NotificationTaskTarget | NotificationImageTarget | NotificationChangeMappingTarget


class NotificationNotFound(Exception):
    pass


class NotificationAccountMissing(Exception):
    pass


@dataclass(frozen=True)
class NotificationAccess:
    can_view: Callable[[bool], bool]
    resolve: Callable[[AsyncSession, int, int], Awaitable[OpenedTarget]]


def visible_types(rules: Mapping[str, NotificationAccess], is_admin: bool) -> set[str]:
    return {operation_type for operation_type, rule in rules.items() if rule.can_view(is_admin)}


async def _lock_current_account(db: AsyncSession, user_id: int) -> bool:
    is_admin = await lock_user_admin_status(db, user_id)
    if is_admin is None:
        raise NotificationAccountMissing
    return is_admin


def _item(notification: OperationNotification, allowed_types: set[str]) -> NotificationItem:
    allowed = notification.operation_type in allowed_types
    return NotificationItem(
        id=notification.id, operation_type=notification.operation_type,
        outcome=notification.outcome if allowed else None,
        title=notification.title if allowed else "消息内容无权查看",
        reason=notification.reason if allowed else None,
        created_at=notification.created_at, read_at=notification.read_at,
    )


async def get_page(
    db: AsyncSession, user_id: int, is_admin: bool, rules: Mapping[str, NotificationAccess],
    *, limit: int, before_id: int | None,
) -> NotificationPage:
    page = await inbox.list_page(db, user_id, limit=limit + 1, before_id=before_id)
    allowed_types = visible_types(rules, is_admin)
    return NotificationPage(
        items=[_item(notification, allowed_types) for notification in page[:limit]],
        next_before_id=page[limit - 1].id if len(page) > limit else None,
    )


async def _resolve_target(
    db: AsyncSession, notification: OperationNotification, access: NotificationAccess | None,
) -> OpenedTarget:
    if access is None:
        return NotificationTarget(status="forbidden")
    if notification.target_id is None:
        return NotificationTarget(status="deleted")
    if notification.target_expires_at is not None and notification.target_expires_at <= datetime.now(timezone.utc):
        return NotificationTarget(status="expired")
    return await access.resolve(db, notification.target_id, notification.recipient_id)


async def mark_read(db: AsyncSession, user_id: int, notification_id: int) -> int:
    await _lock_current_account(db, user_id)
    if await inbox.mark_one_read(db, user_id, notification_id) is None:
        raise NotificationNotFound
    count = await inbox.unread_count(db, user_id)
    await db.commit()
    return count


async def open_notification(
    db: AsyncSession, user_id: int, notification_id: int, rules: Mapping[str, NotificationAccess],
) -> OpenedNotification:
    is_admin = await _lock_current_account(db, user_id)
    notification = await inbox.mark_one_read(db, user_id, notification_id)
    if notification is None:
        raise NotificationNotFound
    allowed_types = visible_types(rules, is_admin)
    target = await _resolve_target(
        db, notification, rules[notification.operation_type] if notification.operation_type in allowed_types else None,
    )
    result = OpenedNotification(
        item=_item(notification, allowed_types), target=target, unread_count=await inbox.unread_count(db, user_id),
    )
    await db.commit()
    return result


async def mark_all_read(db: AsyncSession, user_id: int) -> tuple[int, int]:
    await _lock_current_account(db, user_id)
    await inbox.mark_all_read(db, user_id)
    count, latest_id, _ = await inbox.unread_summary(db, user_id)
    await db.commit()
    return count, latest_id


async def preview_clear_read(db: AsyncSession, user_id: int) -> tuple[int, datetime]:
    # Wait for any in-flight read to commit before capturing the cutoff.
    await _lock_current_account(db, user_id)
    count, before = await inbox.read_clear_preview(db, user_id)
    await db.commit()
    return count, before


async def clear_read(db: AsyncSession, user_id: int, before: datetime) -> int:
    await _lock_current_account(db, user_id)
    count = await inbox.clear_read_before(db, user_id, before)
    await db.commit()
    return count


async def claim_reminders(
    db: AsyncSession, user_id: int, mode: Literal["offline", "online"], rules: Mapping[str, NotificationAccess],
) -> NotificationReminders:
    # Issuers lock this same account before assigning a notification id.
    is_admin = await _lock_current_account(db, user_id)
    allowed_types = visible_types(rules, is_admin)
    progress = await inbox.get_reminder_progress(db, user_id)
    items: list[NotificationItem] = []
    counts = ReminderCounts()
    has_more = False
    if mode == "offline":
        for operation_type, outcome, count, newest_id in await inbox.count_reminders(
            db, user_id, after_id=progress.cursor,
        ):
            progress.cursor = max(progress.cursor, newest_id)
            if operation_type in allowed_types:
                setattr(counts, outcome, getattr(counts, outcome) + count)
    else:
        page = await inbox.list_reminders(db, user_id, after_id=progress.cursor, limit=REMINDER_PAGE_SIZE + 1)
        has_more = len(page) > REMINDER_PAGE_SIZE
        items = [_item(notification, allowed_types) for notification in page[:REMINDER_PAGE_SIZE]]
        if items:
            progress.cursor = items[-1].id
    result = NotificationReminders(cursor=progress.cursor, items=items, counts=counts, has_more=has_more)
    await db.commit()
    return result
