from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Path, Query
from pydantic import BaseModel, Field, PositiveInt, model_validator



BinaryTaskId = Annotated[str, Path()]
BinaryRequestId = Annotated[UUID, Path()]
BinaryHistoryPage = Annotated[int, Query(ge=1)]
BinaryHistoryPageSize = Annotated[int, Query(ge=1, le=100)]
BinaryReportUnit = Annotated[Literal["m2", "ha", "km2"], Query()]


class CreateBinaryChangeTask(BaseModel):
    before_image_id: PositiveInt
    after_image_id: PositiveInt
    model_id: PositiveInt
    request_id: UUID | None = None
    before_content_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    after_content_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    selected_version_id: int | None = Field(default=None, gt=0, le=2**31 - 1)
    selected_version: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def require_request_id_with_selected_versions(self):
        if self.request_id is None and any(value is not None for value in (
            self.before_content_version, self.after_content_version, self.selected_version_id, self.selected_version,
        )):
            raise ValueError("提交影像或模型版本时需要同时填写提交编号")
        return self


class RetryBinaryChangeTask(BaseModel):
    request_id: UUID
    personal_task_id: int = Field(gt=0, le=2**31 - 1)
    expected_attempt_no: int = Field(gt=0, le=2**31 - 1)


class CreateBinaryRepair(BaseModel):
    request_id: UUID


class BinaryRepairFailure(BaseModel):
    code: str
    message: str


class BinaryRepairStatus(BaseModel):
    id: str
    task_id: str
    request_id: UUID
    personal_task_id: int
    status: Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "TIMEOUT", "CANCELLED", "STOPPING", "STOPPED"]
    execution_stage: Literal["PREPARING", "INFERENCING", "RECOVERING"] | None
    failure: BinaryRepairFailure | None
    created_at: datetime
    finished_at: datetime | None
