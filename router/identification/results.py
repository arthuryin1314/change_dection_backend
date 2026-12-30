from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from config.db_config import get_db
from router.identification.errors import raise_http_error
from schemas.identification.contracts import (
    CreateIdentificationResultRequest,
    IdentificationIdentity,
    IdentificationPage,
    IdentificationPageSize,
    IdentificationRequestId,
    IdentificationResultId,
    IdentificationVectorFormat,
    RenderBBox,
    RenderClasses,
    RenderSize,
    RenderSRS,
    RetryIdentificationResultRequest,
    render_class_selection,
)
from schemas.identification.status import SUCCEEDED
from services.identification import raster, results
from services.identification.errors import IdentificationError
from services.inference.queue import QueuedInferenceRuntime, get_inference_runtime
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api/identification-results", tags=["identification-results"])


@router.post("")
async def create_identification_result(
    payload: CreateIdentificationResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime: QueuedInferenceRuntime = Depends(get_inference_runtime),
):
    try:
        data = await results.submit_background(db, runtime, current_user.id, current_user.is_admin, payload)
    except IdentificationError as exc:
        raise_http_error(exc)
    reused = data["status"] == SUCCEEDED
    message = "已有匹配的识别结果，无需重新识别" if reused else "已受理识别任务"
    return api_response(200 if reused else 202, message, data)


@router.get("/requests/{request_id}")
async def get_identification_request(
    request_id: IdentificationRequestId,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user=Depends(get_current_user),
):
    headers = {"Cache-Control": "no-store"}
    try:
        data = await results.get_request(db, request_id, current_user.id, current_user.is_admin)
    except IdentificationError as exc:
        raise_http_error(exc, headers=headers)
    return api_response(200, "已找到原识别提交", data, headers=headers)


@router.post("/{result_id}/retry")
async def retry_identification_result(
    result_id: IdentificationResultId,
    payload: RetryIdentificationResultRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    runtime: Annotated[QueuedInferenceRuntime, Depends(get_inference_runtime)],
    current_user=Depends(get_current_user),
):
    try:
        data = await results.retry_background(db, runtime, current_user.id, current_user.is_admin, result_id, payload)
    except IdentificationError as exc:
        raise_http_error(exc)
    reused = data["status"] == SUCCEEDED
    return api_response(200 if reused else 202, "已使用匹配的识别结果" if reused else "已受理原任务重试", data)


@router.get("/history")
async def list_identification_history(
    page: IdentificationPage = 1,
    page_size: IdentificationPageSize = 20,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    data = await results.list_history(db, current_user.id, current_user.is_admin, page, page_size)
    return api_response(200, "查询成功", data)


@router.get("/history/{result_id}")
async def get_identification_history(
    result_id: IdentificationResultId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        data = await results.get_history(db, result_id, current_user.id, current_user.is_admin)
    except IdentificationError as exc:
        raise_http_error(exc)
    return api_response(200, "查询成功", data)


@router.post("/{result_id}/areas")
async def calculate_identification_result_areas(
    result_id: IdentificationResultId,
    identity_sha256: IdentificationIdentity,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        data, reused = await raster.calculate_areas(db, result_id, current_user.id, identity_sha256)
    except IdentificationError as exc:
        raise_http_error(exc)
    return api_response(200, "已使用之前保存的面积统计" if reused else "面积统计完成", data)


@router.get("/{result_id}")
async def get_identification_result(
    result_id: IdentificationResultId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    headers = {"Cache-Control": "no-store"}
    try:
        data = await results.get_result(db, result_id, current_user.id, current_user.is_admin)
    except IdentificationError as exc:
        raise_http_error(exc, headers=headers)
    return api_response(200, "查询成功", data, headers=headers)


@router.get("/{result_id}/render")
async def render_identification_result(
    result_id: IdentificationResultId,
    bbox: RenderBBox,
    width: RenderSize,
    height: RenderSize,
    srs: RenderSRS = "EPSG:4326",
    classes: RenderClasses = None,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        selected = render_class_selection(classes)
    except ValueError as exc:
        raise HTTPException(422, {"message": "请选择可用的地物类别", "data": {"field": "classes"}}) from exc
    try:
        image = await raster.render_result(
            db, result_id, current_user.id, bbox=bbox, width=width, height=height, srs=srs, classes=selected,
        )
    except IdentificationError as exc:
        raise_http_error(exc)
    return Response(content=image, media_type="image/png")


@router.get("/{result_id}/vector", response_class=FileResponse)
async def download_identification_vector(
    result_id: IdentificationResultId,
    format: IdentificationVectorFormat,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
) -> FileResponse:
    try:
        path, temporary = await raster.export_vector(db, result_id, current_user.id, format)
    except IdentificationError as exc:
        raise_http_error(exc)
    return FileResponse(
        path,
        media_type="application/geopackage+sqlite3" if format == "gpkg" else "application/zip",
        filename=f"identification-{result_id}{path.suffix}",
        background=BackgroundTask(temporary.cleanup),
    )
