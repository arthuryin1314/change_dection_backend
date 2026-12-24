import asyncio

from pyproj.exceptions import CRSError as ProjectionError
from sqlalchemy.ext.asyncio import AsyncSession

from schemas.identification.contracts import SegmentRequest
from services.identification.errors import IdentificationInvalidError
from services.inference.queue import QueuedInferenceRuntime
from utils.gis.classification_render import RenderBoundsError, render_classification_png


async def segment_image(
    db: AsyncSession,
    runtime: QueuedInferenceRuntime,
    user_id: int,
    payload: SegmentRequest,
) -> bytes:
    row, _ = await runtime.submit(db, payload.image_id, payload.model_id, user_id)
    row = await runtime.wait(db, row.id)
    try:
        return await asyncio.to_thread(
            render_classification_png,
            row.classes_path,
            row.valid_mask_path,
            bbox=payload.bbox,
            width=payload.width,
            height=payload.height,
            srs=payload.srs,
            classes=payload.classes if payload.classes is not None else list(range(6)),
        )
    except RenderBoundsError as exc:
        raise IdentificationInvalidError(str(exc)) from exc
    except ProjectionError as exc:
        raise IdentificationInvalidError(f"地图不支持坐标系 {payload.srs}，请改用其他坐标系") from exc
