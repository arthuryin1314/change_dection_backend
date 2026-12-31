from typing import Annotated, Literal
from uuid import UUID

from fastapi import Path, Query
from pydantic import BaseModel, Field

from schemas.inference.progress import InferenceWaitReason


ChangeRequestId = Annotated[UUID, Path()]
ChangeResultId = Annotated[int, Path()]
ChangeArtifactName = Annotated[str, Path()]
ReportUnitQuery = Annotated[str, Query()]
REPORT_UNITS = ("m2", "ha", "km2")
PeriodSource = Literal["REUSED", "CREATED", "WAITING"]
PeriodTaskStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "TIMEOUT", "STOPPING", "STOPPED"]


class ComparisonModelVersion(BaseModel):
    id: int | None
    name: str | None
    version: str | None
    version_id: int | None
    status: Literal["CURRENT", "RETAINED", "OFFLINE", "MISSING", "UNAVAILABLE", "LEGACY_UNVERIFIED"]


class ChangePeriodFailure(BaseModel):
    code: str
    message: str


class ChangePeriodProgress(BaseModel):
    status: Literal["PENDING", "PROCESSING", "SUCCEEDED"]
    result_id: str | None = None
    identity_sha256: str | None = None
    source: PeriodSource | None = None
    task_status: PeriodTaskStatus | None = None
    execution_stage: Literal["PREPARING", "INFERENCING", "RECOVERING"] | None = None
    wait_reason: InferenceWaitReason | None = None
    failure: ChangePeriodFailure | None = None
    artifact_check: dict | None = None
    result_source: dict | None = None
    area_status: Literal["NOT_COMPUTED", "SUCCEEDED", "FAILED"] | None = None
    class_area_m2: list[float] | None = None
    classes: list[dict] | None = None


class CreateChangeResultRequest(BaseModel):
    request_id: UUID
    before_image_id: Annotated[int, Field(gt=0)]
    after_image_id: Annotated[int, Field(gt=0)]
    model_id: Annotated[int, Field(gt=0)]
    before_image_content_version: Annotated[str | None, Field(pattern=r"^[0-9a-f]{32}$")] = None
    after_image_content_version: Annotated[str | None, Field(pattern=r"^[0-9a-f]{32}$")] = None
    selected_model_version_id: Annotated[int | None, Field(gt=0, le=2**31 - 1)] = None
    selected_model_version: Annotated[str | None, Field(min_length=1, max_length=100)] = None


class RetryChangeResultRequest(BaseModel):
    request_id: UUID


class StopChangeMappingRequest(BaseModel):
    expected_mapping_attempt_id: UUID


class RegenerateChangeMappingRequest(BaseModel):
    request_id: UUID
    expected_mapping_attempt_id: UUID | None
