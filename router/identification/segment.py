import asyncio
import base64
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pyproj.exceptions import CRSError as ProjectionError
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from schemas.identification.contracts import SegmentRequest
from services.inference_runtime import get_inference_runtime
from services.queued_inference import QueuedInferenceRuntime
from utils.gis.classification_render import RenderBoundsError, render_classification_png
from utils.security.get_user_by_token import get_current_user
from utils.web.errors import InferenceUnavailableError
from utils.web.response import success_response


router = APIRouter(prefix="/api", tags=["segment"])
logger = logging.getLogger(__name__)

SEGMENT_FAILURE_DETAIL = "地物识别失败，请稍后重试"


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
