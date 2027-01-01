from datetime import datetime
from typing import Annotated, Literal

from fastapi import Path, Query
from pydantic import BaseModel, Field

from models.personal_tasks import AttemptStatus, TaskKind
from schemas.change.contracts import ChangePeriodFailure, ComparisonModelVersion, PeriodSource, PeriodTaskStatus
from schemas.change.status import MappingStage, MappingStatus
from schemas.exports.change_zip import ChangeZipItem
from schemas.exports.contracts import ExportItem
from schemas.exports.pdf import PdfReportItem
from schemas.inference.progress import InferenceWaitReason


TaskStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED", "STOPPING", "STOPPED"]
TaskStatusFilter = Literal["active", "complete", "failed"]
TaskId = Annotated[int, Path(ge=1, le=2**31 - 1)]
TaskPage = Annotated[int, Query(ge=1, le=2**31 - 1)]
TaskPageSize = Annotated[int, Query(ge=1, le=100)]


class TaskTarget(BaseModel):
    kind: TaskKind
    id: str
    result_id: str | None = None
    request_id: str | None = None
    image_id: int | None = None
    image_content_version: str | None = None
    before_image_id: int | None = None
    after_image_id: int | None = None
    model_id: int | None = None
    before_sha256: str | None = None
    after_sha256: str | None = None
    model_name: str | None = None
    model_version: str | None = None
    threshold: float | None = None
    history_succeeded: bool | None = None
    history_available: bool | None = None
    mapping_status: MappingStatus | None = None
    mapping_attempt_id: str | None = None
    mapping_can_stop: bool | None = None
    mapping_can_regenerate: bool | None = None
    mapping_stage: MappingStage | None = None
    mapping_message: str | None = None
    mapping_stop_requested_at: datetime | None = None
    mapping_stop_confirmed_at: datetime | None = None
    model: ComparisonModelVersion | None = None
    current_model: ComparisonModelVersion | None = None
    before_image_content_version: str | None = None
    after_image_content_version: str | None = None
    selected_model_version_id: int | None = None
    selected_model_version: str | None = None


class TaskPeriodProgress(BaseModel):
    status: Literal["PENDING", "PROCESSING", "SUCCEEDED"]
    result_id: str | None = None
    identity_sha256: str | None = None
    source: PeriodSource | None = None
    task_status: PeriodTaskStatus | None = None
    execution_stage: Literal["PREPARING", "INFERENCING", "RECOVERING"] | None = None
    wait_reason: InferenceWaitReason | None = None
    failure: ChangePeriodFailure | None = None
    queue_position: int | None = None


class TaskPeriods(BaseModel):
    before: TaskPeriodProgress
    after: TaskPeriodProgress


class TaskStopProgress(BaseModel):
    can_stop: bool = False
    stop_requested_at: datetime | None = None
    stop_confirmed_at: datetime | None = None
    stop_preserves_shared_work: bool = False


class TaskItem(TaskStopProgress):
    id: int
    kind: TaskKind
    status: TaskStatus
    can_cancel: bool = False
    title: str
    created_at: datetime
    updated_at: datetime
    revision: int
    current_attempt_no: int
    phase: str
    periods: TaskPeriods | None
    queue_position: int | None
    wait_reason: InferenceWaitReason | None
    target: TaskTarget | None
    export_item: ExportItem | None = None
    report_item: PdfReportItem | None = None
    zip_item: ChangeZipItem | None = None
    failure_reason: str | None
    retry_unavailable_reason: str | None
    input_unavailable_reason: str | None = None
    legacy_unverified: bool


class TaskAttempt(BaseModel):
    number: int
    status: AttemptStatus | Literal["PARTIAL"]
    started_at: datetime
    finished_at: datetime | None
    failure_reason: str | None


class TaskDetail(TaskItem):
    attempts: list[TaskAttempt]


class TaskList(BaseModel):
    items: list[TaskItem]
    total: int
    active_count: int


class TaskRemovalConfirmation(BaseModel):
    confirmation_token: str = Field(min_length=1, max_length=2048)


class TaskCancellationConfirmation(BaseModel):
    expected_attempt_no: int = Field(ge=1, le=2**31 - 1)


class TaskRemovalImage(BaseModel):
    id: int
    name: str


class RetainedIdentificationResult(BaseModel):
    id: str
    name: str


class TaskRemovalPreview(BaseModel):
    confirmation_token: str
    images: list[TaskRemovalImage]
    retained_results: list[RetainedIdentificationResult]
