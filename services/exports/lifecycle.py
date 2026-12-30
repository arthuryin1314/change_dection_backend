import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.accounts.users import get_user_by_id
from crud.exports import records as exports
from models.exports import VectorExport
from schemas.exports.contracts import ExportFormat, ExportStatus
from services.exports import artifacts, downloads
from services.exports.sources import MISSING_RASTER, MissingSourceRaster, UnavailableSourceRaster, VectorSource
from services.personal_tasks.exports import record_export_outcome
from services.resource.heavy_tasks import heavy_tasks
from utils.content_hash import ContentHash


logger = logging.getLogger(f"uvicorn.error.{__name__}")
RETENTION = timedelta(hours=24)
_WORKER_POLL_SECONDS = 3
_CLEANUP_SECONDS = 60


class VectorExportLifecycle:
    """Run one durable queue and an independent cleanup loop in the Web lifespan."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions
        self.wake = asyncio.Event()
        self.generating: int | None = None

    async def recover(self) -> None:
        async with self.sessions.begin() as db:
            await exports.requeue_interrupted(db, datetime.now(timezone.utc))
        await self.cleanup_once()

    async def process_next(self) -> bool:
        async with self.sessions() as db:
            pending = await exports.next_pending(db)
        if pending is None:
            return False
        export_id, user_id = pending
        self.generating = export_id
        try:
            async with heavy_tasks.slot("cpu", user_id) as slot:
                claim = await self._claim(export_id, user_id)
                if claim is None:
                    return True
                source, file_format = claim
                try:
                    content = await slot.run_sync(artifacts.build, source, export_id, file_format)
                except MissingSourceRaster:
                    await self._finish(export_id, user_id, "failed", reason=MISSING_RASTER)
                except UnavailableSourceRaster as exc:
                    await self._finish(export_id, user_id, "failed", reason=str(exc))
                except Exception:
                    logger.exception("矢量导出失败 export_id=%s", export_id)
                    await self._finish(export_id, user_id, "failed", reason="矢量文件生成失败，请重新生成。")
                else:
                    await self._finish(export_id, user_id, "ready", content=content)
            return True
        finally:
            self.generating = None

    async def _claim(self, export_id: int, user_id: int) -> tuple[VectorSource, ExportFormat] | None:
        async with self.sessions.begin() as db:
            user = await get_user_by_id(db, user_id, lock=True)
            row = await exports.get_owned(db, user_id, export_id, lock=True)
            if row is None or row.status not in exports.ACTIVE_STATUSES:
                return None
            now = datetime.now(timezone.utc)
            if user is None:
                row.status, row.reason, row.updated_at = "unavailable", exports.SOURCE_DELETED, now
                return None
            try:
                source = await artifacts.get_source(db, user_id, row.source, row.result_id)
            except artifacts.ExportError:
                await self._set_outcome(db, row, "unavailable", now, reason=exports.SOURCE_DELETED)
                return None
            if source.fingerprint != row.source_key:
                await self._set_outcome(db, row, "unavailable", now, reason=artifacts.SOURCE_CHANGED)
                return None
            row.status, row.updated_at = "running", now
            return source, row.format

    async def _finish(
        self, export_id: int, user_id: int, status: ExportStatus, *,
        content: ContentHash | None = None, reason: str | None = None,
    ) -> None:
        async with self.sessions.begin() as db:
            user = await get_user_by_id(db, user_id, lock=True)
            row = await exports.get_owned(db, user_id, export_id, lock=True)
            if user is None or row is None or row.status != "running":
                return
            now = datetime.now(timezone.utc)
            if status == "ready":
                try:
                    source = await artifacts.get_source(db, user_id, row.source, row.result_id)
                except artifacts.ExportError:
                    await self._set_outcome(db, row, "unavailable", now, reason=exports.SOURCE_DELETED)
                    return
                if source.fingerprint != row.source_key:
                    await self._set_outcome(db, row, "unavailable", now, reason=artifacts.SOURCE_CHANGED)
                    return
            await self._set_outcome(db, row, status, now, content=content, reason=reason)

    async def _set_outcome(
        self, db: AsyncSession, row: VectorExport, status: ExportStatus, now: datetime, *,
        content: ContentHash | None = None, reason: str | None = None,
    ) -> None:
        row.status, row.updated_at, row.reason = status, now, reason
        if content is not None:
            row.size_bytes = content.size
            row.content_sha256 = content.sha256
            row.content_mtime_ns = content.mtime_ns
        row.expires_at = now + RETENTION if status == "ready" else None
        await record_export_outcome(db, row, now)

    async def cleanup_once(self) -> None:
        downloads.prune_grants()
        async with self.sessions.begin() as db:
            await exports.expire_ready(db, datetime.now(timezone.utc))
            pending = await exports.needing_cleanup(db)
        cleaned = []
        for export_id in pending:
            if self.generating == export_id or downloads.downloading(export_id):
                continue
            try:
                await asyncio.to_thread(artifacts.remove, export_id)
            except OSError as exc:
                logger.error("清理矢量导出文件失败 export_id=%s errno=%s", export_id, exc.errno)
            else:
                cleaned.append(export_id)
        async with self.sessions.begin() as db:
            if cleaned:
                await exports.record_cleaned(db, cleaned, datetime.now(timezone.utc))
            await exports.remove_orphan_records(db)
        for export_id in cleaned:
            logger.info("矢量导出文件已清理 export_id=%s", export_id)

    async def run_queue(self) -> None:
        while True:
            self.wake.clear()
            try:
                if await self.process_next():
                    continue
            except Exception:
                logger.exception("推进矢量导出队列失败")
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=_WORKER_POLL_SECONDS)
            except TimeoutError:
                pass

    async def run_cleanup(self) -> None:
        while True:
            await asyncio.sleep(_CLEANUP_SECONDS)
            try:
                await self.cleanup_once()
            except Exception:
                logger.exception("扫描到期矢量成果失败")
