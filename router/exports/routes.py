from datetime import datetime, timezone
from secrets import token_urlsafe
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from models.users import User
from router.exports.responses import LeasedDownload as _LeasedDownload, NO_STORE, export_http_error as _http_error
from schemas.exports.change_zip import ChangeZipRequest
from schemas.exports.contracts import VectorExportRequest
from schemas.exports.pdf import PdfReportRequest, SubmitPdfReport
from services.exports import artifacts, change_zip_requests, downloads, pdf_requests, requests
from utils.security.browser_session import BROWSER_COOKIE
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api/exports", tags=["exports"])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
ExportId = Annotated[int, Path(gt=0, lt=2**63)]


@router.post("/vector")
async def submit_vector(payload: VectorExportRequest, db: Database, user: CurrentUser, request: Request):
    try:
        item, created = await requests.submit(db, user, payload)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    if created:
        request.app.state.vector_exports.wake.set()
    return api_response(202 if created else 200, "矢量导出已受理", {**item.model_dump(mode="json"), "created": created},
                        headers=NO_STORE)


@router.get("/vector")
async def find_vector(payload: Annotated[VectorExportRequest, Query()], db: Database, user: CurrentUser):
    try:
        item = await requests.lookup(db, user.id, payload)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", None if item is None else item.model_dump(mode="json"), headers=NO_STORE)


@router.post("/change-zip")
async def submit_change_zip(payload: ChangeZipRequest, db: Database, user: CurrentUser, request: Request):
    try:
        item, created = await change_zip_requests.submit(db, user, int(payload.result_id))
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    if created:
        request.app.state.change_zip.wake.set()
    return api_response(202 if created else 200, "ZIP 打包已受理", {**item.model_dump(mode="json"), "created": created},
                        headers=NO_STORE)


@router.get("/change-zip")
async def find_change_zip(payload: Annotated[ChangeZipRequest, Query()], db: Database, user: CurrentUser):
    try:
        item = await change_zip_requests.lookup(db, user.id, int(payload.result_id))
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", None if item is None else item.model_dump(mode="json"), headers=NO_STORE)


@router.get("/change-zip/{export_id}")
async def get_change_zip(export_id: ExportId, db: Database, user: CurrentUser):
    try:
        item = await change_zip_requests.detail(db, user.id, export_id)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", item.model_dump(mode="json"), headers=NO_STORE)


@router.post("/change-zip/{export_id}/download")
async def authorize_change_zip(export_id: ExportId, db: Database, user: CurrentUser, request: Request):
    return await _authorize_file(export_id, db, user, request, change_zip_requests.delivery, "change_zip_download",
                                 "/api/exports/change-zip")


@router.get("/change-zip/{export_id}/download/file/{claim}", response_class=FileResponse)
async def change_zip_download_file(export_id: ExportId, claim: str, db: Database, request: Request) -> FileResponse:
    return await _download_file(export_id, claim, db, request, change_zip_requests.delivery, "change_zip_download")


@router.post("/pdf")
async def submit_pdf(payload: SubmitPdfReport, db: Database, user: CurrentUser, request: Request):
    try:
        item, created = await pdf_requests.submit(db, user, payload)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    if created:
        request.app.state.pdf_reports.wake.set()
    message = "PDF 报告已受理" if created else "已找到 PDF 报告"
    return api_response(202 if created else 200, message, {**item.model_dump(mode="json"), "created": created},
                        headers=NO_STORE)


@router.get("/pdf")
async def find_pdf(payload: Annotated[PdfReportRequest, Query()], db: Database, user: CurrentUser):
    try:
        item = await pdf_requests.lookup(db, user.id, payload)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", None if item is None else item.model_dump(mode="json"), headers=NO_STORE)


@router.get("/pdf/versions")
async def list_pdf_versions(payload: Annotated[PdfReportRequest, Query()], db: Database, user: CurrentUser):
    try:
        items = await pdf_requests.list_versions(db, user.id, payload)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", [item.model_dump(mode="json") for item in items], headers=NO_STORE)


@router.get("/pdf/{export_id}")
async def get_pdf(export_id: ExportId, db: Database, user: CurrentUser):
    try:
        row = await pdf_requests.get_owned(db, user.id, export_id)
        item = await pdf_requests.detail_from_record(db, row, datetime.now(timezone.utc))
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", item.model_dump(mode="json"), headers=NO_STORE)


@router.get("/pdf/{export_id}/preview", response_class=FileResponse)
async def preview_pdf(export_id: ExportId, db: Database, user: CurrentUser) -> FileResponse:
    try:
        file = await downloads.pdf.preview(db, user, export_id)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return _LeasedDownload(file, downloads.pdf, disposition="inline")


@router.post("/pdf/{export_id}/download")
async def authorize_pdf_download(export_id: ExportId, db: Database, user: CurrentUser, request: Request):
    return await _authorize_file(export_id, db, user, request, downloads.pdf, "pdf_download", "/api/exports/pdf")


@router.get("/pdf/{export_id}/download/file/{claim}", response_class=FileResponse)
async def pdf_download_file(export_id: ExportId, claim: str, db: Database, request: Request) -> FileResponse:
    return await _download_file(export_id, claim, db, request, downloads.pdf, "pdf_download")


@router.get("/{export_id}")
async def get_export(export_id: ExportId, db: Database, user: CurrentUser):
    try:
        item = await requests.detail(db, user.id, export_id)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", item.model_dump(mode="json"), headers=NO_STORE)


@router.post("/{export_id}/download")
async def authorize_download(export_id: ExportId, db: Database, user: CurrentUser, request: Request):
    return await _authorize_file(export_id, db, user, request, downloads.vector, "vector_download", "/api/exports")


async def _authorize_file(
    export_id: int, db: AsyncSession, user: User, request: Request, delivery: downloads.DownloadDelivery,
    cookie: str, prefix: str,
):
    browser_session = request.cookies.get(BROWSER_COOKIE)
    claim = token_urlsafe(18)
    try:
        token = await delivery.issue(db, user, export_id, browser_session, claim)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    path = f"{prefix}/{export_id}/download/file/{claim}"
    response = api_response(200, "可以下载", {"url": path}, headers=NO_STORE)
    secure = request.url.scheme == "https"
    response.set_cookie(cookie, token, max_age=downloads.GRANT_SECONDS, path=path,
                        httponly=True, samesite="strict", secure=secure)
    return response


@router.get("/{export_id}/download/file/{claim}", response_class=FileResponse)
async def download_file(export_id: ExportId, claim: str, db: Database, request: Request) -> FileResponse:
    return await _download_file(export_id, claim, db, request, downloads.vector, "vector_download")


async def _download_file(
    export_id: int, claim: str, db: AsyncSession, request: Request, delivery: downloads.DownloadDelivery, cookie: str,
) -> FileResponse:
    try:
        file = await delivery.redeem(db, export_id, claim, request.cookies.get(cookie), request.cookies.get(BROWSER_COOKIE))
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    response = _LeasedDownload(file, delivery)
    response.delete_cookie(cookie, path=request.url.path, httponly=True, samesite="strict",
                           secure=request.url.scheme == "https")
    return response
