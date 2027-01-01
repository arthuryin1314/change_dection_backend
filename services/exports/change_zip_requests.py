import asyncio
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from crud.change import results
from crud.exports import change_zip as records
from models.change_results import ChangeResult
from models.change_zip_exports import ChangeZipExport
from models.users import User
from schemas.exports.change_zip import ChangeZipItem
from services.change.artifact_access import needs_legacy_artifact_verification, verify_legacy_artifact_metadata
from services.change.downloads import zip_source, zip_source_key
from services.change.errors import ChangeResultError
from services.exports import change_zip_artifacts, storage
from services.exports.artifacts import ExportError
from services.exports.downloads import DownloadDelivery, DownloadFile
from services.exports.requests import lock_account
from services.personal_tasks.attempts import accept_task
from services.personal_tasks.change_zip import record_zip_outcome


SOURCE_CHANGED = "原分类对比成果已更新，请重新打包。"
PREPARING = "ZIP 正在准备，请稍后下载。"


async def get_result(db: AsyncSession, user_id: int, result_id: int) -> ChangeResult:
    row = await results.get_history_by_id(db, result_id, user_id)
    if row is None:
        raise ExportError(404, records.SOURCE_DELETED)
    return row


async def get_owned(db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False) -> ChangeZipExport:
    row = await records.get_owned(db, user_id, export_id, lock=lock)
    if row is None:
        raise ExportError(404, "ZIP 打包记录不存在或无权访问。")
    return row


def to_item(row: ChangeZipExport, now: datetime) -> ChangeZipItem:
    status, reason = row.status, row.reason
    if status == "ready":
        assert row.expires_at is not None
        if row.expires_at <= now:
            status, reason = "expired", records.EXPIRED_REASON
    return ChangeZipItem(id=row.id, result_id=str(row.result_id), status=status, progress=row.progress,
                         expires_at=row.expires_at, size_bytes=row.size_bytes, reason=reason)


async def current_item(row: ChangeZipExport, result: ChangeResult, now: datetime) -> ChangeZipItem:
    item = to_item(row, now)
    if item.status in (*records.ACTIVE_STATUSES, "ready") and row.source_key != zip_source_key(result):
        item.status, item.reason = "unavailable", SOURCE_CHANGED
    elif item.status == "ready" and not await asyncio.to_thread(
        storage.product_matches, change_zip_artifacts.product(row.id), row.size_bytes, row.content_mtime_ns,
    ):
        item.status, item.reason = "unavailable", change_zip_artifacts.MISSING_PRODUCT
    return item


async def detail(db: AsyncSession, user_id: int, export_id: int) -> ChangeZipItem:
    row = await get_owned(db, user_id, export_id)
    result = await get_result(db, user_id, row.result_id)
    return await current_item(row, result, datetime.now(timezone.utc))


async def task_item(db: AsyncSession, row: ChangeZipExport, now: datetime) -> ChangeZipItem:
    result = await results.get_history_by_id(db, row.result_id, row.user_id)
    if result is None:
        item = to_item(row, now)
        item.status, item.reason = "unavailable", records.SOURCE_DELETED
        return item
    return await current_item(row, result, now)


async def lookup(db: AsyncSession, user_id: int, result_id: int) -> ChangeZipItem | None:
    result = await get_result(db, user_id, result_id)
    row = await records.latest(db, user_id, result_id)
    return None if row is None else await current_item(row, result, datetime.now(timezone.utc))


async def submit(db: AsyncSession, user: User, result_id: int) -> tuple[ChangeZipItem, bool]:
    user_id, token_version = user.id, user.token_version
    while True:
        await lock_account(db, user_id, token_version)
        result = await get_result(db, user_id, result_id)
        now = datetime.now(timezone.utc)
        previous = await records.latest(db, user_id, result_id, lock=True)
        if previous is not None:
            current = await current_item(previous, result, now)
            if current.status in (*records.ACTIVE_STATUSES, "ready"):
                return current, False
        try:
            source = zip_source(result)
            if not needs_legacy_artifact_verification(result):
                await asyncio.to_thread(source.files, verify=False)
                break
            # Legacy verification releases its transaction while it validates raster provenance.
            await verify_legacy_artifact_metadata(db, result)
        except ChangeResultError as exc:
            raise ExportError(exc.status, str(exc), data=exc.data) from exc

    if previous is not None and previous.status in (*records.ACTIVE_STATUSES, "ready"):
        was_active = previous.status in records.ACTIVE_STATUSES
        previous.status, previous.reason, previous.updated_at = current.status, current.reason, now
        if was_active:
            await record_zip_outcome(db, previous, now)

    attempt = await accept_task(db, user_id=user_id, kind="change_zip", business_id=str(result_id), now=now)
    row = ChangeZipExport(user_id=user_id, task_id=attempt.task_id, result_id=result_id, source_key=zip_source_key(result),
                          status="queued", progress=0, created_at=now, updated_at=now)
    db.add(row)
    await db.flush()
    item = to_item(row, now)
    await db.commit()
    return item, True


async def _ready_file(db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False) -> DownloadFile:
    row = await get_owned(db, user_id, export_id, lock=lock)
    result = await get_result(db, user_id, row.result_id)
    item = await current_item(row, result, datetime.now(timezone.utc))
    if item.status != "ready":
        raise ExportError(410 if item.status == "expired" else 409, item.reason or PREPARING)
    assert row.content_sha256 is not None
    return DownloadFile(export_id, change_zip_artifacts.product(export_id), f"change-result-{row.result_id}.zip",
                        "application/zip", row.content_sha256)


async def _mark_corrupt(db: AsyncSession, user_id: int, export_id: int) -> None:
    row = await get_owned(db, user_id, export_id, lock=True)
    row.status, row.reason, row.updated_at = "unavailable", change_zip_artifacts.MISSING_PRODUCT, datetime.now(timezone.utc)


delivery = DownloadDelivery(_ready_file, _mark_corrupt, change_zip_artifacts.MISSING_PRODUCT)


async def download_existing(db: AsyncSession, user: User, result_id: int) -> DownloadFile:
    row = await records.latest(db, user.id, result_id)
    if row is None:
        raise ExportError(409, "请先在分类对比结果或历史记录中提交 ZIP 打包。")
    return await delivery.preview(db, user, row.id)
