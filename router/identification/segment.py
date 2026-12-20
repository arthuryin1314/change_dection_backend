import base64
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from router.identification.errors import raise_http_error
from schemas.identification.contracts import SegmentRequest
from services.identification import segment
from services.identification.errors import IdentificationError
from services.inference.runtime import get_inference_runtime
from services.inference.queue import QueuedInferenceRuntime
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
        png = await segment.segment_image(db, runtime, current_user.id, payload)
        return success_response(message="识别成功", data={
            "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"), "bbox": payload.bbox,
        })
    except IdentificationError as exc:
        raise_http_error(exc)
    except InferenceUnavailableError:
        raise
    except Exception:
        logger.exception(
            "地物识别失败: image_id=%s model_id=%s user_id=%s",
            payload.image_id,
            payload.model_id,
            current_user.id,
        )
        raise HTTPException(status_code=500, detail=SEGMENT_FAILURE_DETAIL)
