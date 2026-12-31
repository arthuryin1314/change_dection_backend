from typing import cast

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from config.db_config import get_db
from router.exports.responses import LeasedDownload, export_http_error
from router.identification.errors import raise_http_error
from schemas.change.contracts import (
    ChangeArtifactName,
    ChangeRequestId,
    ChangeResultId,
    CreateChangeResultRequest,
    RegenerateChangeMappingRequest,
    REPORT_UNITS,
    ReportUnitQuery,
    RetryChangeResultRequest,
    StopChangeMappingRequest,
)
from schemas.change.status import ACTIVE_MAPPING_STATES
from schemas.history.contracts import HistoryPage, HistoryPageSize
from schemas.exports.pdf import PdfComparisonResultId, PdfReportRequest, ReportUnit
from schemas.resource.heavy_tasks import HeavyTaskId
from services.change import downloads, mapping_actions, report, results, submissions
from services.change.errors import ChangeResultError
from services.exports import downloads as export_downloads
from services.exports.artifacts import ExportError
from services.identification.errors import IdentificationError
from services.inference.queue import QueuedInferenceRuntime, get_inference_runtime
from utils.security.get_user_by_token import get_current_user
from utils.web.disconnect import while_connected
from utils.web.response import api_response


router = APIRouter(prefix="/api/change-results", tags=["change-results"])
_SUBMISSION_ACCEPTED_MESSAGE = "变化分析任务已受理"


def _http_error(exc: ChangeResultError, *, headers: dict[str, str] | None = None) -> HTTPException:
    detail = {"message": str(exc), "data": exc.data} if exc.data is not None else str(exc)
    return HTTPException(status_code=exc.status, detail=detail, headers=headers)


def _error_response(exc: ChangeResultError, *, headers: dict[str, str] | None = None):
    if exc.data is None or exc.status >= 500:
        raise _http_error(exc, headers=headers) from exc
    return api_response(exc.status, str(exc), exc.data, headers=headers)


class _GeneratedDownloadResponse(FileResponse):
    def __init__(self, download: downloads.GeneratedDownload) -> None:
        super().__init__(
            download.path,
            media_type=download.media_type,
            filename=download.filename,
            headers={"Cache-Control": "no-store"},
        )
        self.cleanup = download.cleanup

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await run_in_threadpool(self.cleanup)


@router.get("/history")
async def list_change_history(
    page: HistoryPage = 1,
    page_size: HistoryPageSize = 20,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    data = await results.list_history(db, current_user.id, page, page_size)
    return api_response(200, "查询成功", data)


@router.get("/history/{result_id}/report.pdf")
async def get_change_history_report(
    result_id: PdfComparisonResultId,
    request: Request,
    unit: ReportUnitQuery = "ha",
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    heavy_task_id: HeavyTaskId = None,
):
    try:
        if unit in REPORT_UNITS:
            saved = await export_downloads.existing_pdf_preview(
                db, current_user,
                PdfReportRequest(source="classification_change", result_id=str(result_id), unit=cast(ReportUnit, unit)),
            )
            if saved is not None:
                return LeasedDownload(saved, export_downloads.pdf, disposition="inline")
        content = await while_connected(request, report.build_change_report(
            db, result_id, current_user.id, unit, task_id=heavy_task_id,
        ))
    except report.ReportError as exc:
        return api_response(exc.status, exc.message, exc.data)
    except ExportError as exc:
        raise export_http_error(exc) from exc
    return Response(content=content, media_type="application/pdf", headers={"Cache-Control": "no-store"})


@router.get("/history/{result_id}")
async def get_change_history(
    result_id: ChangeResultId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        data = await results.get_history(db, result_id, current_user.id)
    except ChangeResultError as exc:
        return _error_response(exc)
    return api_response(200, "查询成功", data)


@router.post("/history/{result_id}/mapping/stop")
async def stop_change_mapping(
    result_id: ChangeResultId,
    payload: StopChangeMappingRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        data = await mapping_actions.request_stop(db, current_user.id, result_id, payload.expected_mapping_attempt_id)
    except ChangeResultError as exc:
        return _error_response(exc)
    stopping = data["mapping_status"] == "STOPPING"
    return api_response(202 if stopping else 200, "正在停止制图" if stopping else "已查询当前制图状态", data)


@router.post("/history/{result_id}/mapping/regenerate")
async def regenerate_change_mapping(
    result_id: ChangeResultId,
    payload: RegenerateChangeMappingRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        data = await mapping_actions.regenerate(db, current_user.id, result_id, payload)
    except ChangeResultError as exc:
        return _error_response(exc)
    active = data["mapping_status"] in ACTIVE_MAPPING_STATES
    return api_response(202 if active else 200, "制图任务处理中" if active else "已查询当前制图状态", data)


@router.get("/history/{result_id}/artifacts/{artifact_name}")
async def get_change_history_artifact(
    result_id: ChangeResultId,
    artifact_name: ChangeArtifactName,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        row = await results.get_downloadable_history(db, result_id, current_user.id)
        path, media_type = await run_in_threadpool(downloads.artifact_path, row, artifact_name)
    except ChangeResultError as exc:
        raise _http_error(exc) from exc
    return FileResponse(path, media_type=media_type, filename=artifact_name)


@router.get("/history/{result_id}/download.zip")
async def download_change_history_artifacts(
    result_id: ChangeResultId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        row = await results.get_downloadable_history(db, result_id, current_user.id)
        download = await downloads.create_zip(db, row)
    except ChangeResultError as exc:
        raise _http_error(exc) from exc
    return _GeneratedDownloadResponse(download)


@router.get("/history/{result_id}/vector", deprecated=True)
async def retired_vector_export(result_id: ChangeResultId, current_user=Depends(get_current_user)):
    raise HTTPException(410, "矢量导出已改为后台生成，请刷新页面后重新导出。")


@router.post("")
async def create_change_result(
    payload: CreateChangeResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime: QueuedInferenceRuntime = Depends(get_inference_runtime),
):
    try:
        data = await submissions.create_change_result(db, current_user.id, payload, runtime)
    except IdentificationError as exc:
        raise_http_error(exc)
    except ChangeResultError as exc:
        return _error_response(exc)
    if data["status"] == "CANCELLED":
        return api_response(200, "排队任务已取消", data)
    if data["status"] in ("STOPPING", "STOPPED"):
        return api_response(200, "已找到原分类对比任务", data)
    return api_response(202, _SUBMISSION_ACCEPTED_MESSAGE, data)


@router.post("/{request_id}/retry")
async def retry_change_result(
    request_id: ChangeRequestId,
    payload: RetryChangeResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime: QueuedInferenceRuntime = Depends(get_inference_runtime),
):
    try:
        data = await submissions.retry_change_result(db, current_user.id, str(request_id), payload, runtime)
    except IdentificationError as exc:
        raise_http_error(exc)
    except ChangeResultError as exc:
        return _error_response(exc)
    if data["status"] == "CANCELLED":
        return api_response(200, "排队任务已取消", data)
    if data["status"] in ("STOPPING", "STOPPED"):
        return api_response(200, "已找到原分类对比任务", data)
    return api_response(202, _SUBMISSION_ACCEPTED_MESSAGE, data)


@router.get("/{request_id}")
async def get_change_result(
    request_id: ChangeRequestId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    headers = {"Cache-Control": "no-store"}
    try:
        status, message, data = await results.get_request_response(db, str(request_id), current_user.id)
    except ChangeResultError as exc:
        return _error_response(exc, headers=headers)
    return api_response(status, message, data, headers=headers)


@router.get("/{request_id}/artifacts/{artifact_name}")
async def get_change_result_artifact(
    request_id: ChangeRequestId,
    artifact_name: ChangeArtifactName,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        row = await results.get_downloadable_result(db, str(request_id), current_user.id)
        path, media_type = await run_in_threadpool(downloads.artifact_path, row, artifact_name)
    except ChangeResultError as exc:
        raise _http_error(exc) from exc
    return FileResponse(path, media_type=media_type, filename=artifact_name)


@router.get("/{request_id}/download.zip")
async def download_change_result_artifacts(
    request_id: ChangeRequestId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        row = await results.get_downloadable_result(db, str(request_id), current_user.id)
        download = await downloads.create_zip(db, row)
    except ChangeResultError as exc:
        raise _http_error(exc) from exc
    return _GeneratedDownloadResponse(download)


@router.get("/{request_id}/artifacts")
async def get_change_result_artifacts(
    request_id: ChangeRequestId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        data = await results.get_artifact_metadata(db, str(request_id), current_user.id)
    except ChangeResultError as exc:
        return _error_response(exc)
    return api_response(200, "查询成功", data)
