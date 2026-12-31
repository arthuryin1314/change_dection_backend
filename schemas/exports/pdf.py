from datetime import datetime
import re
from typing import Annotated, Literal

from fastapi import Path
from pydantic import BaseModel, Field, model_validator

from schemas.exports.contracts import MAX_COMPARISON_RESULT_ID, ExportStatus, normalize_comparison_id


PdfSource = Literal["classification_change", "binary_change"]
ReportUnit = Literal["ha", "m2", "km2"]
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
    material_changes: list[ReportMaterialChange] = Field(default_factory=list)
