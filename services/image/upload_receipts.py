import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import partial
from hashlib import sha256
import json
import logging
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import keep_user_for_owned_write
from crud.image import records, upload_receipts as receipts
from crud.resource.cleanup import lock_asset_record, try_asset_record_lock
from models.images import Image, ImageUploadReceipt
from schemas.image.contracts import UploadSessionRequest
from schemas.image.resolution import Resolution
from schemas.image.upload_id import UploadId, parse_upload_id
from services.image import mutations, upload_sessions
from services.image.errors import (
    IMAGE_NOT_FOUND_MESSAGE, UPLOAD_NOT_FOUND_MESSAGE, UploadBusyError, WorkflowConflictError, WorkflowNotFoundError,
)
from services.resource.heavy_tasks import HeavyTaskSlot, heavy_tasks


logger = logging.getLogger(__name__)


def _id_conflict(upload_id: str) -> WorkflowConflictError:
    return WorkflowConflictError(
        "此上传编号已绑定其他资料，请使用原资料核对这次上传。",
        error_code="UPLOAD_ID_CONFLICT", upload_id=upload_id,
    )


def _snapshot(receipt: ImageUploadReceipt, status: str, parts: list[int] | None = None) -> dict:
    uploaded_parts = parts if parts is not None else []
    # Published parts already passed exact size validation, including the short final part.
    uploaded_bytes = receipt.file_size if status == "saved" else sum(
        min(receipt.chunk_size, receipt.file_size - index * receipt.chunk_size) for index in uploaded_parts
    )
    expires_at = None
    if status in ("uploading", "awaiting_confirmation", "paused", "processing"):
        expires_at = upload_sessions.session_expires_at(UploadId(receipt.storage_id))
    return {
        "upload_id": receipt.upload_id,
        "uploaded_chunks": uploaded_parts,
        "total_chunks": receipt.total_chunks,
        "uploaded_bytes": uploaded_bytes,
        "file_size": receipt.file_size,
        "expires_at": datetime.fromtimestamp(expires_at, timezone.utc) if expires_at is not None else None,
        "status": status,
        "purpose": receipt.purpose,
        "target_image_id": receipt.target_image_id,
        "result_image_id": receipt.result_image_id,
        "result_content_version": receipt.result_content_version,
    }


async def _terminal_snapshot(db: AsyncSession, receipt: ImageUploadReceipt) -> dict:
    storage_id = UploadId(receipt.storage_id)
    result = _snapshot(receipt, receipt.status)
    if receipt.status == "saved":
        await asyncio.to_thread(upload_sessions.discard_uploaded_chunks, storage_id)
        assert receipt.result_image_id is not None
        image = await records.get_image_by_id(db, receipt.result_image_id, receipt.user_id)
        if image is None:
            result["result_state"] = "deleted"
        else:
            result["result_state"] = "current" if image.content_version == receipt.result_content_version else "replaced"
    elif await try_asset_record_lock(db, storage_id):
        # Cancellation is committed only after inspecting the locked session for unresolved saves.
        await _discard_closed_storage(db, storage_id)
    return result


async def _discard_closed_storage(db: AsyncSession, storage_id: UploadId) -> None:
    if await _processing(db, storage_id):
        # A rolled-back write may still need its journal to clean up uncommitted assets.
        await asyncio.to_thread(upload_sessions.discard_uploaded_chunks, storage_id)
    else:
        await asyncio.to_thread(upload_sessions.discard_session, storage_id)


async def cleanup_expired_replacements(db: AsyncSession, storage_ids: list[UploadId]) -> None:
    for storage_id in storage_ids:
        try:
            if await try_asset_record_lock(db, storage_id):
                await _discard_closed_storage(db, storage_id)
        except Exception:
            logger.exception("过期替换上传等待后台清理 storage_id=%s", storage_id)


def _legacy_session(user_id: int, upload_id: UploadId) -> bool:
    meta = upload_sessions.find_session(upload_id)
    return meta is not None and not meta.get("has_receipt") and meta.get("user_id") == user_id


@dataclass(frozen=True)
class AccountClosureUploads:
    blocked_upload_ids: list[str]
    unresolved_ids: list[UploadId]
    storage_ids: list[UploadId]


async def inspect_account_closure(db: AsyncSession, user_id: int) -> AccountClosureUploads:
    owned_receipts = await receipts.list_for_owner(db, user_id)
    return await asyncio.to_thread(_inspect_account_closure, user_id, owned_receipts)


def _inspect_account_closure(user_id: int, owned_receipts: list[ImageUploadReceipt]) -> AccountClosureUploads:
    journals = dict(upload_sessions.account_sessions(user_id))
    unresolved = {upload_id for upload_id, meta in journals.items() if upload_sessions.ownership_unresolved(meta)}
    active = {upload_id for upload_id, meta in journals.items()
              if not meta.get("has_receipt") and _active_session(upload_id, meta)}
    storage_ids = set(journals)
    for receipt in owned_receipts:
        storage_id = UploadId(receipt.storage_id)
        if upload_sessions.session_dir(storage_id).exists():
            storage_ids.add(storage_id)
        meta = journals.get(storage_id)
        if receipt.status == "open" and not _unbound_replacement(receipt, journals) and _active_session(storage_id, meta):
            active.add(UploadId(receipt.upload_id))
    return AccountClosureUploads(sorted(active), sorted(unresolved), sorted(storage_ids))


def _active_session(storage_id: UploadId, meta: dict | None) -> bool:
    if meta is not None and meta.get("status") != "uploading":
        return False
    return (upload_sessions.has_completion_lock(storage_id)
            or (meta is not None and not upload_sessions.session_expired(storage_id)))


async def resolve_receipt(db: AsyncSession, user_id: int, upload_id: UploadId) -> ImageUploadReceipt | None:
    """A missing result denotes a matching legacy session. Internal storage IDs are never public."""
    if _legacy_session(user_id, upload_id):
        return None
    return await require_receipt(db, user_id, upload_id)


async def find_receipt(db: AsyncSession, user_id: int, upload_id: UploadId) -> ImageUploadReceipt | None:
    if _legacy_session(user_id, upload_id):
        return None
    return await receipts.get_receipt(db, user_id, upload_id)


async def require_receipt(db: AsyncSession, user_id: int, upload_id: UploadId) -> ImageUploadReceipt:
    receipt = await receipts.get_receipt(db, user_id, upload_id)
    if receipt is None:
        raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE)
    return receipt


async def begin_legacy(db: AsyncSession, user_id: int, payload: UploadSessionRequest) -> dict:
    if not await keep_user_for_owned_write(db, user_id):
        raise WorkflowNotFoundError("未找到当前账号，请重新登录")
    return await HeavyTaskSlot.complete(asyncio.to_thread(
        upload_sessions.begin_upload_session, user_id,
        file_name=payload.file_name, file_size=payload.file_size, chunk_size=payload.chunk_size,
        total_chunks=payload.total_chunks, file_hash=payload.file_hash,
    ))


async def begin(db: AsyncSession, user_id: int, upload_id: UploadId, payload: UploadSessionRequest) -> dict:
    upload_sessions.validate_chunk_layout(payload.file_size, payload.chunk_size, payload.total_chunks)
    if _legacy_session(user_id, upload_id):
        raise _id_conflict(upload_id)
    binding = {
        "file_name": Path(payload.file_name).name,
        "file_hash": payload.file_hash.lower(),
        "hash_algorithm": payload.hash_algorithm,
        "file_size": payload.file_size,
        "chunk_size": payload.chunk_size,
        "total_chunks": payload.total_chunks,
        "purpose": payload.purpose,
        "target_image_id": payload.target_image_id,
    }
    receipt = await receipts.get_receipt(db, user_id, upload_id)
    if receipt is None or (payload.target_image_id is not None and receipt.status == "open"):
        if not await keep_user_for_owned_write(db, user_id):
            raise WorkflowNotFoundError("未找到当前账号，请重新登录")
        if payload.target_image_id is not None:
            image = await records.get_image_by_id(db, payload.target_image_id, user_id, lock=True)
            receipt = await receipts.get_receipt(db, user_id, upload_id)
            if receipt is not None:
                if any(getattr(receipt, field) != value for field, value in binding.items()):
                    raise _id_conflict(upload_id)
                snapshot = await inspect(db, receipt)
                if snapshot["status"] not in ("uploading", "awaiting_confirmation", "paused"):
                    return snapshot
                meta = upload_sessions.find_session(UploadId(receipt.storage_id))
                if meta is None or meta.get("target_image_version") != payload.target_image_version:
                    raise _id_conflict(upload_id)
            if image is None:
                raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE)
            await mutations.require_unreferenced_version(db, image, payload.target_image_version)
            if receipt is not None:
                return snapshot
    if receipt is None:
        storage_id = UploadId(uuid4().hex)
        receipt = await receipts.insert_receipt(db, user_id, upload_id, storage_id, binding)
        if receipt is not None:
            upload_sessions.initialize_session(storage_id, {
                **binding, "user_id": user_id, "has_receipt": True, "target_image_version": payload.target_image_version,
            })
            await db.commit()
            return _snapshot(receipt, "uploading")
        receipt = await require_receipt(db, user_id, upload_id)
    if any(getattr(receipt, field) != value for field, value in binding.items()):
        raise _id_conflict(upload_id)
    return await inspect(db, receipt)


async def inspect(db: AsyncSession, receipt: ImageUploadReceipt) -> dict:
    if receipt.status != "open":
        return await _terminal_snapshot(db, receipt)
    storage_id = UploadId(receipt.storage_id)
    if await _processing(db, storage_id):
        return await _refresh_snapshot(db, receipt, "processing", upload_sessions.uploaded_chunks(storage_id))
    if upload_sessions.session_expired(storage_id) or _unbound_replacement(receipt):
        # Do not declare expiry while a concurrent receiver can still confirm its part.
        if await try_asset_record_lock(db, storage_id) and (
            upload_sessions.session_expired(storage_id) or _unbound_replacement(receipt)
        ):
            return await _refresh_snapshot(db, receipt, "expired")
        if upload_sessions.has_completion_lock(storage_id):
            return await _refresh_snapshot(db, receipt, "processing", upload_sessions.uploaded_chunks(storage_id))
    parts = upload_sessions.uploaded_chunks(storage_id)
    return await _refresh_snapshot(db, receipt, _transfer_status(storage_id, parts, receipt.total_chunks), parts)


async def inspect_owned(db: AsyncSession, user_id: int, upload_id: UploadId) -> dict:
    receipt = await resolve_receipt(db, user_id, upload_id)
    if receipt is None:
        return await _legacy_snapshot(db, user_id, upload_id)
    return await inspect(db, receipt)


async def _legacy_snapshot(db: AsyncSession, user_id: int, upload_id: UploadId) -> dict:
    if await _processing(db, upload_id):
        status = "processing"
    else:
        status = None
    meta = upload_sessions.load_session(upload_id)
    if meta.get("has_receipt") or meta.get("user_id") != user_id:
        raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE)
    parts = upload_sessions.uploaded_chunks(upload_id)
    if status is None:
        if meta.get("status") == "completed":
            status = "saved"
        elif upload_sessions.session_expired(upload_id):
            status = "expired"
        else:
            status = _transfer_status(upload_id, parts, meta["total_chunks"])
    return {"upload_id": upload_id, "uploaded_chunks": parts, "total_chunks": meta["total_chunks"], "status": status}


def _transfer_status(storage_id: UploadId, parts: list[int], total_chunks: int) -> str:
    if upload_sessions.session_paused(storage_id):
        return "paused"
    return "awaiting_confirmation" if upload_sessions.chunks_are_complete(parts, total_chunks) else "uploading"


def _recovery_needed(storage_id: UploadId) -> bool:
    if upload_sessions.has_completion_lock(storage_id):
        return True
    meta = upload_sessions.find_session(storage_id)
    return meta is not None and upload_sessions.session_has_pending_assets(meta)


async def _processing(db: AsyncSession, storage_id: UploadId) -> bool:
    if not _recovery_needed(storage_id):
        return False
    if not await try_asset_record_lock(db, storage_id):
        return True
    # An inactive lock may be left by a stopped process or by lost commit confirmation.
    await upload_sessions.recover_upload_session(db, storage_id)
    return _recovery_needed(storage_id)


async def _refresh_snapshot(
    db: AsyncSession, receipt: ImageUploadReceipt, status: str, parts: list[int] | None = None,
) -> dict:
    # A save may commit and clear temporary files between reading the receipt and looking at disk.
    latest = await require_receipt(db, receipt.user_id, UploadId(receipt.upload_id))
    return _snapshot(latest, status, parts) if latest.status == "open" else await _terminal_snapshot(db, latest)


async def control(
    db: AsyncSession, user_id: int, upload_id: UploadId, action: Literal["pause", "resume", "cancel"],
) -> dict:
    if not await keep_user_for_owned_write(db, user_id):
        raise WorkflowNotFoundError("未找到当前账号，请重新登录")
    receipt = await resolve_receipt(db, user_id, upload_id)
    if receipt is None:
        if not await try_asset_record_lock(db, upload_id):
            raise UploadBusyError(upload_id)
        snapshot = await _legacy_snapshot(db, user_id, upload_id)
        status = snapshot["status"]
        if action == "cancel" and status in ("uploading", "awaiting_confirmation", "paused", "expired"):
            await HeavyTaskSlot.complete(asyncio.to_thread(upload_sessions.cancel_legacy_session, upload_id))
            snapshot.update(uploaded_chunks=[], status="expired" if status == "expired" else "cancelled")
        elif action != "cancel" and status in ("uploading", "awaiting_confirmation", "paused"):
            upload_sessions.set_session_paused(upload_id, action == "pause")
            snapshot["status"] = _transfer_status(upload_id, snapshot["uploaded_chunks"], snapshot["total_chunks"])
        return snapshot
    if receipt.status != "open":
        return await _terminal_snapshot(db, receipt)
    storage_id = UploadId(receipt.storage_id)
    if not await try_asset_record_lock(db, storage_id):
        current = await inspect(db, receipt)
        if current["status"] in ("processing", "saved", "cancelled"):
            return current
        await lock_asset_record(db, storage_id)
    receipt = await require_receipt(db, user_id, upload_id)
    current = await inspect(db, receipt)
    status = current["status"]
    active = status in ("uploading", "awaiting_confirmation", "paused")
    if action == "cancel" and (active or status == "expired"):
        await receipts.close_open_receipt(db, user_id, upload_id, "expired" if status == "expired" else "cancelled")
        receipt = await require_receipt(db, user_id, upload_id)
        await db.commit()
        return await _terminal_snapshot(db, receipt)
    if action != "cancel" and active:
        upload_sessions.set_session_paused(storage_id, action == "pause")
        parts = current["uploaded_chunks"]
        updated = _transfer_status(storage_id, parts, receipt.total_chunks)
        if receipt.target_image_id is not None:
            return await _refresh_snapshot(db, receipt, updated, parts)
        return _snapshot(receipt, updated, parts)
    return current


async def receive_chunk(
    db: AsyncSession, user_id: int, raw_upload_id: str, chunk_index: int,
    chunk: AbstractAsyncContextManager[BinaryIO], task_id: UUID | None,
) -> dict:
    await db.rollback()
    # The ASGI receive channel carries both the body and disconnect. Leave it unread while queued.
    async with heavy_tasks.slot("upload", user_id, task_id) as slot:
        async with chunk as source:
            upload_id = parse_upload_id(raw_upload_id)
            receipt = await resolve_receipt(db, user_id, upload_id)
            if not await keep_user_for_owned_write(db, user_id):
                raise WorkflowNotFoundError("未找到当前账号，请重新登录")
            storage_id = UploadId(receipt.storage_id) if receipt is not None else upload_id
            if not await try_asset_record_lock(db, storage_id):
                if upload_sessions.has_completion_lock(storage_id):
                    raise UploadBusyError(upload_id)
                await lock_asset_record(db, storage_id)
            if receipt is None:
                require_legacy_open(upload_id)
                return await slot.run_sync(upload_sessions.save_upload_chunk, user_id, upload_id, chunk_index, source)
            receipt = await require_receipt(db, user_id, upload_id)
            await ensure_open(db, receipt)
            written = await slot.run_sync(
                upload_sessions.save_upload_chunk, user_id, storage_id, chunk_index, source, public_upload_id=upload_id,
            )
            parts = written["uploaded_chunks"]
            status = _transfer_status(storage_id, parts, receipt.total_chunks)
            if receipt.target_image_id is not None:
                # A concurrent deletion or replacement can retire the receipt during a staged write.
                return await _refresh_snapshot(db, receipt, status, parts)
            return _snapshot(receipt, status, parts)


def require_legacy_open(upload_id: UploadId) -> None:
    status = ("expired" if upload_sessions.session_expired(upload_id) else
              "paused" if upload_sessions.session_paused(upload_id) else None)
    if status is not None:
        message = ("这次上传已结束，请先核对上传结果。" if status == "expired" else
                   "这次上传已暂停，请手动继续后再上传或保存。")
        raise WorkflowConflictError(message, error_code="UPLOAD_NOT_OPEN", upload_id=upload_id, status=status)


async def ensure_open(db: AsyncSession, receipt: ImageUploadReceipt) -> None:
    # The caller holds the storage lock and reloaded the receipt after taking it.
    status = receipt.status
    if status == "open":
        storage_id = UploadId(receipt.storage_id)
        if await _processing(db, storage_id):
            raise UploadBusyError(receipt.upload_id)
        if upload_sessions.session_expired(storage_id) or _unbound_replacement(receipt):
            status = "expired"
        elif upload_sessions.session_paused(storage_id):
            raise WorkflowConflictError(
                "这次上传已暂停，请手动继续后再上传或保存。",
                error_code="UPLOAD_NOT_OPEN", upload_id=receipt.upload_id, status="paused",
            )
        else:
            return
    raise WorkflowConflictError(
        "这次上传已结束，请先核对上传结果。",
        error_code="UPLOAD_NOT_OPEN", upload_id=receipt.upload_id, status=status,
    )


def _unbound_replacement(receipt: ImageUploadReceipt, journals: dict[UploadId, dict] | None = None) -> bool:
    if receipt.purpose != "replace":
        return False
    storage_id = UploadId(receipt.storage_id)
    meta = journals.get(storage_id) if journals is not None else upload_sessions.find_session(storage_id)
    return meta is None or not meta.get("target_image_version")


@dataclass(frozen=True)
class SaveBinding:
    upload_id: UploadId
    storage_id: UploadId
    fingerprint: Callable[[date | None], str]


def bind_save(
    receipt: ImageUploadReceipt, target_image_id: int | None, image_name: str | None, resolution: Resolution | None,
    satellite: str | None, image_type: str | None, region_code: str | None, region_version: str | None,
) -> SaveBinding:
    if receipt.target_image_id != target_image_id:
        raise _id_conflict(receipt.upload_id)
    return SaveBinding(
        UploadId(receipt.upload_id), UploadId(receipt.storage_id),
        partial(_save_fingerprint, image_name, resolution, satellite, image_type, region_code, region_version),
    )


def _save_fingerprint(
    image_name: str | None, resolution: Resolution | None,
    satellite: str | None, image_type: str | None, region_code: str | None, region_version: str | None,
    capture_date: date | None,
) -> str:
    fields = (
        image_name,
        [_canonical_decimal(format(value, "f")) for value in resolution] if resolution is not None else None,
        capture_date.isoformat() if capture_date is not None else None,
        satellite, image_type, region_code, region_version,
    )
    return sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()


def _canonical_decimal(value: str) -> str:
    return value.rstrip("0").rstrip(".") if "." in value else value


async def lock_for_save(db: AsyncSession, user_id: int, binding: SaveBinding) -> ImageUploadReceipt:
    if not await keep_user_for_owned_write(db, user_id):
        raise WorkflowNotFoundError("未找到当前账号，请重新登录")
    if not await try_asset_record_lock(db, binding.storage_id):
        raise UploadBusyError(binding.upload_id)
    receipt = await require_receipt(db, user_id, binding.upload_id)
    if receipt.status != "saved":
        await ensure_open(db, receipt)
    return receipt


async def saved_image(
    db: AsyncSession, receipt: ImageUploadReceipt, fingerprint: str,
) -> Image:
    if receipt.save_fingerprint != fingerprint:
        raise _id_conflict(receipt.upload_id)
    assert receipt.result_image_id is not None
    image = await records.get_image_by_id(db, receipt.result_image_id, receipt.user_id)
    if image is None or image.content_version != receipt.result_content_version:
        raise WorkflowConflictError(
            "这次上传已经保存，原影像版本已变更或删除。仍可核对原保存回执。",
            error_code="UPLOAD_RESULT_CHANGED", upload_id=receipt.upload_id,
        )
    return image


def mark_saved(receipt: ImageUploadReceipt, image: Image, fingerprint: str) -> None:
    receipt.status = "saved"
    receipt.result_image_id = image.id
    receipt.result_content_version = image.content_version
    receipt.save_fingerprint = fingerprint
