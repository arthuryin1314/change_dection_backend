from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from config.db_config import get_db
from models.users import User
from schemas.binary_change.contracts import (
    BinaryHistoryPage, BinaryHistoryPageSize, BinaryReportUnit, BinaryTaskId, BinaryVectorFormat, CreateBinaryChangeTask,
)
from schemas.resource.heavy_tasks import HeavyTaskId
from services.binary_change import results, tasks
from services.binary_change.errors import BinaryTaskError
from utils.security.get_user_by_token import get_current_user
from utils.web.disconnect import while_connected
from utils.web.response import api_response


router = APIRouter(prefix="/api/binary-change-tasks", tags=["binary-change-tasks"])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def _http_error(exc: BinaryTaskError) -> HTTPException:
    detail = {"message": str(exc), "data": exc.data} if exc.data else str(exc)
    return HTTPException(exc.status, detail)


@router.post("")
async def create_task(payload: CreateBinaryChangeTask, db: Database, current_user: CurrentUser):
    try:
        row, job = await tasks.submit_binary_task(db, user_id=current_user.id, **payload.model_dump())
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    data = jsonable_encoder(await tasks.serialize_task_progress(db, row, job))
    if job.status == "SUCCEEDED":
        return api_response(200, "已找到之前完成的二值检测任务", data)
    if job.has_failed:
        return api_response(200, "上次二值检测任务尚未清理完毕，请稍候", data)
    return api_response(202, "二值变化检测任务处理中", data)


@router.get("/history")
async def list_history(
    db: Database, current_user: CurrentUser,
    page: BinaryHistoryPage = 1,
    pageSize: BinaryHistoryPageSize = 10,
):
    data = await tasks.list_history(db, current_user.id, page, pageSize)
    return api_response(200, "查询成功", jsonable_encoder(data))


@router.get("/{task_id}")
async def get_task(task_id: BinaryTaskId, db: Database, current_user: CurrentUser):
    try:
        row, job = await tasks.get_task(db, current_user.id, task_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", jsonable_encoder(await tasks.serialize_task_progress(db, row, job)))


@router.get("/{task_id}/result")
async def get_result(task_id: BinaryTaskId, db: Database, current_user: CurrentUser):
    try:
        data = await results.get_summary(db, current_user.id, task_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    result_url = f"{router.prefix}/{data['task_id']}/result"
    raster_available = data["raster_status"] == "available"
    return api_response(200, "查询成功", jsonable_encoder({
        **data,
        "preview_url": f"{result_url}/preview" if raster_available else None,
        "raster_url": f"{result_url}/raster" if raster_available else None,
        "report_url": f"{result_url}/report.pdf" if raster_available else None,
    }))


@router.get("/{task_id}/result/preview")
async def get_preview(task_id: BinaryTaskId, db: Database, current_user: CurrentUser):
    try:
        png = await results.get_preview(db, current_user.id, task_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/{task_id}/result/raster")
async def download_raster(task_id: BinaryTaskId, db: Database, current_user: CurrentUser):
    try:
        path = await results.get_raster_path(db, current_user.id, task_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return FileResponse(path, media_type="image/tiff", filename=f"binary-change-{task_id}.tif")


@router.get("/{task_id}/result/vector", response_class=FileResponse)
async def download_vector(
    task_id: BinaryTaskId, db: Database, current_user: CurrentUser, format: BinaryVectorFormat,
) -> FileResponse:
    try:
        path, cleanup = await results.export_vector(db, current_user.id, task_id, format)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return FileResponse(
        path,
        media_type="application/geopackage+sqlite3" if format == "gpkg" else "application/zip",
        filename=f"binary-change-{task_id}{path.suffix}",
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(cleanup),
    )


@router.get("/{task_id}/result/report.pdf", response_class=Response,
            responses={200: {"content": {"application/pdf": {}}}})
async def get_report(
    task_id: BinaryTaskId, request: Request, db: Database, current_user: CurrentUser,
    unit: BinaryReportUnit = "ha", heavy_task_id: HeavyTaskId = None,
) -> Response:
    try:
        pdf = await while_connected(request, results.get_report(
            db, current_user.id, task_id, unit, heavy_task_id=heavy_task_id,
        ))
    except BinaryTaskError as exc:
        if "missing_items" in exc.data:
            return api_response(exc.status, str(exc), {**exc.data, "error_code": "REPORT_ITEMS_MISSING"})
        raise _http_error(exc) from exc
    return Response(content=pdf, media_type="application/pdf", headers={"Cache-Control": "no-store"})
