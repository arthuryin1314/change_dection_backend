import base64
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from router.identification.errors import raise_http_error
from schemas.identification.contracts import SegmentRequest
from services.identification import segment
from services.identification.errors import IdentificationError
from services.inference.queue import QueuedInferenceRuntime, get_inference_runtime
from utils.security.get_user_by_token import get_current_user
from utils.web.errors import InferenceUnavailableError
from utils.web.exception import internal_error_response
from utils.web.response import success_response


router = APIRouter(prefix="/api", tags=["segment"])
@router.post("/segment", summary="地物识别")
async def segment_image(
    payload: SegmentRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user=Depends(get_current_user),
    runtime: QueuedInferenceRuntime = Depends(get_inference_runtime),
):
    user_id = current_user.id
    try:
        png, result_id = await segment.segment_image(db, runtime, user_id, payload)
        data = {
            "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"), "bbox": payload.bbox,
        }
        if payload.request_id is not None:
            data.update(request_id=str(payload.request_id), result_id=result_id)
        return success_response(message="识别成功", data=data)
    except IdentificationError as exc:
        raise_http_error(exc)
    except InferenceUnavailableError:
        raise
    except Exception as exc:
        return internal_error_response(request, exc, operation={
            "image_id": payload.image_id, "model_id": payload.model_id, "user_id": user_id,
        })
