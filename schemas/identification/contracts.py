import re
from typing import Optional

from pydantic import BaseModel, Field, field_validator


_SRS_RE = re.compile(r"^EPSG:\d{4,6}$", re.IGNORECASE)


class CreateIdentificationResultRequest(BaseModel):
    image_id: int = Field(..., gt=0)
    model_id: int = Field(..., gt=0)


class SegmentRequest(BaseModel):
    image_id: int = Field(..., gt=0)
    model_id: int = Field(..., gt=0)
    bbox: str
    width: int = Field(..., ge=1, le=4096)
    height: int = Field(..., ge=1, le=4096)
    srs: str = Field(default="EPSG:4326")
    classes: Optional[list[int]] = Field(default=None)

    @field_validator("classes")
    @classmethod
    def validate_classes(cls, value: Optional[list[int]]) -> Optional[list[int]]:
        if value is None:
            return value
        invalid = [class_id for class_id in value if class_id < 0 or class_id > 5]
        if invalid:
            raise ValueError(f"classes 中的类别 ID 必须在 0-5 之间，非法值：{invalid}")
        return list(dict.fromkeys(value))

    @field_validator("bbox")
    @classmethod
    def validate_bbox(cls, value: str) -> str:
        parts = [part.strip() for part in value.split(",")]
        if len(parts) != 4:
            raise ValueError("bbox 必须为 minx,miny,maxx,maxy")

        try:
            minx, miny, maxx, maxy = [float(part) for part in parts]
        except ValueError as exc:
            raise ValueError("bbox 必须包含 4 个数字") from exc

        if minx >= maxx or miny >= maxy:
            raise ValueError("bbox 范围非法")

        return ",".join(parts)

    @field_validator("srs")
    @classmethod
    def validate_srs(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not _SRS_RE.fullmatch(normalized):
            raise ValueError("srs 必须为 EPSG 编码，例如 EPSG:4326")
        return normalized
