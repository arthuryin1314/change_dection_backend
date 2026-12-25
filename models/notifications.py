"""Durable operation results, the personal inbox and its reminder progress."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text, UniqueConstraint, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


NotificationOutcome = Literal["success", "failed", "partial", "cancelled", "stopped"]


class NotificationOperation(Base):
    __tablename__ = "notification_operations"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('success', 'failed', 'partial', 'cancelled', 'stopped')",
            name="ck_notification_operation_outcome",
        ),
    )

    operation_type: Mapped[str] = mapped_column(String(64), primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    initiator_id: Mapped[int] = mapped_column(ForeignKey("user_info.id", ondelete="CASCADE"), index=True)
    outcome: Mapped[NotificationOutcome | None] = mapped_column(String(16))


class OperationNotification(Base):
    __tablename__ = "operation_notifications"
    __table_args__ = (
        ForeignKeyConstraint(
            ["operation_type", "operation_id"],
            ["notification_operations.operation_type", "notification_operations.operation_id"],
            ondelete="CASCADE", name="fk_operation_notification_registration",
        ),
        UniqueConstraint("operation_type", "operation_id", name="uq_operation_notification"),
        Index("ix_operation_notifications_inbox", "recipient_id", "id"),
        Index("ix_operation_notifications_unread", "recipient_id", postgresql_where=text("read_at IS NULL")),
        Index("ix_operation_notifications_read_expiry", "read_at", postgresql_where=text("read_at IS NOT NULL")),
        Index("ix_operation_notifications_target", "operation_type", "target_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    operation_type: Mapped[str] = mapped_column(String(64))
    operation_id: Mapped[UUID] = mapped_column(Uuid)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("user_info.id", ondelete="CASCADE"))
    outcome: Mapped[NotificationOutcome] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    target_id: Mapped[int | None]
    target_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotificationReminderProgress(Base):
    __tablename__ = "notification_reminder_progress"

    user_id: Mapped[int] = mapped_column(ForeignKey("user_info.id", ondelete="CASCADE"), primary_key=True)
    cursor: Mapped[int] = mapped_column(BigInteger)
