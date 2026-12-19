import asyncio
import base64
import logging
import re
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from pyproj.exceptions import CRSError as ProjectionError
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from services.inference_runtime import get_inference_runtime
from services.queued_inference import QueuedInferenceRuntime
from utils.gis.classification_render import RenderBoundsError, render_classification_png
from utils.security.get_user_by_token import get_current_user
from utils.web.errors import InferenceUnavailableError
from utils.web.response import success_response


router = APIRouter(prefix="/api", tags=["segment"])
logger = logging.getLogger(__name__)

_SRS_RE = re.compile(r"^EPSG:\d{4,6}$", re.IGNORECASE)
SEGMENT_FAILURE_DETAIL = "地物识别失败，请稍后重试"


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


@router.post("/segment", summary="地物识别")
async def segment_image(
    payload: SegmentRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user=Depends(get_current_user),
    runtime: QueuedInferenceRuntime = Depends(get_inference_runtime),
):
    try:
        row, _ = await runtime.submit(db, payload.image_id, payload.model_id, current_user.id)
        row = await runtime.wait(db, row.id)
        try:
            png = await asyncio.to_thread(render_classification_png,
                row.classes_path, row.valid_mask_path, bbox=payload.bbox, width=payload.width,
                height=payload.height, srs=payload.srs,
                classes=payload.classes if payload.classes is not None else list(range(6)))
        except RenderBoundsError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProjectionError as exc:
            raise HTTPException(422, f"srs 不被支持: {payload.srs}") from exc
        return success_response(message="识别成功", data={
            "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"), "bbox": payload.bbox,
        })
    except (HTTPException, InferenceUnavailableError):
        raise
    except Exception:
        logger.exception(
            "地物识别失败: image_id=%s model_id=%s user_id=%s",
            payload.image_id,
            payload.model_id,
            current_user.id,
        )
        raise HTTPException(status_code=500, detail=SEGMENT_FAILURE_DETAIL)
