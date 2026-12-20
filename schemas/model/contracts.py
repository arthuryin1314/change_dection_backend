from dataclasses import dataclass
from datetime import datetime
import json
from typing import Annotated, Literal

from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.datastructures import FormData, UploadFile


ModelType = Literal["land-cover", "change-detection"]
BusinessCapability = Literal["land-cover", "binary-change"]
VersionStatus = Literal["UPLOADING", "BUILDING", "VALIDATING", "AVAILABLE", "BUILD_FAILED", "VALIDATION_FAILED", "OFFLINE"]
Tag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
ModelListPage = Annotated[int, Query(ge=1)]
ModelListPageSize = Annotated[int, Query(ge=1, le=100)]
ModelListKeyword = Annotated[str, Query(max_length=255)]


class ModelResourceSummary(BaseModel):
    # A version being uploaded may not have resource metadata yet. Only these
    # public fields can leave the API; other manifest keys stay private.
    cpu_cores: float | None = Field(default=None, gt=0)
    memory_mb: int | None = Field(default=None, gt=0)
    gpu_count: int | None = Field(default=None, ge=0)


class ModelVersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    version: str
    status: VersionStatus
    framework: str
    input_description: str
    input_bands: list[int]
    resource_requirements: ModelResourceSummary


class MLModelListItem(BaseModel):
    id: int
    model_name: str
    model_type: ModelType
    description: str | None
    tags: list[str]
    production_version_id: int | None
    version: ModelVersionSummary | None
    business_capabilities: list[BusinessCapability]
    updated_at: datetime


class MLModelListResponse(BaseModel):
    items: list[MLModelListItem]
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
    pass


@dataclass(frozen=True)
class ModelUploadForm:
    file: UploadFile
    model_id: int | None
    metadata: MLModelUpdateRequest | None

    @classmethod
    def parse(cls, form: FormData) -> "ModelUploadForm":
        if set(form) - {"file", "model_id", "model_name", "description", "tags"} or len(form.multi_items()) != len(form):
            raise ModelUploadFormError("上传字段非法或重复")
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or upload.filename is None or not upload.filename.lower().endswith(".zip"):
            raise ModelUploadFormError("请选择 ZIP 模型包")

        raw_model_id = form.get("model_id")
        try:
            if raw_model_id is not None:
                if not isinstance(raw_model_id, str) or not raw_model_id.isascii() or not raw_model_id.isdecimal():
                    raise ValueError("无效 model_id")
                model_id = int(raw_model_id)
                if model_id < 1:
                    raise ValueError("无效 model_id")
                if set(form) - {"file", "model_id"}:
                    raise ValueError("追加版本不能同时修改目录信息")
                return cls(upload, model_id, None)

            tags = form.get("tags", "[]")
            if not isinstance(tags, str):
                raise ValueError("无效 tags")
            metadata = MLModelUpdateRequest.model_validate({
                "model_name": form.get("model_name"), "description": form.get("description"),
                "tags": json.loads(tags),
            })
            return cls(upload, None, metadata)
        except ValueError as exc:
            raise ModelUploadFormError(
                "新模型需要合法的名称、描述和 JSON 标签数组；追加版本仅需 model_id",
            ) from exc


class ModelVersionsResponse(BaseModel):
    production_version_id: int | None
    items: list[ModelVersionSummary]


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
