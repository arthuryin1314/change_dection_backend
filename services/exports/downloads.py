import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from crud.exports import pdf_reports, records
from models.users import User
from schemas.exports.contracts import EXPORT_SOURCE_DELETED
from schemas.exports.pdf import PdfReportRequest
from services.exports import artifacts, pdf_artifacts, pdf_requests, requests
from services.resource.heavy_tasks import heavy_tasks
from utils.content_hash import FileIdentity, resolve_stable_content_sha256


GRANT_SECONDS = 60
_UNAUTHORIZED = "下载授权无效或已失效，请返回页面重新下载。"


@dataclass(frozen=True)
class DownloadGrant:
    export_id: int
    user_id: int
    token_version: int
    browser_session: str | None
    claim: str
    expires_at: float
    identity: FileIdentity


@dataclass(frozen=True)
class DownloadFile:
    export_id: int
    path: Path
    filename: str
    media_type: str
    sha256: str


class ReadyFile(Protocol):
    async def __call__(
        self, db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False,
    ) -> DownloadFile: ...


class DownloadDelivery:
    """Authorize protected files and defer cleanup while they are being streamed."""

    def __init__(
        self,
        ready_file: ReadyFile,
        mark_corrupt: Callable[[AsyncSession, int, int], Awaitable[None]],
        missing_product: str,
    ):
        self._ready_file = ready_file
        self._mark_corrupt = mark_corrupt
        self._missing_product = missing_product
        self._grants: dict[str, DownloadGrant] = {}
        self._active_downloads: Counter[int] = Counter()

    def prune_grants(self) -> None:
        now = monotonic()
        for token in tuple(self._grants):
            if self._grants[token].expires_at <= now:
                del self._grants[token]

    async def _verify(
        self, db: AsyncSession, user_id: int, token_version: int, export_id: int,
    ) -> tuple[DownloadFile, FileIdentity]:
        file = await self._ready_file(db, user_id, export_id)
        await db.rollback()
        # Hash outside the database transaction. Metadata alone cannot detect a same-size edit.
        try:
            async with heavy_tasks.slot("disk", user_id) as slot:
                digest, identity = await slot.run_sync(resolve_stable_content_sha256, file.path)
        except OSError as exc:
            await requests.lock_account(db, user_id, token_version)
            await self._ready_file(db, user_id, export_id, lock=True)
            raise artifacts.ExportError(409, self._missing_product) from exc

        await requests.lock_account(db, user_id, token_version)
        current = await self._ready_file(db, user_id, export_id, lock=True)
        await self._check_identity(current, identity)
        if digest != current.sha256:
            await self._mark_corrupt(db, user_id, export_id)
            await db.commit()
            raise artifacts.ExportError(409, self._missing_product)
        return current, identity

    async def issue(
        self, db: AsyncSession, user: User, export_id: int, browser_session: str | None, claim: str,
    ) -> str:
        user_id, token_version = user.id, user.token_version
        _, identity = await self._verify(db, user_id, token_version, export_id)
        await db.rollback()
        self.prune_grants()
        token = token_urlsafe(32)
        self._grants[token] = DownloadGrant(export_id, user_id, token_version, browser_session, claim,
                                            monotonic() + GRANT_SECONDS, identity)
        return token

    async def _check_identity(self, file: DownloadFile, expected: FileIdentity) -> None:
        try:
            identity = await asyncio.to_thread(FileIdentity.from_path, file.path)
        except OSError as exc:
            raise artifacts.ExportError(409, self._missing_product) from exc
        if identity != expected:
            raise artifacts.ExportError(409, self._missing_product)

    async def _lease(self, db: AsyncSession, file: DownloadFile) -> DownloadFile:
        self._active_downloads[file.export_id] += 1
        try:
            await db.rollback()
        except BaseException:
            self.release(file.export_id)
            raise
        return file

    async def preview(self, db: AsyncSession, user: User, export_id: int) -> DownloadFile:
        file, _ = await self._verify(db, user.id, user.token_version, export_id)
        return await self._lease(db, file)

    async def redeem(
        self, db: AsyncSession, export_id: int, claim: str, token: str | None, browser_session: str | None,
    ) -> DownloadFile:
        if token is None:
            raise artifacts.ExportError(401, _UNAUTHORIZED)
        grant = self._grants.get(token)
        if (grant is None or grant.expires_at <= monotonic() or grant.export_id != export_id
                or grant.claim != claim or grant.browser_session != browser_session):
            raise artifacts.ExportError(401, _UNAUTHORIZED)
        # Claim before awaiting I/O so two requests cannot use the same grant.
        del self._grants[token]
        await requests.lock_account(db, grant.user_id, grant.token_version)
        file = await self._ready_file(db, grant.user_id, export_id, lock=True)
        await self._check_identity(file, grant.identity)
        return await self._lease(db, file)

    def downloading(self, export_id: int) -> bool:
        return self._active_downloads[export_id] > 0

    def active_export_ids(self) -> tuple[int, ...]:
        return tuple(self._active_downloads)

    def release(self, export_id: int) -> None:
        self._active_downloads[export_id] -= 1
        if not self._active_downloads[export_id]:
            del self._active_downloads[export_id]


async def _ready_vector(db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False) -> DownloadFile:
    row = await requests.get_owned(db, user_id, export_id, lock=lock)
    if row.reason == records.SOURCE_DELETED:
        raise artifacts.ExportError(404, records.SOURCE_DELETED, error_code=EXPORT_SOURCE_DELETED)
    item = await requests.current_item(row, datetime.now(timezone.utc))
    if item.status != "ready":
        raise artifacts.ExportError(409, item.reason or "矢量文件正在准备，请稍后下载。")
    try:
        source = await artifacts.get_source(db, user_id, row.source, row.result_id)
    except artifacts.ExportError as exc:
        raise artifacts.ExportError(404, records.SOURCE_DELETED, error_code=EXPORT_SOURCE_DELETED) from exc
    if source.fingerprint != row.source_key:
        raise artifacts.ExportError(409, artifacts.SOURCE_CHANGED)
    assert row.content_sha256 is not None
    return DownloadFile(
        export_id, artifacts.product(export_id, row.format),
        f"{row.source.replace('_', '-')}-{row.result_id}.{artifacts.extension(row.format)}",
        "application/geopackage+sqlite3" if row.format == "gpkg" else "application/zip",
        row.content_sha256,
    )


async def _corrupt_vector(db: AsyncSession, user_id: int, export_id: int) -> None:
    row = await requests.get_owned(db, user_id, export_id, lock=True)
    row.status, row.updated_at, row.reason = "unavailable", datetime.now(timezone.utc), artifacts.MISSING_PRODUCT


async def _ready_pdf(db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False) -> DownloadFile:
    row = await pdf_requests.get_owned(db, user_id, export_id, lock=lock, include_snapshot=False)
    if row.reason == pdf_reports.SOURCE_DELETED or not await pdf_reports.history_exists(
        db, user_id, row.source, row.result_id,
    ):
        raise artifacts.ExportError(404, pdf_reports.SOURCE_DELETED, error_code=EXPORT_SOURCE_DELETED)
    item = await pdf_requests.current_item(row, datetime.now(timezone.utc))
    if item.status != "ready":
        raise artifacts.ExportError(409, item.reason or "PDF 报告正在生成，请稍后查看。")
    assert row.content_sha256 is not None
    return DownloadFile(
        export_id, pdf_artifacts.product(export_id), f"{row.source}-{row.result_id}-{row.unit}-{export_id}.pdf",
        "application/pdf", row.content_sha256,
    )


async def _corrupt_pdf(db: AsyncSession, user_id: int, export_id: int) -> None:
    row = await pdf_requests.get_owned(db, user_id, export_id, lock=True, include_snapshot=False)
    row.status, row.phase, row.reason = "unavailable", "UNAVAILABLE", pdf_artifacts.MISSING_PRODUCT
    row.updated_at = datetime.now(timezone.utc)


vector = DownloadDelivery(_ready_vector, _corrupt_vector, artifacts.MISSING_PRODUCT)
pdf = DownloadDelivery(_ready_pdf, _corrupt_pdf, pdf_artifacts.MISSING_PRODUCT)


async def existing_pdf_preview(db: AsyncSession, user: User, request: PdfReportRequest) -> DownloadFile | None:
    if await pdf_reports.latest(db, user.id, request) is None:
        return None
    item = await pdf_requests.lookup(db, user.id, request)
    if item is None or item.status != "ready":
        now = datetime.now(timezone.utc)
        for row in await pdf_reports.list_versions(db, user.id, request, ready_at=now):
            if (await pdf_requests.current_item(row, now)).status == "ready":
                return await pdf.preview(db, user, row.id)
    return await pdf.preview(db, user, item.id) if item is not None else None
