from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from schemas.exports.contracts import ExportStatus, normalize_comparison_id


class ChangeZipRequest(BaseModel):
    result_id: str = Field(min_length=1, max_length=32)

    @field_validator("result_id")
    @classmethod
    def normalize_result_id(cls, value: str) -> str:
        return normalize_comparison_id(value)


class ChangeZipItem(ChangeZipRequest):
    id: int
    status: ExportStatus
    progress: int = Field(ge=0, le=100)
    expires_at: datetime | None
    size_bytes: int | None
    reason: str | None
