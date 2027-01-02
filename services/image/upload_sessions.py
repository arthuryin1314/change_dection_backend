import asyncio
import json
import logging
import os
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import BinaryIO, cast
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.image import records as crud_images
from crud.image.upload_receipts import get_receipt_for_storage
from crud.resource.cleanup import try_asset_record_lock
from models.images import Image
from schemas.image.upload_id import UploadId, disk_upload_id
from services.image import storage
from services.image.errors import (
    UPLOAD_NOT_FOUND_MESSAGE,
    UploadBusyError, WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError, WorkflowRecordCorruptError,
)
from services.resource import cleanup
from services.resource.heavy_tasks import HeavyTaskSlot


TMP_UPLOAD_DIR = storage.UPLOAD_DIR / "tmp"
SESSION_META_FILE = "session.json"
CHUNKS_DIR_NAME = "chunks"
COMPLETE_LOCK_FILE = ".complete.lock"
PAUSE_FILE = ".paused"
UPLOAD_TTL_SECONDS = 24 * 60 * 60
TMP_CLEANUP_INTERVAL_SECONDS = 60 * 60
REPLACED_ASSET_FIELDS = ("old_tif_path", "old_layer_name")
_UNRESOLVED_COMMIT_STATUSES = {"prepared", "completing"}
_CHUNK_PART_SUFFIX = ".part"
# Serialize the part rename with completion-lock creation in the Web process.
_chunk_publish_lock = Lock()
_tmp_cleanup_task: asyncio.Task | None = None
logger = logging.getLogger(__name__)


def session_dir(upload_id: UploadId) -> Path:
    return TMP_UPLOAD_DIR / upload_id


def save_session(upload_id: UploadId, meta: dict) -> None:
    meta["updated_at"] = int(time.time())
    meta_file = session_dir(upload_id) / SESSION_META_FILE
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    temp_file = meta_file.with_name(f".{meta_file.name}.{uuid4().hex}.tmp")
    try:
        temp_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        temp_file.replace(meta_file)
    finally:
        temp_file.unlink(missing_ok=True)


def load_session(upload_id: UploadId) -> dict:
    meta_file = session_dir(upload_id) / SESSION_META_FILE
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE) from exc
    except OSError as exc:
        raise RuntimeError("无法读取上传会话") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkflowRecordCorruptError("上传会话损坏") from exc
    if not isinstance(meta, dict):
        raise WorkflowRecordCorruptError("上传会话损坏")
    return meta


def find_session(upload_id: UploadId) -> dict | None:
    try:
        return load_session(upload_id)
    except WorkflowNotFoundError:
        return None


def _chunk_path(chunks_dir: Path, index: int) -> Path:
    return chunks_dir / f"{index}{_CHUNK_PART_SUFFIX}"


def _list_uploaded_chunks(chunks_dir: Path) -> list[int]:
    if not chunks_dir.exists():
        return []
    return sorted(int(path.stem) for path in chunks_dir.glob(f"*{_CHUNK_PART_SUFFIX}") if path.stem.isdigit())


def uploaded_chunks(upload_id: UploadId) -> list[int]:
    return _list_uploaded_chunks(session_dir(upload_id) / CHUNKS_DIR_NAME)


def chunks_are_complete(parts: list[int], total_chunks: int) -> bool:
    return len(parts) == total_chunks and all(index == part for index, part in enumerate(parts))


def session_expires_at(upload_id: UploadId) -> float | None:
    try:
        updated = (session_dir(upload_id) / SESSION_META_FILE).stat().st_mtime
    except FileNotFoundError:
        return None
    return updated + UPLOAD_TTL_SECONDS


def session_expired(upload_id: UploadId) -> bool:
    expires_at = session_expires_at(upload_id)
    return expires_at is None or time.time() >= expires_at


def session_paused(upload_id: UploadId) -> bool:
    return (session_dir(upload_id) / PAUSE_FILE).exists()


def set_session_paused(upload_id: UploadId, paused: bool) -> None:
    # The journal timestamp determines the expiry. Pause and resume leave it intact.
    marker = session_dir(upload_id) / PAUSE_FILE
    if paused:
        marker.touch()
    else:
        marker.unlink(missing_ok=True)


def discard_uploaded_chunks(upload_id: UploadId) -> None:
    shutil.rmtree(session_dir(upload_id) / CHUNKS_DIR_NAME, ignore_errors=True)


def discard_session(upload_id: UploadId) -> None:
    shutil.rmtree(session_dir(upload_id), ignore_errors=True)


def cancel_legacy_session(upload_id: UploadId) -> None:
    directory = session_dir(upload_id)
    journal = directory / SESSION_META_FILE
    try:
        for path in directory.iterdir():
            if path == journal:
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        journal.unlink(missing_ok=True)
    except OSError as exc:
        raise WorkflowConflictError(
            "暂时无法清理这次上传的文件，请稍后再取消。",
            error_code="UPLOAD_CLEANUP_PENDING", upload_id=upload_id, retryable=True,
        ) from exc
    try:
        directory.rmdir()
    except OSError:
        logger.warning("旧上传已取消，空目录待定期清理 upload_id=%s", upload_id, exc_info=True)


def require_uploaded_chunks(
    upload_id: UploadId, total_chunks: int, *, public_upload_id: UploadId | None = None,
) -> list[Path]:
    chunks_dir = session_dir(upload_id) / CHUNKS_DIR_NAME
    parts = uploaded_chunks(upload_id)
    if not chunks_are_complete(parts, total_chunks):
        raise WorkflowInputError(
            "影像还没传完，请继续上传原文件", field="imageFile", upload_id=public_upload_id or upload_id,
        )
    return [_chunk_path(chunks_dir, index) for index in parts]


def _session_snapshot(upload_id: UploadId, meta: dict) -> dict:
    return {
        "upload_id": upload_id,
        "uploaded_chunks": uploaded_chunks(upload_id),
        "total_chunks": meta["total_chunks"],
    }


def begin_upload_session(
    user_id: int,
    *,
    file_name: str,
    file_size: int,
    chunk_size: int,
    total_chunks: int,
    file_hash: str,
) -> dict:
    TMP_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    validate_chunk_layout(file_size, chunk_size, total_chunks)

    expected = {
        "user_id": user_id,
        "file_hash": file_hash.lower(),
        "file_name": Path(file_name).name,
        "file_size": file_size,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
    }
    for upload_id in iter_upload_session_ids():
        meta_file = session_dir(upload_id) / SESSION_META_FILE
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not meta.get("has_receipt") and meta.get("status") == "uploading" and all(
            meta.get(key) == value for key, value in expected.items()
        ) and not session_expired(upload_id):
            return _session_snapshot(upload_id, meta)

    upload_id = UploadId(uuid4().hex)
    initialize_session(upload_id, expected)
    return _session_snapshot(upload_id, expected)


def validate_chunk_layout(file_size: int, chunk_size: int, total_chunks: int) -> None:
    if total_chunks != (file_size + chunk_size - 1) // chunk_size:
        raise WorkflowInputError("系统收到的文件大小与上传信息不符。请重新选择原影像上传。", field="totalChunks")


def initialize_session(upload_id: UploadId, metadata: dict) -> None:
    chunks_dir = session_dir(upload_id) / CHUNKS_DIR_NAME
    chunks_dir.mkdir(parents=True)
    save_session(upload_id, {**metadata, "status": "uploading", "created_at": int(time.time())})


def save_upload_chunk(
    user_id: int, upload_id: UploadId, chunk_index: int, chunk: BinaryIO, *, public_upload_id: UploadId | None = None,
) -> dict:
    meta = load_session(upload_id)
    if meta.get("user_id") != user_id:
        raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE)
    if chunk_index < 0 or chunk_index >= meta["total_chunks"]:
        raise WorkflowInputError("部分影像数据未能上传。请用原文件继续上传。", field="chunk_index")

    expected_size = min(
        meta["chunk_size"],
        meta["file_size"] - chunk_index * meta["chunk_size"],
    )
    directory = session_dir(upload_id)
    meta_file = directory / SESSION_META_FILE
    chunks_dir = directory / CHUNKS_DIR_NAME
    part_path = _chunk_path(chunks_dir, chunk_index)
    temp_path = chunks_dir / f".{chunk_index}.{uuid4().hex}.tmp"
    written = 0
    try:
        chunks_dir.mkdir(exist_ok=True)
        with temp_path.open("wb") as destination:
            while data := chunk.read(1024 * 1024):
                written += len(data)
                if written > expected_size:
                    break
                destination.write(data)
        if written != expected_size:
            raise WorkflowInputError("收到的影像内容不完整，请选择原文件继续上传", field="chunk")
        with _chunk_publish_lock:
            if has_completion_lock(upload_id):
                raise UploadBusyError(public_upload_id or upload_id)
            # Verify the session still exists and refresh its age without rewriting the journal.
            os.utime(meta_file, None)
            temp_path.replace(part_path)
    except FileNotFoundError as exc:
        if not meta_file.exists():
            raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE) from exc
        raise
    finally:
        temp_path.unlink(missing_ok=True)

    return _session_snapshot(upload_id, meta)


@contextmanager
def lock_upload_session(upload_id: UploadId, *, public_upload_id: UploadId | None = None):
    directory = session_dir(upload_id)
    if not directory.is_dir():
        raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE)
    lock_path = directory / COMPLETE_LOCK_FILE
    owner = uuid4().hex.encode("ascii")
    try:
        with _chunk_publish_lock:
            descriptor = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise UploadBusyError(public_upload_id or upload_id) from exc
    except FileNotFoundError as exc:
        raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE) from exc
    try:
        with os.fdopen(descriptor, "wb") as lock:
            lock.write(owner)
        yield
    finally:
        try:
            if lock_path.read_bytes() == owner:
                lock_path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


def session_has_pending_assets(meta: dict) -> bool:
    return meta.get("status") in _UNRESOLVED_COMMIT_STATUSES or any(
        meta.get(field) for field in REPLACED_ASSET_FIELDS
    )


def account_sessions(user_id: int) -> Iterator[tuple[UploadId, dict]]:
    for upload_id in iter_upload_session_ids():
        try:
            meta = load_session(upload_id)
        except WorkflowNotFoundError:
            continue
        except WorkflowRecordCorruptError:
            logger.warning("无法识别上传会话 upload_id=%s", upload_id, exc_info=True)
            continue
        if meta.get("user_id") == user_id:
            yield upload_id, meta


def ownership_unresolved(meta: dict) -> bool:
    return meta.get("status") in _UNRESOLVED_COMMIT_STATUSES and meta.get("ownership_verified") is not True


def unresolved_account_upload_ids(user_id: int) -> list[UploadId]:
    return [upload_id for upload_id, meta in account_sessions(user_id) if ownership_unresolved(meta)]


def remove_account_session(upload_id: UploadId, user_id: int) -> bool:
    try:
        meta = find_session(upload_id)
    except WorkflowRecordCorruptError:
        # A durable upload receipt established ownership when the cleanup was prepared.
        meta = None
    if meta is not None and meta.get("user_id") != user_id:
        return True
    if meta is not None and session_has_pending_assets(meta):
        return False
    discard_session(upload_id)
    return not session_dir(upload_id).exists()


async def save_prepared_assets(upload_id: UploadId, meta: dict) -> None:
    paths = [path for field in ("old_tif_path", "tif_path") if (path := meta.get(field))]
    meta["asset_identities"] = await asyncio.to_thread(cleanup.capture_image_assets, paths)
    save_session(upload_id, meta)


async def reconcile_upload_result(
    db: AsyncSession, user_id: int, upload_id: UploadId, meta: dict, operation: str,
) -> Image | None:
    status = meta.get("status")
    if status not in {*_UNRESOLVED_COMMIT_STATUSES, "completed"}:
        return None
    if meta.get("operation") != operation:
        raise WorkflowConflictError(
            "此次上传已用于其他操作。请先核对影像列表，如需另存一份，再重新选择文件上传。",
            actions=["check_upload"],
        )
    image_id = meta.get("result_image_id")
    if image_id is None:
        raise WorkflowConflictError(
            "正在核对上次保存的结果，请保留当前页面。确认前请勿重复上传。",
            error_code="UPLOAD_RESULT_UNCONFIRMED", status="UNCONFIRMED", upload_id=upload_id,
            retryable=True, auto_retry=False, actions=["check_upload"],
        )
    image = await crud_images.get_image_by_id(db, image_id, user_id)
    expected_tif = meta.get("tif_path")
    old_tif = meta.get("old_tif_path")
    superseded = False
    current_tif = cast(str | None, image.img_path) if image else None
    if image and expected_tif and current_tif != expected_tif:
        # An edit can resume when the original TIFF is still current. A later version
        # must keep this upload's result identity so a retry cannot publish it again.
        superseded = operation == "create" or "old_tif_path" not in meta or current_tif != old_tif
        image = None

    old_layer = meta.get("old_layer_name")
    paths = [old_tif] if old_tif else []
    layers = [old_layer] if old_layer else []
    pending_result = not image and status != "completed"
    if pending_result:
        if expected_tif:
            paths.append(expected_tif)
        if layer := meta.get("layer_name"):
            layers.append(layer)

    if "asset_identities" not in meta and paths:
        # A late upload chunk can change the journal file's mtime without changing its recorded update time.
        # For a rewritten journal, only files predating the whole session can be identified by time.
        rewritten = status == "completed" or meta.get("ownership_verified") is True
        recorded_at = meta.get("created_at" if rewritten else "updated_at")
        before_ns = recorded_at * 1_000_000_000 if type(recorded_at) is int and recorded_at > 0 else 0
        identities = await asyncio.to_thread(
            cleanup.capture_image_assets, paths, before_ns=before_ns, newer_is_unverified=rewritten,
        )
        meta["asset_identities"] = identities
        if "unverified" in identities.values():
            logger.warning("旧上传会话部分原文件身份待核实 upload_id=%s", upload_id)
        save_session(upload_id, meta)
    pending_paths, pending_layers = await cleanup.cleanup_unreferenced_assets(
        db, paths, layers, meta.get("asset_identities", {}),
    )
    if pending_result:
        if pending_paths or pending_layers:
            # The durable row has resolved the commit. Remaining assets can be retried independently.
            meta["ownership_verified"] = True
            save_session(upload_id, meta)
            raise WorkflowConflictError("系统正在清理上一次未保存的临时文件。请稍后再上传。")
        for field in ("layer_name", *REPLACED_ASSET_FIELDS):
            meta.pop(field, None)
        if superseded:
            meta["status"] = "completed"
        else:
            for field in ("operation", "result_image_id", "tif_path"):
                meta.pop(field, None)
            meta["status"] = "uploading"
    else:
        for field in REPLACED_ASSET_FIELDS:
            meta.pop(field, None)
        if old_tif in pending_paths:
            meta["old_tif_path"] = old_tif
        if old_layer in pending_layers:
            meta["old_layer_name"] = old_layer
        meta["status"] = "completed"
    # Old sessions may still point to boundary files. Keep the files out of recovery.
    for field in ("ownership_verified", "boundary_dir", "old_boundary_paths"):
        meta.pop(field, None)
    if not pending_paths and not pending_layers:
        meta.pop("asset_identities", None)
    save_session(upload_id, meta)
    if not image and meta["status"] == "completed":
        raise WorkflowConflictError(
            "未找到上次上传生成的影像记录。确认未保存后再上传。",
            actions=["check_upload"],
        )
    return image


async def recover_upload_session(db: AsyncSession, upload_id: UploadId) -> None:
    meta = load_session(upload_id)
    if not (session_has_pending_assets(meta) or has_completion_lock(upload_id)):
        return
    if not await try_asset_record_lock(db, upload_id):
        return
    meta = load_session(upload_id)
    meta["upload_id"] = upload_id
    if meta.get("has_receipt"):
        receipt = await get_receipt_for_storage(db, upload_id)
        if receipt is not None and receipt.status == "saved":
            # Compare against the durable commit, even after a later replacement or deletion.
            await asyncio.to_thread(discard_uploaded_chunks, upload_id)
            if meta["status"] in _UNRESOLVED_COMMIT_STATUSES:
                meta["status"] = "completed"
                save_session(upload_id, meta)
    if session_has_pending_assets(meta):
        if not (operation := meta.get("operation")):
            return
        try:
            await reconcile_upload_result(db, meta["user_id"], upload_id, meta, operation)
        except WorkflowConflictError:
            pass
    if meta["status"] not in _UNRESOLVED_COMMIT_STATUSES:
        clear_completion_lock(upload_id)


def iter_upload_session_ids() -> Iterator[UploadId]:
    for meta_file in TMP_UPLOAD_DIR.glob(f"*/{SESSION_META_FILE}"):
        if upload_id := disk_upload_id(meta_file.parent.name):
            yield upload_id


def has_completion_lock(upload_id: UploadId) -> bool:
    return (session_dir(upload_id) / COMPLETE_LOCK_FILE).exists()


def clear_completion_lock(upload_id: UploadId) -> None:
    (session_dir(upload_id) / COMPLETE_LOCK_FILE).unlink(missing_ok=True)


def _expiry_candidates(cutoff: float) -> list[UploadId]:
    if not TMP_UPLOAD_DIR.exists():
        return []
    candidates = []
    for directory in TMP_UPLOAD_DIR.iterdir():
        upload_id = disk_upload_id(directory.name)
        if not upload_id or not directory.is_dir():
            continue
        lock_file = directory / COMPLETE_LOCK_FILE
        meta_file = directory / SESSION_META_FILE
        try:
            if (lock_file.exists() and lock_file.stat().st_mtime <= cutoff) or (
                (meta_file if meta_file.exists() else directory).stat().st_mtime <= cutoff
            ):
                candidates.append(upload_id)
        except OSError:
            continue
    return candidates


def _cleanup_expired_session(upload_id: UploadId, cutoff: float) -> None:
    directory = session_dir(upload_id)
    lock_file = directory / COMPLETE_LOCK_FILE
    meta_file = directory / SESSION_META_FILE
    try:
        # Recheck under the storage transaction lock. A writer may have refreshed the session since the scan.
        meta = find_session(upload_id)
        if meta is not None and session_has_pending_assets(meta):
            return
        journal = meta_file if meta is not None else directory
        expired = journal.stat().st_mtime <= cutoff
        if lock_file.exists():
            if lock_file.stat().st_mtime > cutoff:
                return
            lock_file.unlink(missing_ok=True)
        if expired:
            discard_session(upload_id)
    except (OSError, RuntimeError):
        return


async def cleanup_expired_tmp_uploads(session_factory: async_sessionmaker[AsyncSession]) -> None:
    cutoff = time.time() - UPLOAD_TTL_SECONDS
    for upload_id in await asyncio.to_thread(_expiry_candidates, cutoff):
        async with session_factory() as db:
            if await try_asset_record_lock(db, upload_id):
                await HeavyTaskSlot.complete(asyncio.to_thread(_cleanup_expired_session, upload_id, cutoff))


async def _periodic_tmp_cleanup(session_factory: async_sessionmaker[AsyncSession]) -> None:
    while True:
        try:
            await cleanup_expired_tmp_uploads(session_factory)
        except Exception:
            logger.exception("影像上传临时文件清理失败，下次将重试")
        await asyncio.sleep(TMP_CLEANUP_INTERVAL_SECONDS)


def start_tmp_cleanup_task(session_factory: async_sessionmaker[AsyncSession]) -> None:
    global _tmp_cleanup_task
    if _tmp_cleanup_task is None or _tmp_cleanup_task.done():
        _tmp_cleanup_task = asyncio.create_task(_periodic_tmp_cleanup(session_factory))


async def stop_tmp_cleanup_task() -> None:
    global _tmp_cleanup_task
    task = _tmp_cleanup_task
    _tmp_cleanup_task = None
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
