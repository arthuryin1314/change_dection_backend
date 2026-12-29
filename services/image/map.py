import asyncio

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from crud.image import records
from models.images import Image
from services.image import content
from services.image.errors import IMAGE_NOT_FOUND_MESSAGE, WorkflowConflictError, WorkflowNotFoundError
from utils.gis import geoserver


def current_layer_name(image: Image) -> str | None:
    if not image.layer_name and not image.wms_url:
        return image.legacy_layer_name
    return image.layer_name


async def render_map(
    db: AsyncSession,
    user_id: int,
    image_id: int,
    http: httpx.AsyncClient,
    *,
    layer_name: str,
    content_version: str | None,
    bbox: tuple[float, float, float, float],
    width: int,
    height: int,
) -> bytes:
    image = await records.get_image_by_id(db, image_id, user_id)
    if image is None:
        raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE)
    layer = current_layer_name(image)
    if not layer:
        raise WorkflowNotFoundError("这张影像暂未发布地图，请刷新影像资料后重试")
    if layer != layer_name or image.content_version != content_version:
        raise WorkflowConflictError("这张影像或地图图层已更新，请重新选择影像")
    if content_version is not None and await asyncio.to_thread(content.current_version, image) != content_version:
        raise WorkflowConflictError("影像原件已变更或无法读取，请刷新影像资料后重试")

    # Complete the read transaction before waiting for map rendering.
    await db.rollback()
    return await geoserver.render_wms_png(http, layer, bbox, width, height)
