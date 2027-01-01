import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.accounts.users import get_user_by_id
from crud.change import results
from crud.exports import change_zip as records
from services.change.downloads import ChangeZipSource, zip_source, zip_source_key
from services.change.errors import ChangeResultError
from services.exports import change_zip_artifacts, change_zip_requests, storage
from services.exports.worker import ExportWorker
from services.personal_tasks.change_zip import record_zip_outcome
from services.resource.heavy_tasks import heavy_tasks
from utils.content_hash import ContentHash


logger = logging.getLogger(f"uvicorn.error.{__name__}")


class ZipWithdrawn(Exception):
    """The accepted operation was invalidated while writing its product."""


class ChangeZipLifecycle(ExportWorker):
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        super().__init__(logger, "分类对比 ZIP")
        self.sessions = sessions
        self.generating: int | None = None

    async def recover(self) -> None:
        async with self.sessions.begin() as db:
            await records.requeue_interrupted(db, datetime.now(timezone.utc))
        await self.cleanup_once()

    async def process_next(self) -> bool:
        async with self.sessions() as db:
            pending = await records.next_pending(db)
        if pending is None:
            return False
        export_id, user_id = pending
        self.generating = export_id
        try:
            async with heavy_tasks.slot("cpu", user_id) as slot:
                source = await self._claim(export_id, user_id)
                if source is None:
                    return True
                loop = asyncio.get_running_loop()

                def progress(percent: int) -> None:
                    active = asyncio.run_coroutine_threadsafe(self._progress(export_id, percent), loop).result()
                    if not active:
                        raise ZipWithdrawn

                try:
                    saved = await slot.run_sync(change_zip_artifacts.build, export_id, source, progress)
                except ZipWithdrawn:
                    pass
                except ChangeResultError as exc:
                    await self._finish(export_id, user_id, reason=str(exc))
                except Exception:
                    logger.exception("分类对比 ZIP 打包失败 export_id=%s", export_id)
                    await self._finish(export_id, user_id, reason="ZIP 打包失败，请重新打包。")
                else:
                    await self._finish(export_id, user_id, saved=saved)
            return True
        finally:
            self.generating = None

    async def _claim(self, export_id: int, user_id: int) -> ChangeZipSource | None:
        async with self.sessions.begin() as db:
            user = await get_user_by_id(db, user_id, lock=True)
            row = await records.get_owned(db, user_id, export_id, lock=True)
            if row is None or row.status not in records.ACTIVE_STATUSES:
                return None
            now = datetime.now(timezone.utc)
            result = await results.get_history_by_id(db, row.result_id, user_id) if user is not None else None
            if result is None or row.source_key != zip_source_key(result):
                row.status, row.updated_at = "unavailable", now
                row.reason = records.SOURCE_DELETED if result is None else change_zip_requests.SOURCE_CHANGED
                if user is not None:
                    await record_zip_outcome(db, row, now)
                return None
            try:
                source = zip_source(result)
            except ChangeResultError as exc:
                row.status, row.reason, row.updated_at = "failed", str(exc), now
                await record_zip_outcome(db, row, now)
                return None
            row.status, row.updated_at = "running", now
            return source

    async def _progress(self, export_id: int, progress: int) -> bool:
        async with self.sessions.begin() as db:
            return await records.update_progress(db, export_id, progress, datetime.now(timezone.utc))

    async def _finish(
        self, export_id: int, user_id: int, *, saved: tuple[ContentHash, datetime] | None = None, reason: str | None = None,
    ) -> None:
        async with self.sessions.begin() as db:
            user = await get_user_by_id(db, user_id, lock=True)
            row = await records.get_owned(db, user_id, export_id, lock=True)
            if user is None or row is None or row.status != "running":
                return
            now = datetime.now(timezone.utc)
            result = await results.get_history_by_id(db, row.result_id, user_id)
            if result is None or row.source_key != zip_source_key(result):
                row.status = "unavailable"
                reason = records.SOURCE_DELETED if result is None else change_zip_requests.SOURCE_CHANGED
            elif saved is None:
                row.status = "failed"
            else:
                content, generated_at = saved
                row.status, row.progress, row.expires_at = "ready", 100, generated_at + storage.RETENTION
                row.size_bytes, row.content_mtime_ns, row.content_sha256 = content.size, content.mtime_ns, content.sha256
            row.reason, row.updated_at = reason, now
            await record_zip_outcome(db, row, now)

    async def cleanup_once(self) -> None:
        delivery = change_zip_requests.delivery
        delivery.prune_grants()
        async with self.sessions.begin() as db:
            await records.expire_ready(db, datetime.now(timezone.utc))
            pending = await records.needing_cleanup(db)
        cleaned = []
        for export_id in pending:
            if self.generating == export_id or delivery.downloading(export_id):
                continue
            try:
                await asyncio.to_thread(storage.remove_directory, change_zip_artifacts.product(export_id).parent)
            except OSError:
                logger.exception("清理分类对比 ZIP 失败 export_id=%s", export_id)
            else:
                cleaned.append(export_id)
        async with self.sessions.begin() as db:
            if cleaned:
                await records.record_cleaned(db, cleaned, datetime.now(timezone.utc))
            await records.remove_orphans(db)
