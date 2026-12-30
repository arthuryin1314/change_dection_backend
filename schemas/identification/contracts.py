import re
from typing import Annotated, Optional
from uuid import UUID

from fastapi import Path, Query
from pydantic import BaseModel, Field, field_validator, model_validator

from utils.gis.raster_vector_export import VectorFormat


_SRS_RE = re.compile(r"^EPSG:\d{4,6}$", re.IGNORECASE)


class IdentificationSelection(BaseModel):
    image_id: int = Field(gt=0)
    model_id: int = Field(gt=0)
    request_id: UUID | None = None
    image_content_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    selected_model_version_id: int | None = Field(default=None, gt=0, le=2**31 - 1)
    selected_model_version: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def require_submission_number_for_selected_versions(self):
        if self.request_id is None and any(value is not None for value in (
            self.image_content_version, self.selected_model_version_id, self.selected_model_version,
        )):
            raise ValueError("提交影像或模型版本时需要同时填写提交编号")
        return self


class CreateIdentificationResultRequest(IdentificationSelection):
    repair_result_id: str | None = Field(default=None, min_length=1, max_length=32)


class RetryIdentificationResultRequest(BaseModel):
    request_id: UUID
    task_id: int = Field(gt=0, le=2**31 - 1)
    attempt_no: int = Field(gt=0, le=2**31 - 1)


class SegmentRequest(IdentificationSelection):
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
            labels = "、".join(map(str, invalid))
            raise ValueError(f"地物类别编号 {labels} 超出范围，请选择编号为 0～5 的类别")
        return list(dict.fromkeys(value))

    @field_validator("bbox")
    @classmethod
    def validate_bbox(cls, value: str) -> str:
        parts = [part.strip() for part in value.split(",")]
        if len(parts) != 4:
            raise ValueError("请按最小横坐标、最小纵坐标、最大横坐标、最大纵坐标的顺序填写地图范围，用英文逗号分隔")

        try:
            minx, miny, maxx, maxy = [float(part) for part in parts]
        except ValueError as exc:
            raise ValueError("地图范围须填写 4 个数字，依次为最小横坐标、最小纵坐标、最大横坐标和最大纵坐标") from exc

        if minx >= maxx or miny >= maxy:
            raise ValueError("地图范围有误，横坐标和纵坐标的最小值都必须小于各自的最大值")

        return ",".join(parts)

    @field_validator("srs")
    @classmethod
    def validate_srs(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not _SRS_RE.fullmatch(normalized):
            raise ValueError("请使用 EPSG 编码指定地图坐标系，例如 EPSG:4326")
        return normalized

IdentificationResultId = Annotated[str, Path()]
IdentificationRequestId = Annotated[UUID, Path()]
IdentificationPage = Annotated[int, Query(ge=1)]
IdentificationPageSize = Annotated[int, Query(ge=1, le=100)]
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
        raise ValueError("请选择编号为 0～5 的地物类别")
    return list(dict.fromkeys(classes))
