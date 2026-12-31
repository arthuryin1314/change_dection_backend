from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    Index,
    case,
    or_,
)

from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.expression import Grouping

from models.Base import Base
from schemas.change.status import MATRIX_MAPPING_STATES, SUCCEEDED


DELETED_REQUEST_FINGERPRINT = "deleted"


class ChangeResult(Base):
    __tablename__ = "change_results"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id", name="uq_change_results_user_request"),
        CheckConstraint(
            "status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'CANCELLED', 'STOPPING', 'STOPPED')",
            name="ck_change_results_status",
        ),
        CheckConstraint(
            "mapping_status IN ('RUNNING', 'RECOVERY_PENDING', 'STOPPING', 'FAILED', 'STOPPED', 'SUCCEEDED', 'LEGACY_NO_MAP')",
            name="ck_change_results_mapping_status",
        ),
        Index(
            "uq_change_results_active_preparation",
            "user_id",
            "preparation_key",
            unique=True,
            postgresql_where="status = 'PROCESSING'",
        ),
        Index(
            "uq_change_results_active_identity",
            "user_id",
            "orchestration_identity_sha256",
            unique=True,
            postgresql_where=(
                "status = 'PROCESSING' AND orchestration_identity_sha256 IS NOT NULL"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_info.id", ondelete="CASCADE"),
        nullable=False,
    )
    before_image_id = Column(Integer, ForeignKey("images.id", ondelete="SET NULL"))
    after_image_id = Column(Integer, ForeignKey("images.id", ondelete="SET NULL"))
    before_result_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("classification_results.id", ondelete="SET NULL"))
    after_result_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("classification_results.id", ondelete="SET NULL"))
    before_identity_sha256: Mapped[str | None] = mapped_column(String(64))
    after_identity_sha256: Mapped[str | None] = mapped_column(String(64))
    preparation_key = Column(String(64))
    orchestration_identity_sha256 = Column(String(64))
    phase: Mapped[str] = mapped_column(String(32), nullable=False, default="PREPARING")
    submitted_inputs: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    frozen_inputs = Column(JSON)
    calculation_version = Column(String(64), nullable=False)
    grid_policy_version = Column(String(64), nullable=False)
    analysis_identity_sha256 = Column(String(64))
    analysis_metadata = Column(JSON)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    mapping_status: Mapped[str | None] = mapped_column(String(20))
    mapping_attempt_id: Mapped[UUID | None] = mapped_column(Uuid)
    mapping_operation_id: Mapped[UUID | None] = mapped_column(Uuid)
    mapping_stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mapping_message: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str] = mapped_column(String(128), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_http_status: Mapped[int | None] = mapped_column(Integer)
    error_code = Column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    error_data: Mapped[dict | None] = mapped_column(JSON)
    before_snapshot = Column(JSON)
    after_snapshot = Column(JSON)
    matrix_m2 = Column(JSON)
    common_valid_area_m2 = Column(Float)
    transition_pixel_counts = Column(JSON)
    transition_area_m2 = Column(JSON)
    unchanged_pixel_count = Column(Integer)
    unchanged_area_m2 = Column(Float)
    nodata_pixel_count = Column(Integer)
    nodata_area_m2 = Column(Float)
    nodata_value = Column(Integer)
    classification_scheme_version = Column(String(64))
    transition_snapshot = Column(JSON)
    artifact_metadata = Column(JSON)
    crs = Column(Text)
    transform = Column(JSON)
    raster_width = Column(Integer)
    raster_height = Column(Integer)
    bounds = Column(JSON)
    before_window = Column(JSON)
    after_window = Column(JSON)
    calculated_at = Column(DateTime(timezone=True))
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


def has_saved_matrix(row: ChangeResult) -> bool:
    return getattr(row, "mapping_status", None) in MATRIX_MAPPING_STATES


def comparison_has_saved_matrix():
    return ChangeResult.mapping_status.is_not(None) & ChangeResult.mapping_status.in_(MATRIX_MAPPING_STATES)


def comparison_has_history():
    return or_(ChangeResult.status == SUCCEEDED, comparison_has_saved_matrix())


def comparison_history_timestamp():
    return case((comparison_has_saved_matrix(), ChangeResult.calculated_at), else_=ChangeResult.completed_at)


Index(
    "ix_change_results_user_history",
    ChangeResult.user_id,
    Grouping(comparison_history_timestamp()).desc().nulls_last(),
    ChangeResult.id.desc(),
    postgresql_where=comparison_has_history(),
)


class ChangeRequest(Base):
    __tablename__ = "change_requests"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id", name="uq_change_requests_user_request"),
        Index("ix_change_requests_result", "change_result_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_info.id", ondelete="CASCADE"),
        nullable=False,
    )
    request_id: Mapped[str] = mapped_column(String(36), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    # Unbound rows retain a submission number after deletion or a definite admission rejection.
    change_result_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("change_results.id", ondelete="CASCADE"),
    )
    # Only a temporary rejection still eligible for resubmission keeps the original input identity.
    unaccepted_inputs_sha256: Mapped[str | None] = mapped_column(String(64))
    retry_of_request_id: Mapped[str | None] = mapped_column(String(36))
    before_source: Mapped[str | None] = mapped_column(String(16))
    after_source: Mapped[str | None] = mapped_column(String(16))
    selection: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class ChangeMappingRequest(Base):
    __tablename__ = "change_mapping_requests"
    __table_args__ = (Index("ix_change_mapping_requests_result", "result_id"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("user_info.id", ondelete="CASCADE"), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    result_id: Mapped[int | None] = mapped_column(ForeignKey("change_results.id", ondelete="SET NULL"))
    expected_attempt_id: Mapped[UUID | None] = mapped_column(Uuid)
    attempt_id: Mapped[UUID | None] = mapped_column(Uuid)
