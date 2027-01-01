"""Personal business tasks and the durable outcome of each accepted attempt."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, JSON, String, Uuid, false, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


TaskKind = Literal[
    "identification", "binary_change", "classification_change", "vector_export", "binary_repair", "pdf_report",
    "change_zip",
]
AttemptStatus = Literal["PROCESSING", "SUCCEEDED", "FAILED", "TIMEOUT", "CANCELLED", "STOPPING", "STOPPED"]
TASK_TITLES: dict[TaskKind, str] = {
    "identification": "地物识别", "binary_change": "二值变化检测", "classification_change": "地物分类对比",
    "vector_export": "矢量导出", "binary_repair": "二值检测成果修复", "pdf_report": "PDF 报告",
    "change_zip": "分类对比 ZIP 打包",
}


class PersonalTask(Base):
    __tablename__ = "personal_tasks"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('identification', 'binary_change', 'classification_change', 'vector_export', "
            "'binary_repair', 'pdf_report', 'change_zip')",
            name="ck_personal_task_kind",
        ),
        Index("ix_personal_tasks_owner_created", "user_id", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user_info.id", ondelete="CASCADE"))
    kind: Mapped[TaskKind] = mapped_column(String(32))
    current_attempt_no: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    legacy_unverified: Mapped[bool] = mapped_column(server_default=false())


class PersonalTaskAttempt(Base):
    __tablename__ = "personal_task_attempts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'TIMEOUT', 'CANCELLED', 'STOPPING', 'STOPPED')",
            name="ck_personal_attempt_status",
        ),
        Index("ix_personal_attempt_business", "business_id"),
        Index("ix_personal_attempt_active_job", "inference_job_id", postgresql_where=text("status = 'PROCESSING'")),
    )

    task_id: Mapped[int] = mapped_column(ForeignKey("personal_tasks.id", ondelete="CASCADE"), primary_key=True)
    attempt_no: Mapped[int] = mapped_column(primary_key=True)
    # The result can be removed later. The original attempt and message can still be read.
    business_id: Mapped[str] = mapped_column(String(36))
    inference_job_id: Mapped[str | None] = mapped_column(String(32))
    operation_id: Mapped[UUID | None] = mapped_column(Uuid)
    status: Mapped[AttemptStatus] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure: Mapped[dict | None] = mapped_column(JSON)
    stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_preserves_shared_work: Mapped[bool] = mapped_column(server_default=false())
    stop_pending_job_ids: Mapped[list[str] | None] = mapped_column(JSON)
    stop_waits_for_orchestration: Mapped[bool] = mapped_column(server_default=false())
