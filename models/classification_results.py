from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
)

from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class ClassificationResult(Base):
    __tablename__ = "classification_results"
    __table_args__ = (
        Index("ix_classification_results_user_identity", "user_id", "identity_sha256"),
        CheckConstraint(
            "status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'CANCELLED', 'STOPPING', 'STOPPED')",
            name="ck_classification_results_status",
        ),
        CheckConstraint(
            "area_status IN ('NOT_COMPUTED', 'SUCCEEDED', 'FAILED')",
            name="ck_classification_results_area_status",
        ),
        Index("ix_classification_results_user_status", "user_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    inference_job_id: Mapped[str | None] = mapped_column(
        ForeignKey("inference_jobs.id", name="fk_classification_results_inference_job",
                   ondelete="SET NULL", use_alter=True), index=True,
    )
    user_id = Column(
        BigInteger,
        ForeignKey("user_info.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_image_id = Column(
        Integer,
        ForeignKey("images.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    identity_sha256 = Column(String(64), nullable=False)
    image_content_sha256 = Column(String(64), nullable=False)
    weight_content_sha256 = Column(String(64), nullable=False)
    inference_parameters = Column(JSON, nullable=False)
    classification_scheme_version = Column(String(64), nullable=False)
    pipeline_version = Column(String(64), nullable=False)
    grid_policy_version = Column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False)
    heartbeat_at = Column(DateTime(timezone=True), nullable=False)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    lease_owner = Column(String(128), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    classes_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    valid_mask_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    crs: Mapped[str | None] = mapped_column(Text, nullable=True)
    transform: Mapped[list[float] | None] = mapped_column(JSON, nullable=True)
    raster_width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    raster_height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resolution: Mapped[list[float] | None] = mapped_column(JSON, nullable=True)
    bounds: Mapped[list[float] | None] = mapped_column(JSON, nullable=True)
    generation_metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    class_area_m2: Mapped[list[float] | None] = mapped_column(JSON, nullable=True)
    area_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="NOT_COMPUTED",
        server_default="NOT_COMPUTED",
    )
    area_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    area_failure_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


Index(
    "ix_classification_results_user_history",
    ClassificationResult.user_id,
    ClassificationResult.completed_at.desc(),
    ClassificationResult.id.desc(),
    postgresql_where=ClassificationResult.status == "SUCCEEDED",
)

Index(
    "ix_classification_report_thumbnail_published", ClassificationResult.completed_at, ClassificationResult.id,
    postgresql_where=(ClassificationResult.status == "SUCCEEDED") & ClassificationResult.completed_at.is_not(None),
)
