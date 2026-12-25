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
    IdentificationResultId,
    IdentificationSourceId,
    IdentificationVectorFormat,
    RenderBBox,
    RenderClasses,
    RenderSize,
    RenderSRS,
    render_class_selection,
)
from schemas.identification.status import FAILED, PROCESSING, SUCCEEDED
from services.identification import raster, results
from services.identification.errors import IdentificationError
from services.inference.queue import QueuedInferenceRuntime, get_inference_runtime
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api/identification-results", tags=["identification-results"])


_RESOLUTION_MESSAGES = {
    "MISSING": "暂未找到匹配的识别结果，请核对所选影像和模型",
    PROCESSING: "正在处理识别结果",
    FAILED: "地物识别失败，请查看任务的失败原因",
    "UNAVAILABLE": "暂时无法读取识别结果文件，请联系开发人员",
    SUCCEEDED: "查询成功",
}


@router.post("")
async def create_identification_result(
    payload: CreateIdentificationResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime: QueuedInferenceRuntime = Depends(get_inference_runtime),
):
    try:
        options = {"repair_result_id": payload.repair_result_id} if payload.repair_result_id is not None else {}
        row, job = await runtime.submit(db, payload.image_id, payload.model_id, current_user.id, **options)
    except IdentificationError as exc:
        raise_http_error(exc)
    reused = row.status == SUCCEEDED
    message = "已有匹配的识别结果，无需重新识别" if reused else "识别任务已排队，轮到后会自动开始"
    return api_response(200 if reused else 202, message, {
        "result_id": row.id, "status": row.status, "task_status": job.status,
    })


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


@router.get("/resolve")
async def resolve_identification_result(
    image_id: IdentificationSourceId,
    model_id: IdentificationSourceId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        data = await results.resolve_result(
            db, user_id=current_user.id, image_id=image_id, model_id=model_id, is_admin=current_user.is_admin,
        )
    except IdentificationError as exc:
        raise_http_error(exc)
    return api_response(200, _RESOLUTION_MESSAGES[data["status"]], data)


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
    try:
        data = await results.get_result(db, result_id, current_user.id, current_user.is_admin)
    except IdentificationError as exc:
        raise_http_error(exc)
    return api_response(200, "查询成功", data)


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
