from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator


ExportSource = Literal["identification", "classification_change", "binary_change"]
ExportFormat = Literal["gpkg", "shp"]
ExportStatus = Literal["queued", "running", "ready", "failed", "expired", "unavailable"]


class VectorExportRequest(BaseModel):
    source: ExportSource
    result_id: str = Field(min_length=1, max_length=32)
    format: ExportFormat

    @model_validator(mode="after")
    def normalize_result_id(self):
        if self.source == "classification_change":
            if not self.result_id.isascii() or not self.result_id.isdecimal():
                raise ValueError("分类对比结果编号无效")
            result_id = int(self.result_id)
            if not 0 < result_id < 2**63:
                raise ValueError("分类对比结果编号无效")
            self.result_id = str(result_id)
        return self


class ExportItem(VectorExportRequest):
    id: int
    status: ExportStatus
    expires_at: datetime | None
    size_bytes: int | None
    reason: str | None
