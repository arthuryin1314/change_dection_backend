"""Durable queue, pinned to the version resolved when the user submits."""
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, JSON, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class InferenceJob(Base):
    __tablename__ = "inference_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMEOUT', 'CANCELLED', 'STOPPING', 'STOPPED')",
            name="ck_inference_jobs_status",
        ),
        CheckConstraint(
            "execution_stage IN ('PREPARING', 'INFERENCING', 'RECOVERING')", name="ck_inference_jobs_execution_stage",
        ),
        CheckConstraint("last_execution_stage IN ('PREPARING', 'INFERENCING')", name="ck_inference_jobs_last_stage"),
        CheckConstraint(
            "(CASE WHEN result_id IS NULL THEN 0 ELSE 1 END) + "
            "(CASE WHEN binary_result_id IS NULL THEN 0 ELSE 1 END) + "
            "(CASE WHEN binary_repair_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_inference_jobs_single_target",
        ),
        CheckConstraint(
            "(version_id IS NOT NULL OR (finished_at IS NOT NULL AND "
            "(status IN ('FAILED', 'TIMEOUT', 'CANCELLED', 'STOPPED') OR "
            "(status = 'SUCCEEDED' AND binary_repair_id IS NOT NULL)))) "
            "AND (status <> 'CANCELLED' OR (version_id IS NULL AND finished_at IS NOT NULL AND started_at IS NULL))",
            name="ck_inference_jobs_pinned_version",
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    result_id: Mapped[str | None] = mapped_column(ForeignKey("classification_results.id", ondelete="CASCADE"), unique=True)
    binary_result_id: Mapped[str | None] = mapped_column(
        ForeignKey("binary_change_results.id", ondelete="CASCADE"), unique=True,
    )
    binary_repair_id: Mapped[str | None] = mapped_column(
        ForeignKey("binary_change_repairs.id", ondelete="CASCADE"), unique=True,
    )
    version_id: Mapped[int | None] = mapped_column(ForeignKey("system_model_versions.id", ondelete="RESTRICT"))
    image_path: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), index=True)
    execution_stage: Mapped[str | None] = mapped_column(String(16))
    last_execution_stage: Mapped[str | None] = mapped_column(String(16))
    container_name: Mapped[str | None] = mapped_column(String(80))
    worker_id: Mapped[str | None] = mapped_column(String(32))
    gpu_devices: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    runtime_identity: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    failure: Mapped[dict | None] = mapped_column(JSON)
    classification_repair: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    progress_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.clock_timestamp(),
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def has_failed(self) -> bool:
        return self.status in ("FAILED", "TIMEOUT")

    @property
    def cleanup_pending(self) -> bool:
        return self.has_failed and self.finished_at is None

    @property
    def can_retry(self) -> bool:
        return self.has_failed and self.finished_at is not None

    @property
    def can_remove(self) -> bool:
        return self.can_retry or self.status in ("CANCELLED", "STOPPED")

    @property
    def can_cancel_queued(self) -> bool:
        return self.status == "QUEUED" and self.started_at is None

    @property
    def can_request_stop(self) -> bool:
        return self.status == "RUNNING" or (self.status == "QUEUED" and self.started_at is not None)

    def cancel_queued(self, finished_at: datetime) -> None:
        assert self.can_cancel_queued
        self.status = "CANCELLED"
        self.finished_at = finished_at
        self.version_id = None

    def request_stop(self, requested_at: datetime) -> None:
        assert self.can_request_stop
        self.status = "STOPPING"
        self.progress_updated_at = requested_at

    def record_stopped(self, finished_at: datetime) -> None:
        assert self.status == "STOPPING"
        self.status = "STOPPED"
        self.execution_stage = None
        self.finished_at = finished_at
        self.version_id = None

    def record_success(self, *, cleaned: bool = True) -> None:
        self.status = "SUCCEEDED"
        self.execution_stage = None
        if cleaned:
            self.finish_cleanup()

    def record_failure(self, failure: dict[str, object], *, cleaned: bool) -> None:
        self.status = "TIMEOUT" if failure["code"] == "TIMEOUT" else "FAILED"
        self.execution_stage = None
        self.failure = failure
        if cleaned:
            self.finish_cleanup()

    def finish_cleanup(self) -> None:
        self.execution_stage = None
        self.finished_at = datetime.now(timezone.utc)
        if self.has_failed or self.binary_repair_id is not None:
            self.version_id = None

    def requeue(self, *, version_id: int, image_path: str, preserve_started_at: bool = False) -> None:
        self.version_id = version_id
        self.image_path = image_path
        self.status = "QUEUED"
        self.execution_stage = None
        self.last_execution_stage = None
        self.failure = None
        if not preserve_started_at:
            self.started_at = None
        self.finished_at = None
        self.container_name, self.worker_id, self.gpu_devices = None, None, []
        self.runtime_identity = None
