import asyncio
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.exports import records as exports
from models.exports import VectorExport
from models.users import User
from schemas.exports.contracts import ExportItem, VectorExportRequest
from services.change.errors import ChangeResultError
from services.change.vector_export import ClassificationChangeVectorSource, verify_legacy_vector_source
from services.exports import artifacts
from services.exports.presentation import to_item
from services.personal_tasks.exports import accept_export_task, record_export_outcome


async def current_item(row: VectorExport, now: datetime) -> ExportItem:
    item = to_item(row, now)
    if item.status == "ready" and not await asyncio.to_thread(product_matches, row):
        item.status, item.reason = "unavailable", artifacts.MISSING_PRODUCT
    return item


def product_matches(row: VectorExport) -> bool:
    try:
        info = artifacts.product(row.id, row.format).stat()
        return info.st_size == row.size_bytes and info.st_mtime_ns == row.content_mtime_ns
    except OSError:
        return False


async def get_owned(db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False) -> VectorExport:
    row = await exports.get_owned(db, user_id, export_id, lock=lock)
    if row is None:
        raise artifacts.ExportError(404, "矢量导出记录不存在或无权访问。")
    return row


async def detail(db: AsyncSession, user_id: int, export_id: int) -> ExportItem:
    row = await get_owned(db, user_id, export_id)
    return await detail_from_record(db, row, datetime.now(timezone.utc))


async def detail_from_record(db: AsyncSession, row: VectorExport, now: datetime) -> ExportItem:
    item = await current_item(row, now)
    if item.status in (*exports.ACTIVE_STATUSES, "ready"):
        try:
            source = await artifacts.get_source(db, row.user_id, row.source, row.result_id)
        except artifacts.ExportError:
            item.status, item.reason = "unavailable", exports.SOURCE_DELETED
        else:
            if row.source_key != source.fingerprint:
                item.status, item.reason = "unavailable", artifacts.SOURCE_CHANGED
    return item


async def lock_account(db: AsyncSession, user_id: int, token_version: int) -> None:
    user = await get_user_by_id(db, user_id, lock=True, refresh=True)
    if user is None or user.token_version != token_version:
        raise artifacts.ExportError(401, "登录凭证已失效。")


async def lookup(db: AsyncSession, user_id: int, request: VectorExportRequest) -> ExportItem | None:
    source = await artifacts.get_source(db, user_id, request.source, request.result_id)
    row = await exports.latest(db, user_id, request)
    if row is None:
        return None
    item = await current_item(row, datetime.now(timezone.utc))
    if row.source_key != source.fingerprint and item.status in (*exports.ACTIVE_STATUSES, "ready"):
        item.status, item.reason = "unavailable", artifacts.SOURCE_CHANGED
    return item


async def submit(db: AsyncSession, user: User, request: VectorExportRequest) -> tuple[ExportItem, bool]:
    # History deletion, logout and account closure serialize against this transaction.
    user_id, token_version = user.id, user.token_version
    checked_legacy_map = False
    while True:
        await lock_account(db, user_id, token_version)
        source = await artifacts.get_source(db, user_id, request.source, request.result_id)
        now = datetime.now(timezone.utc)
        previous = await exports.latest(db, user_id, request, lock=True)
        if previous is not None:
            current = await current_item(previous, now)
            if current.status in (*exports.ACTIVE_STATUSES, "ready") and previous.source_key == source.fingerprint:
                return current, False
        artifacts.require_generation_available(source)
        if not isinstance(source, ClassificationChangeVectorSource) or not source.needs_legacy_verification or checked_legacy_map:
            break
        await db.rollback()
        try:
            await verify_legacy_vector_source(db, user_id, request.result_id)
        except ChangeResultError as exc:
            raise artifacts.ExportError(exc.status, str(exc), error_code=(exc.data or {}).get("error_code")) from exc
        checked_legacy_map = True
    if previous is not None:
        if previous.status in (*exports.ACTIVE_STATUSES, "ready"):
            was_active = previous.status in exports.ACTIVE_STATUSES
            if current.status in (*exports.ACTIVE_STATUSES, "ready"):
                current.status, current.reason = "unavailable", artifacts.SOURCE_CHANGED
            previous.status, previous.reason, previous.updated_at = current.status, current.reason, now
            if was_active:
                await record_export_outcome(db, previous, now)

    task_id = await accept_export_task(db, user_id=user_id, now=now)
    row = VectorExport(user_id=user_id, task_id=task_id, source=request.source, result_id=request.result_id,
                       format=request.format, status="queued", source_key=source.fingerprint, source_name=source.name,
                       created_at=now, updated_at=now)
    db.add(row)
    await db.flush()
    item = to_item(row, now)
    await db.commit()
    return item, True
