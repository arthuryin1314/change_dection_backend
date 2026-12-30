from secrets import token_urlsafe
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from config.db_config import get_db
from models.users import User
from router.exports.browser import BROWSER_COOKIE, set_browser_session
from schemas.exports.contracts import VectorExportRequest
from services.exports import artifacts, downloads, requests
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api/exports", tags=["vector-exports"])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
ExportId = Annotated[int, Path(gt=0, lt=2**63)]
NO_STORE = {"Cache-Control": "no-store"}


def _http_error(exc: artifacts.ExportError) -> HTTPException:
    return HTTPException(exc.status, str(exc), headers=NO_STORE)


class _LeasedDownload(FileResponse):
    def __init__(self, file: downloads.DownloadFile):
        super().__init__(file.path, filename=file.filename, media_type=file.media_type, headers=NO_STORE)
        self.export_id = file.export_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            downloads.release(self.export_id)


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


@router.get("/{export_id}")
async def get_export(export_id: ExportId, db: Database, user: CurrentUser):
    try:
        item = await requests.detail(db, user.id, export_id)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    return api_response(200, "查询成功", item.model_dump(mode="json"), headers=NO_STORE)


@router.post("/{export_id}/download")
async def authorize_download(export_id: ExportId, db: Database, user: CurrentUser, request: Request):
    existing_session = request.cookies.get(BROWSER_COOKIE)
    browser_session = existing_session or token_urlsafe(32)
    claim = token_urlsafe(18)
    try:
        token = await downloads.issue(db, user, export_id, browser_session, claim)
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    path = f"/api/exports/{export_id}/download/file/{claim}"
    response = api_response(200, "可以下载", {"url": path}, headers=NO_STORE)
    secure = request.url.scheme == "https"
    if existing_session is None:
        set_browser_session(response, secure, browser_session)
    response.set_cookie("vector_download", token, max_age=downloads.GRANT_SECONDS, path=path,
                        httponly=True, samesite="strict", secure=secure)
    return response


@router.get("/{export_id}/download/file/{claim}", response_class=FileResponse)
async def download_file(export_id: ExportId, claim: str, db: Database, request: Request) -> FileResponse:
    try:
        file = await downloads.redeem(db, export_id, claim, request.cookies.get("vector_download"),
                                      request.cookies.get(BROWSER_COOKIE))
    except artifacts.ExportError as exc:
        raise _http_error(exc) from exc
    response = _LeasedDownload(file)
    response.delete_cookie("vector_download", path=request.url.path, httponly=True, samesite="strict",
                           secure=request.url.scheme == "https")
    return response
