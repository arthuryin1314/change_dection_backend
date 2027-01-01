from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, JSON, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base
from schemas.exports.contracts import ExportStatus


class ChangeZipExport(Base):
    __tablename__ = "change_zip_exports"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'ready', 'failed', 'expired', 'unavailable')",
            name="ck_change_zip_status",
        ),
        CheckConstraint("progress BETWEEN 0 AND 100", name="ck_change_zip_progress"),
        Index("ix_change_zip_lookup", "user_id", "result_id", "id"),
        Index("ix_change_zip_pending", "id", postgresql_where=text("status IN ('queued', 'running')")),
        Index("ix_change_zip_ready", "expires_at", postgresql_where=text("status = 'ready'")),
        Index("ix_change_zip_cleanup", "id", postgresql_where=text(
            "cleaned_at IS NULL AND status IN ('failed', 'expired', 'unavailable')",
        )),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Keep the export until its private files can be reclaimed after account or history deletion.
    user_id: Mapped[int]
    task_id: Mapped[int] = mapped_column(unique=True)
    result_id: Mapped[int] = mapped_column(BigInteger)
    source_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[ExportStatus] = mapped_column(String(16))
    progress: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    content_mtime_ns: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(Text)
    cleaned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
