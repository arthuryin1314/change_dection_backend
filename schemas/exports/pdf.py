from datetime import datetime
import re
from typing import Annotated, Literal

from fastapi import Path
from pydantic import BaseModel, Field, model_validator

from schemas.exports.contracts import MAX_COMPARISON_RESULT_ID, ExportStatus, normalize_comparison_id


PdfSource = Literal["classification_change", "binary_change"]
ReportUnit = Literal["ha", "m2", "km2"]
PdfOperation = Literal["initial", "update", "rebuild", "retry", "reexport"]
_BINARY_RESULT_PATTERN = r"^[0-9a-f]{32}$"
PdfComparisonResultId = Annotated[int, Path(gt=0, le=MAX_COMPARISON_RESULT_ID)]
PdfBinaryResultId = Annotated[str, Path(pattern=_BINARY_RESULT_PATTERN)]


class PdfReportRequest(BaseModel):
    source: PdfSource
    result_id: str = Field(min_length=1, max_length=32)
    unit: ReportUnit

    @model_validator(mode="after")
    def validate_result_id(self):
        if self.source == "classification_change":
            self.result_id = normalize_comparison_id(self.result_id)
        elif re.fullmatch(_BINARY_RESULT_PATTERN, self.result_id) is None:
            raise ValueError("二值变化检测结果编号无效")
        return self


class SubmitPdfReport(PdfReportRequest):
    retry_export_id: int | None = Field(default=None, gt=0, lt=2**63)
    operation: Literal["update", "rebuild"] | None = None
    base_export_id: int | None = Field(default=None, gt=0, lt=2**63)
    materials_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_operation(self):
        if (self.operation is None) != (self.base_export_id is None):
            raise ValueError("选择更新或重建报告时必须指定原报告")
        if (self.operation == "update") != (self.materials_revision is not None):
            raise ValueError("更新报告时必须确认当前影像资料")
        if self.operation is not None and self.retry_export_id is not None:
            raise ValueError("报告更新、重建和重试需要分别申请")
        return self


class ReportMaterialChange(BaseModel):
    period: Literal["before", "after"]
    field: str
    label: str
    before: str | None
    after: str | None


class PdfReportItem(PdfReportRequest):
    id: int
    task_id: int
    status: ExportStatus
    phase: str
    progress: int
    reason: str | None
    expires_at: datetime | None
    generated_at: datetime | None
    size_bytes: int | None
    operation: PdfOperation = "initial"
    base_export_id: int | None = None
    snapshot_revision: str | None = None
    materials_revision: str | None = None
    can_rebuild: bool = False
    material_changes: list[ReportMaterialChange] = Field(default_factory=list)
