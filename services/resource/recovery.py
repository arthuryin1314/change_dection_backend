import asyncio
import logging
from crud.accounts.users import get_user_by_id
from crud.resource.cleanup import lock_history_result_if_present, try_asset_record_lock
from services.image import upload_sessions
from services.image.errors import (
    WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError, WorkflowRecordCorruptError,
)
from services.resource import cleanup


ASSET_CLEANUP_INTERVAL_SECONDS = 60 * 60
_asset_cleanup_task: asyncio.Task | None = None
logger = logging.getLogger(__name__)
_UNRESOLVED_COMMIT_STATUSES = {"prepared", "completing"}
_OWNER_DEPENDENT_OPERATIONS = {"image_delete", "replacement", "binary_history_delete", "history_delete"}


def unresolved_account_operations(user_id: int) -> list[str]:
    pending = []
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
            pending.append(path.stem)

    return pending


async def recover_operation(db, operation_id: str) -> None:
    if not await try_asset_record_lock(db, operation_id):
        return
    operation = cleanup.load_operation(operation_id)
    status = operation["status"]
    if status not in {"prepared", "completing", "cleanup_pending"}:
        return
    kind = operation["kind"]
    if kind == "user_image_delete":
        if status != "cleanup_pending" and await get_user_by_id(db, operation["user_id"], lock=True):
            cleanup.cancel_cleanup(operation_id)
            return
    elif kind in {"binary_history_delete", "history_delete"}:
        if await lock_history_result_if_present(
            db, operation.get("identification_result_ids", []), operation.get("comparison_result_ids", []),
            operation.get("binary_result_ids", []),
        ):
            cleanup.cancel_cleanup(operation_id)
            return
    elif kind not in {"image_delete", "replacement", "compensation"}:
        return
    await cleanup.finish_cleanup(operation_id, db=db)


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
            async with session_factory() as db:
                await upload_sessions.recover_upload_session(db, upload_id)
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
