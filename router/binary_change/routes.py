from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from config.db_config import get_db
from models.users import User
from schemas.binary_change.contracts import (
    BinaryHistoryPage, BinaryHistoryPageSize, BinaryReportUnit, BinaryRequestId, BinaryTaskId, BinaryVectorFormat,
    CreateBinaryChangeTask, RetryBinaryChangeTask,
)
from schemas.resource.heavy_tasks import HeavyTaskId
from services.binary_change import results, tasks
from services.binary_change.errors import BinaryTaskError
from services.binary_change.submissions import retry_binary_task, submit_binary_task
from utils.security.get_user_by_token import get_current_user
from utils.web.disconnect import while_connected
from utils.web.response import api_response


router = APIRouter(prefix="/api/binary-change-tasks", tags=["binary-change-tasks"])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def _http_error(exc: BinaryTaskError) -> HTTPException:
    detail = {"message": str(exc), "data": exc.data} if exc.data else str(exc)
    return HTTPException(exc.status, detail, headers={"Cache-Control": "no-store"})


@router.post("")
async def create_task(payload: CreateBinaryChangeTask, db: Database, current_user: CurrentUser):
    try:
        row, job = await submit_binary_task(db, current_user.id, payload)
        data = (await tasks.get_request(db, current_user.id, payload.request_id) if payload.request_id is not None
                else await tasks.serialize_task_progress(db, row, job))
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return _submission_response(data)


def _submission_response(data: dict):
    data = jsonable_encoder(data)
    if data["status"] == "SUCCEEDED" or data["history_succeeded"]:
        return api_response(200, "已找到之前完成的二值检测任务", data)
    if data["status"] in ("FAILED", "TIMEOUT"):
        return api_response(200, "已找到这次二值检测任务，请查看失败原因", data)
    return api_response(202, "二值变化检测任务处理中", data)


@router.get("/history")
async def list_history(
    db: Database, current_user: CurrentUser,
    page: BinaryHistoryPage = 1,
    pageSize: BinaryHistoryPageSize = 10,
):
    data = await tasks.list_history(db, current_user.id, page, pageSize)
    return api_response(200, "查询成功", jsonable_encoder(data))


@router.get("/requests/{request_id}")
async def get_request(request_id: BinaryRequestId, db: Database, current_user: CurrentUser):
    try:
        data = await tasks.get_request(db, current_user.id, request_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", jsonable_encoder(data), headers={"Cache-Control": "no-store"})


@router.get("/{task_id}")
async def get_task(
    task_id: BinaryTaskId, db: Database, current_user: CurrentUser,
    personal_task_id: Annotated[int | None, Query(gt=0, le=2**31 - 1)] = None,
):
    try:
        row, job = await tasks.get_task(db, current_user.id, task_id)
        data = await tasks.serialize_task_progress(db, row, job, personal_task_id=personal_task_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", jsonable_encoder(data), headers={"Cache-Control": "no-store"})


@router.post("/{task_id}/retry")
async def retry_task(task_id: BinaryTaskId, payload: RetryBinaryChangeTask, db: Database, current_user: CurrentUser):
    try:
        await retry_binary_task(db, current_user.id, task_id, payload)
        data = await tasks.get_request(db, current_user.id, payload.request_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return _submission_response(data)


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
