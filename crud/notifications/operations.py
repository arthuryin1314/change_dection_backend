from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.notifications import NotificationOperation, NotificationOutcome, OperationNotification
from models.users import User


def add_operation(db: AsyncSession, operation: NotificationOperation) -> None:
    db.add(operation)


async def get_operation(db: AsyncSession, operation_type: str, operation_id: UUID) -> NotificationOperation | None:
    return await db.get(NotificationOperation, (operation_type, operation_id))


async def discard_pending_operation(db: AsyncSession, operation_type: str, operation_id: UUID) -> None:
    await db.execute(delete(NotificationOperation).where(
        NotificationOperation.operation_type == operation_type, NotificationOperation.operation_id == operation_id,
        NotificationOperation.outcome.is_(None),
    ))


async def lock_recipient(db: AsyncSession, user_id: int) -> bool:
    return await db.scalar(select(User.id).where(User.id == user_id).with_for_update()) is not None


async def set_terminal_outcome(
    db: AsyncSession, operation_type: str, operation_id: UUID, outcome: NotificationOutcome,
) -> bool:
    query = update(NotificationOperation).where(
        NotificationOperation.operation_type == operation_type,
        NotificationOperation.operation_id == operation_id,
        NotificationOperation.outcome.is_(None),
    ).values(outcome=outcome).returning(NotificationOperation.operation_id)
    return await db.scalar(query) is not None


def add_notification(db: AsyncSession, notification: OperationNotification) -> None:
    db.add(notification)


async def detach_targets(db: AsyncSession, operation_type: str, target_ids: Sequence[int]) -> None:
    await db.execute(update(OperationNotification).where(
        OperationNotification.operation_type == operation_type,
        OperationNotification.target_id.in_(target_ids),
    ).values(target_id=None, target_expires_at=None))
