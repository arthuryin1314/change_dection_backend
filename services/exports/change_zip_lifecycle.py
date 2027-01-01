import asyncio
import logging
from contextlib import ExitStack
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.accounts.users import get_user_by_id
from crud.change import results
from crud.exports import change_zip as records
from models.change_zip_exports import ChangeZipExport
from services.change.artifact_access import artifact_source_key, needs_legacy_artifact_verification, verify_legacy_artifact_metadata
from services.change.downloads import ChangeZipSource, matches_zip_source, zip_source
from services.change.errors import ChangeResultError
from services.exports import change_zip_artifacts, change_zip_requests, storage
from services.exports.history_cleanup import settle_withdrawal
from services.exports.worker import ExportWorker
from services.personal_tasks.change_zip import record_zip_outcome
from services.resource.heavy_tasks import heavy_tasks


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
        export_id, user_id, result_id = pending
        self.generating = export_id
        try:
            try:
                await self._verify_pending_legacy(export_id, user_id, result_id)
            except ChangeResultError as exc:
                await self._finish(export_id, user_id, reason=str(exc))
                return True
            async with heavy_tasks.slot("cpu", user_id) as slot:
                source = await self._claim(export_id, user_id)
                if source is None:
                    return True
                loop = asyncio.get_running_loop()

                def progress(percent: int) -> None:
                    active = asyncio.run_coroutine_threadsafe(self._progress(export_id, percent), loop).result()
                    if not active:
                        raise ZipWithdrawn

                with ExitStack() as staging:
                    try:
                        prepared = await slot.run_sync(staging.enter_context, change_zip_artifacts.prepare(export_id, source, progress))
                    except ZipWithdrawn:
                        pass
                    except ChangeResultError as exc:
                        await self._finish(export_id, user_id, reason=str(exc))
                    except Exception:
                        logger.exception("分类对比 ZIP 打包失败 export_id=%s", export_id)
                        await self._finish(export_id, user_id, reason="ZIP 打包失败，请重新打包。")
                    else:
                        await self._finish(export_id, user_id, prepared=prepared)
            return True
        finally:
            self.generating = None
            await settle_withdrawal(self.sessions, ChangeZipExport, export_id, user_id)

    async def _verify_pending_legacy(self, export_id: int, user_id: int, result_id: int) -> None:
        # E2 verification acquires its own raster slot. Complete it before taking a ZIP CPU permit.
        async with self.sessions() as db:
            result = await results.get_history_by_id(db, result_id, user_id)
            if result is not None and needs_legacy_artifact_verification(result):
                claimed = await self._claim(export_id, user_id, legacy_key=artifact_source_key(result))
                if claimed is not None:
                    await verify_legacy_artifact_metadata(db, result)

    async def _claim(self, export_id: int, user_id: int, *, legacy_key: str | None = None) -> ChangeZipSource | None:
        async with self.sessions.begin() as db:
            user = await get_user_by_id(db, user_id, lock=True)
            row = await records.get_owned(db, user_id, export_id, lock=True)
            if row is None or row.status not in records.ACTIVE_STATUSES:
                return None
            now = datetime.now(timezone.utc)
            result = await results.get_history_by_id(db, row.result_id, user_id) if user is not None else None
            if result is None or not matches_zip_source(result, row.source_key, allow_verified_predecessor=True):
                row.status, row.updated_at = "unavailable", now
                row.reason = records.SOURCE_DELETED if result is None else change_zip_requests.SOURCE_CHANGED
                if user is not None:
                    await record_zip_outcome(db, row, now)
                return None
            current_key = artifact_source_key(result)
            if legacy_key is not None and current_key != legacy_key:
                # Another E2 operation already verified this exact source. Claim it later for compression.
                return None
            try:
                source = zip_source(result)
            except ChangeResultError as exc:
                row.status, row.reason, row.updated_at = "failed", str(exc), now
                await record_zip_outcome(db, row, now)
                return None
            row.status, row.updated_at, row.source_key = "running", now, current_key
            return source

    async def _progress(self, export_id: int, progress: int) -> bool:
        async with self.sessions.begin() as db:
            return await records.update_progress(db, export_id, progress, datetime.now(timezone.utc))

    async def _finish(
        self, export_id: int, user_id: int, *, prepared: storage.PreparedProduct | None = None, reason: str | None = None,
    ) -> None:
        async with self.sessions.begin() as db:
            user = await get_user_by_id(db, user_id, lock=True)
            row = await records.get_owned(db, user_id, export_id, lock=True)
            if user is None or row is None or row.status != "running":
                return
            now = datetime.now(timezone.utc)
            result = await results.get_history_by_id(db, row.result_id, user_id)
            if result is None or not matches_zip_source(result, row.source_key):
                row.status = "unavailable"
                reason = records.SOURCE_DELETED if result is None else change_zip_requests.SOURCE_CHANGED
            elif prepared is None:
                row.status = "failed"
            else:
                try:
                    prepared.publish()
                except OSError:
                    logger.exception("分类对比 ZIP 打包失败 export_id=%s", export_id)
                    row.status, reason = "failed", "ZIP 打包失败，请重新打包。"
                else:
                    content, generated_at = prepared.content, prepared.generated_at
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
        for row in pending:
            export_id = row.id
            if self.generating == export_id or delivery.downloading(export_id):
                continue
            try:
                directory = change_zip_artifacts.product(export_id).parent
                if row.cleanup_snapshot is None:
                    await asyncio.to_thread(storage.remove_directory, directory)
                else:
                    await settle_withdrawal(self.sessions, ChangeZipExport, export_id, row.user_id)
                    if not await asyncio.to_thread(storage.remove_snapshot, directory, row.cleanup_snapshot["product"]):
                        logger.info("分类对比 ZIP 待清理 export_id=%s", export_id)
                        continue
            except OSError:
                logger.exception("清理分类对比 ZIP 失败 export_id=%s", export_id)
            else:
                cleaned.append((export_id, row.status, row.reason))
        async with self.sessions.begin() as db:
            if cleaned:
                await records.record_cleaned(db, cleaned, datetime.now(timezone.utc))
            await records.remove_orphans(db)
        for export_id, _, _ in cleaned:
            logger.info("分类对比 ZIP 已清理 export_id=%s", export_id)
