import asyncio
import logging
from contextlib import ExitStack
from datetime import datetime, timezone
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.accounts.users import get_user_by_id
from crud.exports import pdf_reports
from crud.exports.records import ACTIVE_STATUSES
from schemas.exports.contracts import ExportStatus
from schemas.exports.pdf import PdfSource
from services.exports import downloads, pdf_artifacts, storage
from services.exports.history_cleanup import settle_withdrawal
from services.exports.pdf_requests import REPORT_ERRORS, source_error
from services.exports.pdf_renderers import report_service
from services.exports.worker import ExportWorker
from services.personal_tasks.pdf_reports import record_report_outcome
from services.resource import files
from services.resource.heavy_tasks import heavy_tasks
from utils.report.thumbnail_cache import ThumbnailCache


logger = logging.getLogger(f"uvicorn.error.{__name__}")
_get_owned_without_snapshot = partial(pdf_reports.get_owned, include_snapshot=False)


class ReportWithdrawn(Exception):
    """The accepted operation was ended by deletion."""


class PdfReportLifecycle(ExportWorker):
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        super().__init__(logger, "PDF 报告")
        self.sessions = sessions
        self._dispatch = asyncio.Lock()
        self.generating: dict[int, tuple[int, PdfSource, str]] = {}

    async def recover(self) -> None:
        async with self.sessions.begin() as db:
            await pdf_reports.requeue_interrupted(db, datetime.now(timezone.utc))
            scopes = await pdf_reports.pending_thumbnail_scopes(db)
        for scope in scopes:
            try:
                await asyncio.to_thread(pdf_artifacts.remove_interrupted_thumbnails, *scope)
            except OSError:
                logger.exception("清理中断的 PDF 缩略图失败 user_id=%s source=%s result_id=%s", *scope)
        await self.cleanup_once()

    async def process_next(self) -> bool:
        async with self._dispatch:
            async with self.sessions() as db:
                pending = await pdf_reports.next_pending(db, tuple(self.generating))
            if pending is None:
                return False
            export_id, user_id, source, result_id = pending
            self.generating[export_id] = user_id, source, result_id
        try:
            async with heavy_tasks.slot("raster", user_id) as slot:
                snapshot = await self._claim(export_id, user_id)
                if snapshot is None:
                    return True
                service = report_service(source)
                loop = asyncio.get_running_loop()

                def progress(percent: int, phase: str) -> None:
                    active = asyncio.run_coroutine_threadsafe(self._progress(export_id, percent, phase), loop).result()
                    if not active:
                        raise ReportWithdrawn

                def render() -> bytes:
                    pair = {"map_pair": partial(heavy_tasks.map_raster_pair, loop)} if source == "classification_change" else {}
                    return service.render_captured_report(
                        snapshot, progress, thumbnail_dir=pdf_artifacts.thumbnail_directory(user_id, source, result_id),
                        thumbnail_cache=ThumbnailCache(pdf_artifacts.shared_thumbnail_root(), user_id), **pair,
                    )

                with ExitStack() as staging:
                    try:
                        prepared = await slot.run_sync(staging.enter_context, pdf_artifacts.prepare(export_id, render, progress))
                    except ReportWithdrawn:
                        pass
                    except REPORT_ERRORS as exc:
                        await self._finish(export_id, user_id, "failed", reason=str(source_error(exc)))
                    except Exception:
                        logger.exception("PDF 报告生成失败 export_id=%s", export_id)
                        await self._finish(export_id, user_id, "failed", reason="PDF 报告生成失败，请重新导出。")
                    else:
                        await self._finish(export_id, user_id, "ready", prepared=prepared)
            return True
        finally:
            del self.generating[export_id]
            await settle_withdrawal(self.sessions, _get_owned_without_snapshot, export_id, user_id)

    async def _claim(self, export_id: int, user_id: int) -> dict | None:
        async with self.sessions.begin() as db:
            user = await get_user_by_id(db, user_id, lock=True)
            row = await pdf_reports.get_owned(db, user_id, export_id, lock=True)
            if row is None or row.status not in ACTIVE_STATUSES:
                return None
            now = datetime.now(timezone.utc)
            if user is None or not await pdf_reports.history_exists(db, user_id, row.source, row.result_id):
                row.status, row.phase, row.reason = "unavailable", "UNAVAILABLE", pdf_reports.SOURCE_DELETED
                row.updated_at, row.snapshot = now, None
                if user is not None:
                    await record_report_outcome(db, row, now)
                return None
            row.status, row.phase, row.progress, row.updated_at = "running", "PREPARING", 5, now
            assert row.snapshot is not None
            return row.snapshot

    async def _progress(self, export_id: int, progress: int, phase: str) -> bool:
        async with self.sessions.begin() as db:
            return await pdf_reports.update_stage(db, export_id, progress, phase, datetime.now(timezone.utc))

    async def _finish(
        self, export_id: int, user_id: int, status: ExportStatus, *, reason: str | None = None,
        prepared: storage.PreparedProduct | None = None,
    ) -> None:
        async with self.sessions.begin() as db:
            user = await get_user_by_id(db, user_id, lock=True)
            row = await pdf_reports.get_owned(db, user_id, export_id, lock=True, include_snapshot=False)
            if user is None or row is None or row.status != "running":
                return
            if not await pdf_reports.history_exists(db, user_id, row.source, row.result_id):
                status, reason = "unavailable", pdf_reports.SOURCE_DELETED
                row.snapshot = None
            if status == "ready":
                assert prepared is not None
                try:
                    prepared.publish()
                except OSError:
                    logger.exception("PDF 报告生成失败 export_id=%s", export_id)
                    status, reason = "failed", "PDF 报告生成失败，请重新导出。"
                else:
                    content, generated_at = prepared.content, prepared.generated_at
                    row.size_bytes, row.content_sha256 = content.size, content.sha256
                    row.content_mtime_ns = content.mtime_ns
                    row.progress, row.generated_at, row.expires_at = 100, generated_at, generated_at + storage.RETENTION
            now = datetime.now(timezone.utc)
            row.status, row.phase, row.reason, row.updated_at = status, status.upper(), reason, now
            await record_report_outcome(db, row, now)

    async def cleanup_once(self) -> None:
        downloads.pdf.prune_grants()
        async with self.sessions.begin() as db:
            await pdf_reports.expire_ready(db, datetime.now(timezone.utc))
            pending = await pdf_reports.needing_cleanup(db)
        cleaned = []
        removed_thumbnails = set()
        for row in pending:
            if row.id in self.generating or downloads.pdf.downloading(row.id):
                continue
            try:
                if row.cleanup_snapshot is not None:
                    await settle_withdrawal(self.sessions, _get_owned_without_snapshot, row.id, row.user_id)
                    await_product = row.cleanup_snapshot.get("product")
                    if await_product is not None and not await asyncio.to_thread(
                        storage.remove_snapshot, pdf_artifacts.directory(row.id), await_product,
                    ):
                        logger.info("PDF 报告文件待清理 export_id=%s", row.id)
                        continue
                    await_thumbnails = row.cleanup_snapshot.get("thumbnails")
                    scope = (row.user_id, row.source, row.result_id)
                    if await_thumbnails is not None and (scope in self.generating.values() or not await asyncio.to_thread(
                        files.remove_directory, pdf_artifacts.thumbnail_directory(*scope), await_thumbnails,
                    )):
                        continue
                else:
                    await asyncio.to_thread(storage.remove_directory, pdf_artifacts.directory(row.id))
                if row.cleanup_snapshot is None and row.reason == pdf_reports.SOURCE_DELETED:
                    scope = (row.user_id, row.source, row.result_id)
                    if scope in self.generating.values():
                        continue
                    if scope not in removed_thumbnails:
                        await asyncio.to_thread(storage.remove_directory, pdf_artifacts.thumbnail_directory(*scope))
                        removed_thumbnails.add(scope)
            except OSError:
                logger.exception("清理 PDF 报告文件失败 export_id=%s", row.id)
            else:
                cleaned.append((row.id, row.status, row.reason))
        async with self.sessions.begin() as db:
            if cleaned:
                await pdf_reports.record_cleaned(db, cleaned, datetime.now(timezone.utc))
            await pdf_reports.remove_orphan_records(db)
        for export_id, _, _ in cleaned:
            logger.info("PDF 报告文件已清理 export_id=%s", export_id)
