from pyproj.exceptions import CRSError as ProjectionError
from sqlalchemy.ext.asyncio import AsyncSession

from schemas.identification.contracts import SegmentRequest
from services.identification import raster
from services.identification.errors import IdentificationInvalidError
from services.inference.errors import identification_failure_detail
from services.inference.queue import QueuedInferenceRuntime
from utils.gis.classification_render import RenderBoundsError


async def segment_image(
    db: AsyncSession,
    runtime: QueuedInferenceRuntime,
    user_id: int,
    payload: SegmentRequest,
) -> tuple[bytes, str]:
    options = {"selection": payload} if payload.request_id is not None else {}
    row, _ = await runtime.submit(db, payload.image_id, payload.model_id, user_id, **options)
    result_id = row.id
    try:
        row = await runtime.wait(db, result_id)
    except IdentificationInvalidError as exc:
        if payload.request_id is None:
            raise
        detail = identification_failure_detail(str(exc))
        assert detail is not None
        raise IdentificationInvalidError(
            detail, request_id=str(payload.request_id), result_id=result_id,
            error_code="IDENTIFICATION_EXECUTION_FAILED",
        ) from exc
    classes_path, valid_mask_path = row.classes_path, row.valid_mask_path
    await db.rollback()
    try:
        async with raster.classification_render_slots:
            png = await raster.render_saved_raster(
                classes_path,
                valid_mask_path,
                bbox=payload.bbox,
                width=payload.width,
                height=payload.height,
                srs=payload.srs,
                classes=payload.classes if payload.classes is not None else list(range(6)),
            )
            return png, result_id
    except RenderBoundsError as exc:
        raise IdentificationInvalidError(str(exc)) from exc
    except ProjectionError as exc:
        raise IdentificationInvalidError(f"地图不支持坐标系 {payload.srs}，请改用其他坐标系") from exc
