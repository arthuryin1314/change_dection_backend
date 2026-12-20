import re
from typing import Annotated, Optional

from fastapi import Path, Query
from pydantic import BaseModel, Field, field_validator

from utils.gis.raster_vector_export import VectorFormat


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

IdentificationResultId = Annotated[str, Path()]
IdentificationPage = Annotated[int, Query(ge=1)]
IdentificationPageSize = Annotated[int, Query(ge=1, le=100)]
IdentificationSourceId = Annotated[int, Query(gt=0)]
IdentificationIdentity = Annotated[str, Query(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
RenderBBox = Annotated[str, Query()]
RenderSize = Annotated[int, Query(ge=1, le=4096)]
RenderSRS = Annotated[str, Query()]
RenderClasses = Annotated[list[int] | None, Query()]
IdentificationVectorFormat = Annotated[VectorFormat, Query()]


def render_class_selection(classes: list[int] | None) -> list[int]:
    # Run after FastAPI has validated all query parameters to preserve error order.
    if classes is None:
        return [1, 2, 3, 4, 5]
    if any(class_id < 0 or class_id > 5 for class_id in classes):
        raise ValueError("classes 中的类别 ID 必须在 0-5 之间")
    return list(dict.fromkeys(classes))
