"""Owner-scoped submissions, inputs and saved output for binary change detection."""
from datetime import datetime
from typing import NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, JSON, String, Uuid, false, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class BinaryAreaSummary(TypedDict):
    changed_pixels: int
    changed_area_m2: float | None
    valid_area_m2: float | None
    change_ratio: float | None


class BinaryArtifactMetadata(TypedDict):
    width: int
    height: int
    crs: str
    transform: list[float]
    nodata: int
    valid_pixels: int
    changed_pixels: NotRequired[int]
    sha256: str
    areas: NotRequired[BinaryAreaSummary]


class BinaryChangeResult(Base):
    __tablename__ = "binary_change_results"
    __table_args__ = (
        Index("ix_binary_change_results_identity", "user_id", "identity_sha256"),
        Index("ix_binary_report_thumbnail_published", "succeeded_at", "id",
              postgresql_where=text("succeeded_at IS NOT NULL")),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user_info.id", ondelete="CASCADE"))
    identity_sha256: Mapped[str] = mapped_column(String(64))
    inputs: Mapped[list[dict]] = mapped_column(JSON)
    model: Mapped[dict] = mapped_column(JSON)
    artifact: Mapped[BinaryArtifactMetadata | None] = mapped_column(JSON)
    succeeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BinaryChangeRequest(Base):
    __tablename__ = "binary_change_requests"
    __table_args__ = (
        Index("ix_binary_change_requests_result", "user_id", "result_id"),
        Index("ix_binary_change_requests_task", "user_id", "personal_task_id", "attempt_no"),
        Index("uq_binary_change_requests_attempt_receipt", "personal_task_id", "attempt_no", unique=True,
              postgresql_where=text("is_primary")),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user_info.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    result_id: Mapped[str | None] = mapped_column(String(32))
    personal_task_id: Mapped[int | None]
    attempt_no: Mapped[int | None]
    is_primary: Mapped[bool] = mapped_column(server_default=false())
    selection: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    rejection: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class BinaryChangeRepair(Base):
    __tablename__ = "binary_change_repairs"
    __table_args__ = (Index("ix_binary_change_repairs_owner_result", "user_id", "result_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user_info.id", ondelete="CASCADE"))
    # Keep the original reference to recognize delayed requests after history deletion.
    result_id: Mapped[str] = mapped_column(String(32))
    personal_task_id: Mapped[int] = mapped_column(ForeignKey("personal_tasks.id", ondelete="CASCADE"), unique=True)
    primary_request_id: Mapped[UUID] = mapped_column(Uuid)
    comparison: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class BinaryChangeRepairRequest(Base):
    __tablename__ = "binary_change_repair_requests"

    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user_info.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    repair_id: Mapped[str] = mapped_column(ForeignKey("binary_change_repairs.id", ondelete="CASCADE"), index=True)
