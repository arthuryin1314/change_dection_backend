"""Account-owned submission receipts, separate from reusable classification results."""

from uuid import UUID

from sqlalchemy import BigInteger, ForeignKey, Index, JSON, String, Uuid, false, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class IdentificationRequest(Base):
    __tablename__ = "identification_requests"
    __table_args__ = (
        Index("ix_identification_requests_result", "user_id", "result_id"),
        Index("ix_identification_requests_task", "user_id", "task_id", "attempt_no"),
        Index("uq_identification_requests_attempt_receipt", "task_id", "attempt_no", unique=True,
              postgresql_where=text("is_primary")),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user_info.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    result_id: Mapped[str | None] = mapped_column(String(32))
    task_id: Mapped[int | None]
    attempt_no: Mapped[int | None]
    is_primary: Mapped[bool] = mapped_column(server_default=false())
    selection: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    rejection: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
