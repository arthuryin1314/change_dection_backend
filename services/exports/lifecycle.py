import asyncio
import logging
from contextlib import ExitStack
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.accounts.users import get_user_by_id
from crud.exports import records as exports
from models.exports import VectorExport
from schemas.exports.contracts import ExportFormat, ExportStatus
from services.exports import artifacts, downloads, storage
from services.exports.history_cleanup import settle_withdrawal
from services.exports.sources import MISSING_RASTER, MissingSourceRaster, UnavailableSourceRaster, VectorSource
from services.exports.storage import RETENTION
from services.exports.worker import ExportWorker
from services.personal_tasks.exports import record_export_outcome
from services.resource.heavy_tasks import heavy_tasks
from utils.content_hash import ContentHash


logger = logging.getLogger(f"uvicorn.error.{__name__}")


class VectorExportLifecycle(ExportWorker):
    """Run one durable queue and an independent cleanup loop in the Web lifespan."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        super().__init__(logger, "矢量导出")
        self.sessions = sessions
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
                loop = asyncio.get_running_loop()

                def export_active() -> bool:
                    return asyncio.run_coroutine_threadsafe(self._export_active(export_id, user_id), loop).result()

                with ExitStack() as staging:
                    try:
                        prepared = await slot.run_sync(staging.enter_context, artifacts.prepare(
                            source, export_id, file_format, active=export_active,
                        ))
                    except artifacts.VectorWithdrawn:
                        pass
                    except MissingSourceRaster:
                        await self._finish(export_id, user_id, "failed", reason=MISSING_RASTER)
                    except UnavailableSourceRaster as exc:
                        await self._finish(export_id, user_id, "failed", reason=str(exc))
                    except Exception:
                        logger.exception("矢量导出失败 export_id=%s", export_id)
                        await self._finish(export_id, user_id, "failed", reason="矢量文件生成失败，请重新生成。")
                    else:
                        await self._finish(export_id, user_id, "ready", prepared=prepared)
            return True
        finally:
            self.generating = None
            await settle_withdrawal(self.sessions, exports.get_owned, export_id, user_id)

    async def _export_active(self, export_id: int, user_id: int) -> bool:
        async with self.sessions() as db:
            row = await exports.get_owned(db, user_id, export_id)
            return row is not None and row.status == "running"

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
        prepared: storage.PreparedProduct | None = None, reason: str | None = None,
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
                assert prepared is not None
                try:
                    prepared.publish()
                except OSError:
                    logger.exception("矢量导出失败 export_id=%s", export_id)
                    status, reason = "failed", "矢量文件生成失败，请重新生成。"
            await self._set_outcome(db, row, status, now, content=prepared.content if status == "ready" and prepared else None,
                                    reason=reason)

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
        downloads.vector.prune_grants()
        async with self.sessions.begin() as db:
            await exports.expire_ready(db, datetime.now(timezone.utc))
            pending = await exports.needing_cleanup(db)
        cleaned = []
        for row in pending:
            export_id = row.id
            if self.generating == export_id or downloads.vector.downloading(export_id):
                continue
            try:
                if row.cleanup_snapshot is None:
                    await asyncio.to_thread(artifacts.remove, export_id)
                else:
                    await settle_withdrawal(self.sessions, exports.get_owned, export_id, row.user_id)
                    if not await asyncio.to_thread(storage.remove_snapshot, artifacts.directory(export_id),
                                                   row.cleanup_snapshot["product"]):
                        logger.info("矢量导出文件待清理 export_id=%s", export_id)
                        continue
            except OSError as exc:
                logger.error("清理矢量导出文件失败 export_id=%s errno=%s", export_id, exc.errno)
            else:
                cleaned.append((export_id, row.status, row.reason))
        async with self.sessions.begin() as db:
            if cleaned:
                await exports.record_cleaned(db, cleaned, datetime.now(timezone.utc))
            await exports.remove_orphan_records(db)
        for export_id, _, _ in cleaned:
            logger.info("矢量导出文件已清理 export_id=%s", export_id)
