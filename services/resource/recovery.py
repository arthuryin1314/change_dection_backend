import asyncio
import logging
from pathlib import Path
from typing import cast

from crud.accounts.users import get_user_by_id
from crud.image import records as crud_images
from crud.resource.cleanup import lock_history_result_if_present, try_asset_record_lock
from schemas.image.upload_id import UploadId
from services.image import storage, upload_sessions
from services.image.boundary_files import BOUNDARY_FILENAMES
from services.image.errors import (
    WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError, WorkflowRecordCorruptError,
)
from services.resource import cleanup


ASSET_CLEANUP_INTERVAL_SECONDS = 60 * 60
_asset_cleanup_task: asyncio.Task | None = None
logger = logging.getLogger(__name__)
_UNRESOLVED_COMMIT_STATUSES = {"prepared", "completing"}
_OWNER_DEPENDENT_OPERATIONS = {"image_delete", "replacement", "binary_history_delete", "history_delete"}


def has_unresolved_account_assets(user_id: int) -> bool:
    for path in cleanup.OPERATION_DIR.glob("*.json"):
        try:
            operation = cleanup.load_operation(path.stem)
        except WorkflowNotFoundError:
            continue
        except (WorkflowRecordCorruptError, WorkflowInputError):
            logger.warning("无法识别待恢复的清理记录 operation_id=%s", path.stem, exc_info=True)
            continue
        if (operation.get("user_id") == user_id and operation.get("kind") in _OWNER_DEPENDENT_OPERATIONS
                and operation.get("status") in _UNRESOLVED_COMMIT_STATUSES):
            return True

    for upload_id in upload_sessions.iter_upload_session_ids():
        try:
            meta = upload_sessions.load_session(upload_id)
        except WorkflowNotFoundError:
            continue
        except WorkflowRecordCorruptError:
            logger.warning("无法识别待恢复的上传会话 upload_id=%s", upload_id, exc_info=True)
            continue
        if (meta.get("user_id") == user_id and meta.get("status") in _UNRESOLVED_COMMIT_STATUSES
                and meta.get("ownership_verified") is not True):
            return True
    return False


async def reconcile_upload_result(db, user_id: int, upload_id: UploadId, meta: dict, operation: str):
    status = meta.get("status")
    if status not in {"prepared", "completing", "completed"}:
        return None
    if meta.get("operation") != operation:
        raise WorkflowConflictError("上传会话已用于其他操作")
    image_id = meta.get("result_image_id")
    if image_id is None:
        raise WorkflowConflictError("上传会话的提交结果待核实")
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
    old_boundaries = meta.get("old_boundary_paths", [])
    paths = [*old_boundaries, *([old_tif] if old_tif else [])]
    layers = [old_layer] if old_layer else []
    pending_result = not image and status != "completed"
    if pending_result:
        if expected_tif:
            paths.append(expected_tif)
        if boundary_dir := meta.get("boundary_dir"):
            directory = Path(boundary_dir)
            resolved = directory.resolve()
            root = storage.SHAPEFILE_DIR.resolve()
            if resolved == root or not resolved.is_relative_to(root):
                raise WorkflowConflictError("上传会话的边界目录超出允许的清理范围")
            paths.extend(str(directory / name) for name in BOUNDARY_FILENAMES.values())
        if layer := meta.get("layer_name"):
            layers.append(layer)

    pending_paths, pending_layers = await cleanup.cleanup_unreferenced_assets(db, paths, layers)
    if pending_result:
        if pending_paths or pending_layers:
            # The durable row has resolved the commit. Remaining assets can be retried independently.
            meta["ownership_verified"] = True
            upload_sessions.save_session(upload_id, meta)
            raise WorkflowConflictError("上传会话正在回收未生效的资产")
        for field in ("boundary_dir", "layer_name", *upload_sessions.REPLACED_ASSET_FIELDS):
            meta.pop(field, None)
        if superseded:
            meta["status"] = "completed"
        else:
            for field in ("operation", "result_image_id", "tif_path"):
                meta.pop(field, None)
            meta["status"] = "uploading"
    else:
        for field in upload_sessions.REPLACED_ASSET_FIELDS:
            meta.pop(field, None)
        if old_tif in pending_paths:
            meta["old_tif_path"] = old_tif
        if pending_boundaries := [path for path in old_boundaries if path in pending_paths]:
            meta["old_boundary_paths"] = pending_boundaries
        if old_layer in pending_layers:
            meta["old_layer_name"] = old_layer
        meta["status"] = "completed"
    meta.pop("ownership_verified", None)
    upload_sessions.save_session(upload_id, meta)
    if not image and meta["status"] == "completed":
        raise WorkflowConflictError("上传会话结果已不存在")
    return image


async def recover_operation(db, operation_id: str) -> None:
    if not await try_asset_record_lock(db, operation_id):
        return
    operation = cleanup.load_operation(operation_id)
    status = operation["status"]
    if status not in {"prepared", "completing", "cleanup_pending"}:
        return
    kind = operation["kind"]
    if kind in {"image_delete", "replacement", "compensation"}:
        # Legacy rollback compensation may include a version whose commit actually succeeded.
        image_paths = operation["image_paths"]
        boundary_paths = [*operation["boundary_paths"], *operation.get("expected_boundary_paths", [])]
        paths, layers = await cleanup.cleanup_unreferenced_assets(
            db, [*image_paths, *boundary_paths], operation["layer_names"],
        )
        if not paths and not layers:
            cleanup.cancel_cleanup(operation_id)
            return
        operation.update(status="cleanup_pending",
                         image_paths=[path for path in image_paths if path in paths],
                         boundary_paths=[path for path in boundary_paths if path in paths],
                         expected_boundary_paths=[], layer_names=layers)
        cleanup.save_operation(operation)
        return
    if kind == "user_image_delete":
        if status != "cleanup_pending" and await get_user_by_id(db, operation["user_id"], lock=True):
            cleanup.cancel_cleanup(operation_id)
            return
        await cleanup.finish_cleanup(operation_id, db=db)
        return
    elif kind in {"binary_history_delete", "history_delete"}:
        if await lock_history_result_if_present(
            db, operation.get("identification_result_ids", []), operation.get("comparison_result_ids", []),
            operation.get("binary_result_ids", []),
        ):
            cleanup.cancel_cleanup(operation_id)
            return
    else:
        return
    await cleanup.finish_cleanup(operation_id)


async def recover_cleanup_operations(session_factory) -> None:
    for path in cleanup.OPERATION_DIR.glob("*.json"):
        try:
            async with session_factory() as db:
                await recover_operation(db, path.stem)
        except WorkflowNotFoundError:
            continue
        except Exception:
            logger.exception("影像清理记录待恢复 operation_id=%s", path.stem)

    for upload_id in upload_sessions.iter_upload_session_ids():
        try:
            meta = upload_sessions.load_session(upload_id)
            if not (
                upload_sessions.session_has_pending_assets(meta)
                or upload_sessions.has_completion_lock(upload_id)
            ):
                continue
            async with session_factory() as db:
                if not await try_asset_record_lock(db, upload_id):
                    continue
                meta = upload_sessions.load_session(upload_id)
                meta["upload_id"] = upload_id
                if upload_sessions.session_has_pending_assets(meta):
                    if not (operation := meta.get("operation")):
                        continue
                    try:
                        await reconcile_upload_result(db, meta["user_id"], upload_id, meta, operation)
                    except WorkflowConflictError:
                        pass
                if meta["status"] not in {"prepared", "completing"}:
                    upload_sessions.clear_completion_lock(upload_id)
        except (WorkflowConflictError, WorkflowNotFoundError):
            continue
        except Exception:
            logger.exception("影像上传会话待恢复 upload_id=%s", upload_id)


async def _periodic_asset_cleanup(session_factory) -> None:
    while True:
        await recover_cleanup_operations(session_factory)
        await asyncio.sleep(ASSET_CLEANUP_INTERVAL_SECONDS)


def start_cleanup_task(session_factory) -> None:
    global _asset_cleanup_task
    if _asset_cleanup_task is None or _asset_cleanup_task.done():
        _asset_cleanup_task = asyncio.create_task(_periodic_asset_cleanup(session_factory))


async def stop_cleanup_task() -> None:
    global _asset_cleanup_task
    task = _asset_cleanup_task
    _asset_cleanup_task = None
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
