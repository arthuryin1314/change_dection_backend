"""Shared transaction-scoped registration and publication for Web and workers."""
from datetime import datetime
import logging
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.notifications import operations
from models.notifications import NotificationOperation, NotificationOutcome, OperationNotification


logger = logging.getLogger(__name__)


async def register_operation(db: AsyncSession, *, operation_type: str, initiator_id: int) -> UUID:
    """Register alongside acceptance after the caller locks and checks the initiator."""
    operation_id = uuid4()
    operations.add_operation(db, NotificationOperation(
        operation_type=operation_type, operation_id=operation_id, initiator_id=initiator_id,
    ))
    return operation_id


async def finish_operation(
    db: AsyncSession, *, operation_type: str, operation_id: UUID, outcome: NotificationOutcome,
    title: str, reason: str | None = None, target_id: int | None = None,
    target_expires_at: datetime | None = None,
    verified_initiator_id: int | None = None,
) -> bool:
    """Persist a final message in the caller's transaction, once per operation.

    A business process can supply the initiator from durable acceptance
    evidence to repair missing notification registration.
    """
    initiator_id = verified_initiator_id
    if initiator_id is None:
        operation = await operations.get_operation(db, operation_type, operation_id)
        if operation is None:
            logger.error("终态回写缺少通知登记 operation_type=%s operation_id=%s", operation_type, operation_id)
            return False
        initiator_id = operation.initiator_id
    # Serializing issuance per recipient makes notification ids safe as a
    # reminder cursor even when independent workers complete concurrently.
    if not await operations.lock_recipient(db, initiator_id):
        return False
    if verified_initiator_id is not None:
        operation = await operations.get_operation(db, operation_type, operation_id)
        if operation is None:
            logger.error("补齐缺失的通知登记 operation_type=%s operation_id=%s", operation_type, operation_id)
            operations.add_operation(db, NotificationOperation(
                operation_type=operation_type, operation_id=operation_id, initiator_id=initiator_id,
            ))
        elif operation.initiator_id != initiator_id:
            logger.error("通知登记与业务发起人不符 operation_type=%s operation_id=%s", operation_type, operation_id)
            return False
    if not await operations.set_terminal_outcome(db, operation_type, operation_id, outcome):
        return False
    operations.add_notification(db, OperationNotification(
        operation_type=operation_type, operation_id=operation_id, recipient_id=initiator_id,
        outcome=outcome, title=title, reason=reason, target_id=target_id, target_expires_at=target_expires_at,
    ))
    return True
