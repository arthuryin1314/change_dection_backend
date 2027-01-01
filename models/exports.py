from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, JSON, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base
from schemas.exports.contracts import ExportFormat, ExportSource, ExportStatus


class VectorExport(Base):
    __tablename__ = "vector_exports"
    __table_args__ = (
        CheckConstraint("source IN ('identification', 'classification_change', 'binary_change')", name="ck_export_source"),
        CheckConstraint("format IN ('gpkg', 'shp')", name="ck_export_format"),
        CheckConstraint(
            "status IN ('queued', 'running', 'ready', 'failed', 'expired', 'unavailable')", name="ck_export_status",
        ),
        Index("ix_vector_export_lookup", "user_id", "source", "result_id", "format", "id"),
        Index("ix_vector_export_pending", "id", postgresql_where=text("status IN ('queued', 'running')")),
        Index("ix_vector_export_ready", "expires_at", postgresql_where=text("status = 'ready'")),
        Index("ix_vector_export_cleanup", "id", postgresql_where=text(
            "cleaned_at IS NULL AND status IN ('failed', 'expired', 'unavailable')",
        )),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Keep the cleanup record if the account and personal task are deleted.
    user_id: Mapped[int]
    task_id: Mapped[int] = mapped_column(unique=True)
    source: Mapped[ExportSource] = mapped_column(String(32))
    source_name: Mapped[str | None] = mapped_column(Text)
    source_key: Mapped[str] = mapped_column(String(64))
    result_id: Mapped[str] = mapped_column(String(32))
    format: Mapped[ExportFormat] = mapped_column(String(4))
    status: Mapped[ExportStatus] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    content_mtime_ns: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(Text)
    cleaned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
