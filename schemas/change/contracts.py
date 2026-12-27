from typing import Annotated, Literal
from uuid import UUID

from fastapi import Path, Query
from pydantic import BaseModel, Field

from schemas.inference.progress import InferenceWaitReason
from utils.gis.raster_vector_export import VectorFormat


ChangeRequestId = Annotated[UUID, Path()]
ChangeResultId = Annotated[int, Path()]
ChangeArtifactName = Annotated[str, Path()]
ChangeVectorFormat = Annotated[VectorFormat, Query()]
ReportUnitQuery = Annotated[str, Query()]
REPORT_UNITS = ("m2", "ha", "km2")
PeriodSource = Literal["REUSED", "CREATED", "WAITING"]
PeriodTaskStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "TIMEOUT"]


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
    before_image_id: int = Field(..., gt=0)
    after_image_id: int = Field(..., gt=0)
    model_id: int = Field(..., gt=0)


class RetryChangeResultRequest(BaseModel):
    request_id: UUID
