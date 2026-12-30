from dataclasses import dataclass
from datetime import datetime
import json
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from starlette.datastructures import FormData, UploadFile


ModelType = Literal["land-cover", "change-detection"]
BusinessCapability = Literal["land-cover", "binary-change"]
VersionStatus = Literal["UPLOADING", "BUILDING", "VALIDATING", "AVAILABLE", "BUILD_FAILED", "VALIDATION_FAILED", "OFFLINE"]
ModelAvailability = Literal["AVAILABLE", "UNAVAILABLE"]
ModelValidationStatus = Literal["PENDING", "PASSED", "FAILED"]
ModelUsageStatus = Literal["CURRENT", "INACTIVE", "OFFLINE"]
ModelLifecycleAction = Literal["set_current", "offline", "restore", "retry_validation"]
Tag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
ModelListPage = Annotated[int, Query(ge=1)]
ModelListPageSize = Annotated[int, Query(ge=1, le=100)]
ModelListKeyword = Annotated[str, Query(max_length=255)]
_INVALID_TAG_FORMAT = "标签格式不正确，请用逗号分隔多个标签"


class ModelResourceSummary(BaseModel):
    # A version being uploaded may not have resource metadata yet. Only these
    # public fields can leave the API; other manifest keys stay private.
    cpu_cores: float | None = Field(default=None, gt=0)
    memory_mb: int | None = Field(default=None, gt=0)
    gpu_count: int | None = Field(default=None, ge=0)


def describe_model_input(bands: int, *, paired: bool) -> str:
    return f"两幅 GeoTIFF，每幅使用 {bands} 个波段" if paired else f"单幅 GeoTIFF，使用 {bands} 个波段"


class PublicModelVersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    version: str
    status: VersionStatus
    input_description: str
    input_bands: list[int]
    resource_requirements: ModelResourceSummary
    availability: ModelAvailability

    @field_validator("input_description")
    @classmethod
    def translate_saved_description(cls, value: str) -> str:
        previous = re.fullmatch(r"(单幅|成对) GeoTIFF；(\d+) 波段", value)
        if previous is None:
            return value
        images, bands = previous.groups()
        return describe_model_input(int(bands), paired=images == "成对")


class ModelVersionSummary(PublicModelVersionSummary):
    framework: str
    validation_status: ModelValidationStatus
    usage_status: ModelUsageStatus
    allowed_actions: list[ModelLifecycleAction]


ModelValidationPhase = Literal[
    "QUEUED", "PREPARING", "WAITING_GPU", "TEST_RUNNING", "CHECKING_OUTPUT", "VALIDATING", "COMPLETED",
]
ModelValidationProgressState = Literal["WAITING", "RUNNING", "FAILED", "COMPLETED"]
ModelValidationWaitingCode = Literal["BUILD_QUEUE", "BUILD_CLEANUP_PENDING", "GPU_REQUIREMENTS", "GPU_BUSY"]


class ModelValidationStep(BaseModel):
    phase: ModelValidationPhase
    state: ModelValidationProgressState
    started_at: datetime
    finished_at: datetime | None
    elapsed_seconds: float


class ModelValidationWaiting(BaseModel):
    code: ModelValidationWaitingCode
    message: str
    auto_continue: bool


class ModelValidationFailure(BaseModel):
    code: str
    message: str
    next_action: str


class ModelValidationProgress(BaseModel):
    phase: ModelValidationPhase
    state: ModelValidationProgressState
    attempt_id: int | None = None
    updated_at: datetime | None = None
    steps: list[ModelValidationStep] = Field(default_factory=list)
    waiting: ModelValidationWaiting | None = None
    failure: ModelValidationFailure | None = None


class ModelVersionProgressSummary(ModelVersionSummary):
    validation_progress: ModelValidationProgress | None


class MLModelListItem(BaseModel):
    id: int
    model_name: str
    model_type: ModelType
    description: str | None
    tags: list[str]
    production_version_id: int | None
    version: ModelVersionSummary | PublicModelVersionSummary | None
    availability: ModelAvailability
    business_capabilities: list[BusinessCapability]


class AdminMLModelListItem(MLModelListItem):
    updated_at: datetime


class MLModelListResponse(BaseModel):
    items: list[AdminMLModelListItem | MLModelListItem]
    total: int
    page: int
    pageSize: int
    can_manage: bool


class MLModelUpdateRequest(BaseModel):
    """Only catalog metadata can be edited; asset and version fields are rejected."""
    model_config = ConfigDict(extra="forbid")

    model_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=40)]
    description: str | None = Field(max_length=200)
    tags: list[Tag] = Field(max_length=20)


class ModelUploadFormError(ValueError):
    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class ModelUploadForm:
    file: UploadFile
    model_id: int | None
    metadata: MLModelUpdateRequest | None
    submission_id: UUID | None

    @classmethod
    def parse(cls, form: FormData) -> "ModelUploadForm":
        if set(form) - {"file", "model_id", "model_name", "description", "tags", "submission_id"}:
            raise ModelUploadFormError("上传表单含有不支持的资料，请刷新页面后重试")
        for field in form:
            if len(form.getlist(field)) > 1:
                raise ModelUploadFormError("同一项资料提交了多次，请每项只填写或选择一次", field)
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or upload.filename is None or not upload.filename.lower().endswith(".zip"):
            raise ModelUploadFormError("请选择 ZIP 模型包", "file")

        submission_id = None
        raw_submission_id = form.get("submission_id")
        if raw_submission_id is not None:
            if not isinstance(raw_submission_id, str):
                raise ModelUploadFormError("提交编号无效，请刷新页面后重试", "submission_id")
            try:
                submission_id = UUID(raw_submission_id)
            except ValueError as exc:
                raise ModelUploadFormError("提交编号无效，请刷新页面后重试", "submission_id") from exc

        raw_model_id = form.get("model_id")
        if raw_model_id is not None:
            if not isinstance(raw_model_id, str) or not raw_model_id.isascii() or not raw_model_id.isdecimal():
                raise ModelUploadFormError("模型编号无效，请重新选择模型", "model_id")
            try:
                model_id = int(raw_model_id)
            except ValueError as exc:
                raise ModelUploadFormError("模型编号无效，请重新选择模型", "model_id") from exc
            if model_id < 1:
                raise ModelUploadFormError("模型编号无效，请重新选择模型", "model_id")
            extra_field = next((field for field in form if field not in {"file", "model_id", "submission_id"}), None)
            if extra_field is not None:
                raise ModelUploadFormError("上传新版本时请仅选择模型和 ZIP 文件", extra_field)
            return cls(upload, model_id, None, submission_id)

        raw_tags = form.get("tags", "[]")
        if not isinstance(raw_tags, str):
            raise ModelUploadFormError(_INVALID_TAG_FORMAT, "tags")
        try:
            tags = json.loads(raw_tags)
        except json.JSONDecodeError as exc:
            raise ModelUploadFormError(_INVALID_TAG_FORMAT, "tags") from exc
        metadata = MLModelUpdateRequest.model_validate({
            "model_name": form.get("model_name"), "description": form.get("description"), "tags": tags,
        })
        return cls(upload, None, metadata, submission_id)


class ModelUploadReceipt(BaseModel):
    submission_id: UUID | None
    model_id: int
    version_id: int
    version: str
    status: VersionStatus


class ModelUploadNotAccepted(BaseModel):
    submission_id: UUID
    status: Literal["NOT_ACCEPTED"] = "NOT_ACCEPTED"


class ModelVersionsResponse(BaseModel):
    production_version_id: int | None
    items: list[ModelVersionProgressSummary | PublicModelVersionSummary]


class ModelBuildIdentity(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    package_sha256: str | None
    dependency_sha256: str | None
    code_config_sha256: str
    weight_sha256: str
    manifest_sha256: str | None


class ModelBuildAttemptSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    stage: str
    image_digest: str | None
    logs: str
    failure: dict | None
    result: dict | None
    started_at: datetime
    finished_at: datetime | None


class ModelBuildDiagnostics(BaseModel):
    version_id: int
    version: str
    status: str
    image_digest: str | None
    identity: ModelBuildIdentity
    attempts: list[ModelBuildAttemptSummary]
