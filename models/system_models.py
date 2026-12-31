"""System catalog; legacy model_library IDs are never reused as catalog IDs."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, DDL, ForeignKey, ForeignKeyConstraint, Index, JSON, String, Text, UniqueConstraint, Uuid, event, func, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class SystemModel(Base):
    __tablename__ = "system_models"
    __table_args__ = (
        CheckConstraint("model_type IN ('land-cover', 'change-detection')", name="ck_system_models_type"),
        ForeignKeyConstraint(
            ["id", "production_version_id"],
            ["system_model_versions.model_id", "system_model_versions.id"],
            name="fk_system_models_production_version", use_alter=True,
        ),
    )

    # This ID also participates in the production-version FK; keep its own sequence.
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement="ignore_fk")
    model_name: Mapped[str] = mapped_column(String(255))
    model_type: Mapped[Literal["land-cover", "change-detection"]] = mapped_column(String(32))
    description: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    production_version_id: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SystemModelVersion(Base):
    __tablename__ = "system_model_versions"
    __table_args__ = (
        UniqueConstraint("model_id", "version", name="uq_system_model_version_name"),
        UniqueConstraint("model_id", "id", name="uq_system_model_version_owner"),
        CheckConstraint(
            "status IN ('UPLOADING', 'BUILDING', 'VALIDATING', 'AVAILABLE', 'BUILD_FAILED', 'VALIDATION_FAILED', 'OFFLINE')",
            name="ck_system_model_version_status",
        ),
        CheckConstraint("status <> 'AVAILABLE' OR image_digest IS NOT NULL", name="ck_system_model_version_available_identity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("system_models.id", ondelete="RESTRICT"))
    version: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(32))
    framework: Mapped[str] = mapped_column(String(100))
    input_description: Mapped[str] = mapped_column(Text)
    input_bands: Mapped[list[int]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    resource_requirements: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    code_config_sha256: Mapped[str] = mapped_column(String(64))
    weight_sha256: Mapped[str] = mapped_column(String(64))
    image_digest: Mapped[str | None] = mapped_column(Text)
    package_sha256: Mapped[str | None] = mapped_column(String(64))
    manifest_sha256: Mapped[str | None] = mapped_column(String(64))
    dependency_sha256: Mapped[str | None] = mapped_column(String(64))
    manifest: Mapped[dict | None] = mapped_column(JSON)
    storage_key: Mapped[str | None] = mapped_column(String(32))
    asset_index: Mapped[list[dict]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    # The audit record can outlive the administrator's account.
    offlined_by: Mapped[int | None]
    offlined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ModelBuildAttempt(Base):
    """Mutable operational evidence, separate from immutable model identity."""
    __tablename__ = "model_build_attempts"

    id: Mapped[int] = mapped_column(primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("system_model_versions.id", ondelete="RESTRICT"), index=True)
    stage: Mapped[str] = mapped_column(String(32))
    container_name: Mapped[str] = mapped_column(String(100), unique=True)
    image_digest: Mapped[str | None] = mapped_column(Text)
    logs: Mapped[str] = mapped_column(Text, default="", server_default="")
    failure: Mapped[dict | None] = mapped_column(JSON)
    result: Mapped[dict | None] = mapped_column(JSON)
    progress: Mapped[dict | None] = mapped_column(JSON)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ModelValidationOperation(Base):
    """Model-side evidence linking one accepted submission to its eventual attempt."""
    __tablename__ = "model_validation_operations"
    __table_args__ = (
        Index(
            "ix_model_validation_operations_pending_version", "version_id",
            unique=True, postgresql_where=text("attempt_id IS NULL"),
        ),
    )

    operation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("system_model_versions.id", ondelete="CASCADE"), index=True)
    initiator_id: Mapped[int | None] = mapped_column(ForeignKey("user_info.id", ondelete="SET NULL"), index=True)
    attempt_id: Mapped[int | None] = mapped_column(ForeignKey("model_build_attempts.id", ondelete="CASCADE"), unique=True)
    model_name: Mapped[str] = mapped_column(String(255))
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())


class ModelUploadSubmission(Base):
    """Receipt scoped to the administrator who sent the package."""
    __tablename__ = "model_upload_submissions"
    __table_args__ = (
        CheckConstraint(
            "request_fingerprint IS NOT NULL OR version_id IS NULL",
            name="ck_model_upload_submission_has_identity",
        ),
    )

    initiator_id: Mapped[int] = mapped_column(ForeignKey("user_info.id", ondelete="CASCADE"), primary_key=True)
    submission_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    # A missing fingerprint closes a number that the server did not accept.
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    version_id: Mapped[int | None] = mapped_column(ForeignKey("system_model_versions.id", ondelete="SET NULL"), unique=True)


# Keep automatic initialization and SQL migration behavior identical.
IMMUTABLE_VERSION_SQL = """
CREATE OR REPLACE FUNCTION enforce_system_model_version_identity() RETURNS trigger AS $$
BEGIN
    IF (to_jsonb(NEW) - ARRAY['status', 'image_digest', 'offlined_by', 'offlined_at']) IS DISTINCT FROM
       (to_jsonb(OLD) - ARRAY['status', 'image_digest', 'offlined_by', 'offlined_at']) THEN
        RAISE EXCEPTION 'model version identity is immutable' USING ERRCODE = '23514';
    END IF;
    IF OLD.image_digest IS NOT NULL AND NEW.image_digest IS DISTINCT FROM OLD.image_digest THEN
        RAISE EXCEPTION 'validated image identity is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER system_model_version_identity_immutable
BEFORE UPDATE ON system_model_versions FOR EACH ROW
EXECUTE FUNCTION enforce_system_model_version_identity();
"""
_function_sql, _trigger_sql = IMMUTABLE_VERSION_SQL.split("CREATE TRIGGER", 1)
event.listen(SystemModelVersion.__table__, "after_create", DDL(_function_sql).execute_if(dialect="postgresql"))
event.listen(SystemModelVersion.__table__, "after_create", DDL("CREATE TRIGGER" + _trigger_sql).execute_if(dialect="postgresql"))
