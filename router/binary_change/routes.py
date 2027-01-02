from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from models.users import User
from router.exports.responses import LeasedDownload, LeasedLegacyPdf, export_http_error
from router.resource.responses import ResultDownload
from schemas.binary_change.contracts import (
    BinaryHistoryPage, BinaryHistoryPageSize, BinaryReportUnit, BinaryRequestId, BinaryTaskId,
    CreateBinaryChangeTask, CreateBinaryRepair, RetryBinaryChangeTask,
)
from schemas.resource.heavy_tasks import HeavyTaskId
from schemas.exports.pdf import PdfBinaryResultId, PdfReportRequest
from services.binary_change import repairs, results, tasks
from services.binary_change.errors import BinaryTaskError
from services.binary_change.submissions import retry_binary_task, submit_binary_task
from services.exports import downloads as export_downloads
from services.exports.artifacts import ExportError
from services.resource import downloads as result_downloads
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
    if data["status"] == "CANCELLED":
        return api_response(200, "排队任务已取消", data)
    if data["status"] in ("STOPPING", "STOPPED"):
        return api_response(200, "已找到原二值检测任务", data)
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
        data = await repairs.get_result(db, current_user.id, task_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return _result_response(data)


@router.post("/{task_id}/result/check")
async def recheck_result(task_id: BinaryTaskId, db: Database, current_user: CurrentUser):
    try:
        data = await repairs.get_result(db, current_user.id, task_id, recheck=True)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return _result_response(data)


def _result_response(data: dict):
    result_url = f"{router.prefix}/{data['task_id']}/result"
    raster_available = data["raster_status"] == "available"
    return api_response(200, "查询成功", jsonable_encoder({
        **data,
        "preview_url": f"{result_url}/preview" if raster_available else None,
        "raster_url": f"{result_url}/raster" if raster_available else None,
        "report_url": f"{result_url}/report.pdf" if raster_available else None,
    }), headers={"Cache-Control": "no-store"})


@router.post("/{task_id}/result/repairs")
async def repair_result(task_id: BinaryTaskId, payload: CreateBinaryRepair, db: Database, current_user: CurrentUser):
    try:
        repair = await repairs.submit(db, current_user.id, task_id, payload.request_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    code = 202 if repair.status in {"QUEUED", "RUNNING", "STOPPING"} else 200
    return api_response(code, "已找到这次成果修复", repair.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


@router.get("/{task_id}/result/repairs/requests/{request_id}")
async def get_repair_request(task_id: BinaryTaskId, request_id: BinaryRequestId, db: Database, current_user: CurrentUser):
    try:
        repair = await repairs.get_request(db, current_user.id, task_id, request_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", repair.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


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
        download = await results.lease_raster(db, current_user.id, task_id)
    except BinaryTaskError as exc:
        raise _http_error(exc) from exc
    return ResultDownload(download, media_type="image/tiff", filename=f"binary-change-{task_id}.tif")


@router.get("/{task_id}/result/vector", deprecated=True)
async def retired_vector_export(task_id: BinaryTaskId, current_user: CurrentUser):
    raise HTTPException(410, "矢量导出已改为后台生成，请刷新页面后重新导出。")


@router.get("/{task_id}/result/report.pdf", response_class=Response,
            responses={200: {"content": {"application/pdf": {}}}})
async def get_report(
    task_id: PdfBinaryResultId, request: Request, db: Database, current_user: CurrentUser,
    unit: BinaryReportUnit = "ha", heavy_task_id: HeavyTaskId = None,
) -> Response:
    user_id = current_user.id
    try:
        saved = await export_downloads.existing_pdf_preview(
            db, current_user, PdfReportRequest(source="binary_change", result_id=task_id, unit=unit),
        )
        if saved is not None:
            return LeasedDownload(saved, export_downloads.pdf, disposition="inline")
        pdf = await while_connected(request, results.get_report(
            db, user_id, task_id, unit, heavy_task_id=heavy_task_id,
        ))
    except BinaryTaskError as exc:
        if "missing_items" in exc.data:
            return api_response(exc.status, str(exc), {**exc.data, "error_code": "REPORT_ITEMS_MISSING"})
        raise _http_error(exc) from exc
    except ExportError as exc:
        raise export_http_error(exc) from exc
    download = await result_downloads.lease(db, None, user_id, ("binary_change", task_id))
    return LeasedLegacyPdf(pdf, download)
