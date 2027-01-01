from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator


ExportSource = Literal["identification", "classification_change", "binary_change"]
ExportFormat = Literal["gpkg", "shp"]
ExportStatus = Literal["queued", "running", "ready", "failed", "expired", "unavailable"]
MAX_COMPARISON_RESULT_ID = 2**63 - 1
EXPORT_SOURCE_DELETED = "EXPORT_SOURCE_DELETED"


def normalize_comparison_id(value: str) -> str:
    if not value.isascii() or not value.isdecimal() or not 0 < int(value) <= MAX_COMPARISON_RESULT_ID:
        raise ValueError("分类对比结果编号无效")
    return str(int(value))


class VectorExportRequest(BaseModel):
    source: ExportSource
    result_id: str = Field(min_length=1, max_length=32)
    format: ExportFormat

    @model_validator(mode="after")
    def normalize_result_id(self):
        if self.source == "classification_change":
            self.result_id = normalize_comparison_id(self.result_id)
        return self


class ExportItem(VectorExportRequest):
    id: int
    status: ExportStatus
    expires_at: datetime | None
    size_bytes: int | None
    reason: str | None
