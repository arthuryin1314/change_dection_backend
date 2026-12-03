"""Durable queue, pinned to the version resolved when the user submits."""
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, JSON, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class InferenceJob(Base):
    __tablename__ = "inference_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMEOUT')", name="ck_inference_jobs_status"),
        CheckConstraint(
            "(result_id IS NULL) <> (binary_result_id IS NULL)",
            name="ck_inference_jobs_single_target",
        ),
        CheckConstraint(
            "version_id IS NOT NULL OR (binary_result_id IS NOT NULL AND status IN ('FAILED', 'TIMEOUT') AND finished_at IS NOT NULL)",
            name="ck_inference_jobs_pinned_version",
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    result_id: Mapped[str | None] = mapped_column(ForeignKey("classification_results.id", ondelete="CASCADE"), unique=True)
    binary_result_id: Mapped[str | None] = mapped_column(
        ForeignKey("binary_change_results.id", ondelete="CASCADE"), unique=True,
    )
    version_id: Mapped[int | None] = mapped_column(ForeignKey("system_model_versions.id", ondelete="RESTRICT"))
    image_path: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), index=True)
    container_name: Mapped[str | None] = mapped_column(String(80))
    worker_id: Mapped[str | None] = mapped_column(String(32))
    gpu_devices: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    failure: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
