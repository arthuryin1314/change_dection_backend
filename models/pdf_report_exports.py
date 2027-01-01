from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, JSON, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base
from schemas.exports.contracts import ExportStatus
from schemas.exports.pdf import PdfOperation, PdfSource, ReportUnit


class PdfReportExport(Base):
    __tablename__ = "pdf_report_exports"
    __table_args__ = (
        CheckConstraint("source IN ('classification_change', 'binary_change')", name="ck_pdf_report_source"),
        CheckConstraint("unit IN ('ha', 'm2', 'km2')", name="ck_pdf_report_unit"),
        CheckConstraint(
            "status IN ('queued', 'running', 'ready', 'failed', 'expired', 'unavailable')", name="ck_pdf_report_status",
        ),
        CheckConstraint("progress BETWEEN 0 AND 100", name="ck_pdf_report_progress"),
        CheckConstraint("operation IN ('initial', 'update', 'rebuild', 'retry', 'reexport')", name="ck_pdf_report_operation"),
        Index("ix_pdf_report_lookup", "user_id", "source", "result_id", "unit", "source_key", "id"),
        Index("ix_pdf_report_version", "user_id", "source", "result_id", "unit", "version_key", "id",
              postgresql_where=text("version_key IS NOT NULL")),
        Index("ix_pdf_report_pending", "id", postgresql_where=text("status IN ('queued', 'running')")),
        Index("ix_pdf_report_ready", "expires_at", postgresql_where=text("status = 'ready'")),
        Index("ix_pdf_report_cleanup", "id", postgresql_where=text(
            "cleaned_at IS NULL AND status IN ('failed', 'expired', 'unavailable')",
        )),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Cleanup can outlive deletion of the account and its personal tasks.
    user_id: Mapped[int]
    task_id: Mapped[int] = mapped_column(unique=True)
    source: Mapped[PdfSource] = mapped_column(String(32))
    source_name: Mapped[str | None] = mapped_column(Text)
    source_key: Mapped[str] = mapped_column(String(64))
    result_id: Mapped[str] = mapped_column(String(32))
    unit: Mapped[ReportUnit] = mapped_column(String(3))
    operation: Mapped[PdfOperation] = mapped_column(String(8), server_default="initial")
    base_export_id: Mapped[int | None] = mapped_column(BigInteger)
    version_key: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[ExportStatus] = mapped_column(String(16))
    phase: Mapped[str] = mapped_column(String(32))
    progress: Mapped[int]
    snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    content_mtime_ns: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(Text)
    cleaned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
