from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from config.db_config import get_db
from crud.history import unified
from models.users import User
from schemas.change.contracts import (
    ChangeArtifactName,
    ChangePage,
    ChangePageSize,
    ChangeRequestId,
    ChangeResultId,
    ChangeVectorFormat,
    CreateChangeResultRequest,
    ReportUnitQuery,
    RetryChangeResultRequest,
)
from schemas.change.status import FAILED, PROCESSING
from schemas.history.contracts import HistoryMode
from services.change import downloads, report, results, submissions
from services.change.errors import ChangeResultError
from services.inference_runtime import get_inference_runtime
from services.queued_inference import QueuedInferenceRuntime
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api/change-results", tags=["change-results"])


def _http_error(exc: ChangeResultError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


def _error_response(exc: ChangeResultError):
    if exc.data is None:
        raise _http_error(exc) from exc
    return api_response(exc.status, str(exc), exc.data)


def _download_response(download: downloads.GeneratedDownload) -> FileResponse:
    return FileResponse(
        download.path,
        media_type=download.media_type,
        filename=download.filename,
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(download.cleanup),
    )


@router.get("/history")
async def list_change_history(
    page: ChangePage = 1,
    page_size: ChangePageSize = 20,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    data = await results.list_history(db, current_user.id, page, page_size)
    return api_response(200, "查询成功", data)


def _history_image_summary(snapshot: dict | None) -> dict:
    source = {} if snapshot is None else snapshot
    return {"name": source.get("name"), "capture_date": source.get("capture_date")}


@router.get("/history/unified")
async def list_unified_history(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
    mode: HistoryMode | None = None,
    page: ChangePage = 1,
    page_size: ChangePageSize = 20,
):
    rows, total = await unified.list_unified_history(
        db, current_user.id, mode=mode, offset=(page - 1) * page_size, limit=page_size,
    )
    return api_response(200, "查询成功", {
        "items": [{
            "mode": row.mode,
            "result_id": row.classification_id if row.mode == "classification" else row.binary_id,
            "completed_at": results.format_timestamp(row.completed_at),
            "result_status": "AVAILABLE" if row.available else "INCOMPLETE",
            "model_available": row.model_available,
            "source": {
                "before": _history_image_summary(row.before),
                "after": _history_image_summary(row.after),
                "model": {"name": row.model_name},
            },
        } for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    })


@router.get("/history/{result_id}/report.pdf")
async def get_change_history_report(
    result_id: ChangeResultId,
    unit: ReportUnitQuery = "ha",
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        content = await report.build_change_report(db, result_id, current_user.id, unit)
    except report.ReportError as exc:
        return api_response(exc.status, exc.message, {"missing_items": exc.missing_items})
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


@router.get("/history/{result_id}/artifacts/{artifact_name}")
async def get_change_history_artifact(
    result_id: ChangeResultId,
    artifact_name: ChangeArtifactName,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        row = await results.get_downloadable_history(db, result_id, current_user.id)
        path, media_type = downloads.artifact_path(row, artifact_name)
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
        download = downloads.create_zip(row)
    except ChangeResultError as exc:
        raise _http_error(exc) from exc
    return _download_response(download)


@router.get("/history/{result_id}/vector", response_class=FileResponse)
async def download_classification_change_vector(
    result_id: ChangeResultId,
    format: ChangeVectorFormat,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> FileResponse:
    try:
        download = await downloads.export_vector(db, result_id, current_user.id, format)
    except ChangeResultError as exc:
        raise _http_error(exc) from exc
    return _download_response(download)


@router.post("")
async def create_change_result(
    payload: CreateChangeResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime: QueuedInferenceRuntime = Depends(get_inference_runtime),
):
    try:
        row = await submissions.create_change_result(db, current_user.id, payload, runtime)
    except ChangeResultError as exc:
        return _error_response(exc)
    return api_response(202, "变化分析任务已接收", results.serialize_result(row, str(payload.request_id)))


@router.post("/{request_id}/retry")
async def retry_change_result(
    request_id: ChangeRequestId,
    payload: RetryChangeResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime: QueuedInferenceRuntime = Depends(get_inference_runtime),
):
    try:
        row = await submissions.retry_change_result(db, current_user.id, str(request_id), payload, runtime)
    except ChangeResultError as exc:
        return _error_response(exc)
    return api_response(202, "变化分析任务已接收", results.serialize_result(row, str(payload.request_id)))


@router.get("/{request_id}")
async def get_change_result(
    request_id: ChangeRequestId,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    value = str(request_id)
    try:
        row = await results.get_current_result(db, value, current_user.id)
    except ChangeResultError as exc:
        raise _http_error(exc) from exc

    if row.status == PROCESSING:
        return api_response(202, "变化分析处理中", results.serialize_result(row, value))
    if row.status == FAILED:
        data = dict(row.error_data or {})
        data.update(
            {
                "request_id": value,
                "status": row.status,
                "phase": row.phase,
                "error_code": row.error_code,
            }
        )
        return api_response(row.error_http_status, row.error_message, data)
    return api_response(200, "变化分析完成", results.serialize_result(row, value))


@router.get("/{request_id}/artifacts/{artifact_name}")
async def get_change_result_artifact(
    request_id: ChangeRequestId,
    artifact_name: ChangeArtifactName,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        row = await results.get_downloadable_result(db, str(request_id), current_user.id)
        path, media_type = downloads.artifact_path(row, artifact_name)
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
        download = downloads.create_zip(row)
    except ChangeResultError as exc:
        raise _http_error(exc) from exc
    return _download_response(download)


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
