import asyncio
import binascii
import json
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts import closure
from crud.accounts.users import delete_user as delete_user_record
from crud.accounts.users import get_user_by_id
from crud.exports.records import invalidate_user
from crud.exports import change_zip, pdf_reports
from crud.identification.results import try_area_guard
from crud.image import records as crud_images
from crud.image.map_publications import pending_image_ids
from models.images import Image
from services.exports.account_closure import account_closure_blockers as export_blockers
from services.image import lifecycle, upload_receipts, upload_sessions
from services.image.errors import WorkflowConflictError
from services.resource import cleanup, recovery
from utils.security.jwt_utils import sign_token, verify_signed_token


logger = logging.getLogger(__name__)
_TOKEN_TYPE = "account-closure"
_BLOCKER_MESSAGES = {
    "identification": "单期地物识别任务还没有完全结束，暂时不能注销账号。请等任务结束后再试。",
    "classification_change": "地物分类对比任务还没有结束，暂时不能注销账号。请等任务结束后再试。",
    "classification_mapping": "地物分类对比的制图任务还没有结束，暂时不能注销账号。请等任务结束后再试。",
    "binary_change": "二值变化检测任务还没有完全结束，暂时不能注销账号。请等任务结束后再试。",
    "binary_repair": "二值检测成果修复还没有结束，暂时不能注销账号。请等任务结束后再试。",
    "vector_export": "矢量导出任务还没有结束，暂时不能注销账号。请等任务结束后再试。",
    "pdf_report": "PDF 报告还没有生成完成，暂时不能注销账号。请等任务结束后再试。",
    "change_zip": "分类对比 ZIP 仍在打包或下载，暂时不能注销账号。请等工作结束后再试。",
    "download_transfer": "仍有文件正在下载，请等待下载结束后再试。",
    "image_upload": "仍有未结束的影像上传，请完成或取消上传后再试。",
    "map_publication": "地图预览仍在处理，暂时不能注销账号。请在影像管理查看地图状态。",
    "cleanup": "系统还在确认之前的影像或历史记录操作是否成功，暂时不能注销账号。请稍后再试。",
}


class AccountNotFoundError(Exception):
    pass


class AccountSessionExpiredError(Exception):
    pass


class AccountClosureConflictError(Exception):
    def __init__(self, reason_code: str, message: str, preview: dict):
        super().__init__(message)
        self.data = {"reason_code": reason_code, **preview}


class AccountClosureFailedError(Exception):
    pass


async def _require_account(db: AsyncSession, user_id: int, token_version: int, *, lock: bool = False) -> None:
    user = await get_user_by_id(db, user_id, lock=lock, refresh=True)
    if user is None:
        raise AccountNotFoundError("用户不存在")
    if user.token_version != token_version:
        raise AccountSessionExpiredError


def _blocker(kind: str, entries: Sequence[str | int | None]) -> dict:
    if kind == "image_upload":
        targets = [{"type": "upload", "id": str(entry)} for entry in entries if isinstance(entry, str)]
    elif kind == "map_publication":
        targets = [{"type": "image", "id": str(entry)} for entry in sorted({entry for entry in entries if isinstance(entry, int)})]
    else:
        targets = [{"type": "task", "id": str(entry)} for entry in sorted({entry for entry in entries if isinstance(entry, int)})]
    return {"kind": kind, "count": len(entries), "targets": targets}


async def _cleanup_blockers(user_id: int) -> list[str]:
    operations = await asyncio.to_thread(recovery.unresolved_account_operations, user_id)
    if await asyncio.to_thread(upload_sessions.has_unresolved_account_uploads, user_id):
        operations.append("upload")
    return operations


async def _blockers(db: AsyncSession, user_id: int, *, closing: bool = False) -> list[dict]:
    items: dict[str, Sequence[str | int | None]] = {}
    items.update(await closure.unfinished_inference_and_comparisons(db, user_id))
    items["map_publication"] = await pending_image_ids(db, user_id)
    items.update(await upload_receipts.account_closure_blockers(db, user_id))
    items.update(await export_blockers(db, user_id))
    items["cleanup"] = await _cleanup_blockers(user_id)
    if closing:
        area_idle = await try_area_guard(db, user_id, scanning=False)
    else:
        # A preview only samples the already running scans and releases its lock immediately.
        async with db.begin_nested() as probe:
            area_idle = await try_area_guard(db, user_id, scanning=False)
            await probe.rollback()
    if not area_idle:
        items["identification_area_scan"] = [None]
    return [_blocker(kind, entries) for kind, entries in items.items() if entries]


def _preview(user_id: int, token_version: int, images: list[Image], scope: dict[str, list[tuple]],
             blockers: list[dict]) -> tuple[dict, str]:
    image_scope = [(image.id, image.content_version, image.img_path) for image in images]
    scope_hash = sha256(json.dumps([image_scope, scope], default=str, sort_keys=True).encode()).hexdigest()
    token = None
    if not blockers:
        token = sign_token(_TOKEN_TYPE, {
            "sub": str(user_id), "ver": token_version, "scope": scope_hash,
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        })
    return {
        "blockers": blockers,
        "counts": {"images": len(images), **{kind: len(entries) for kind, entries in scope.items()}},
        "confirmation_token": token,
    }, scope_hash


def _require_confirmation(token: str | None, user_id: int, token_version: int, scope_hash: str, preview: dict) -> None:
    if preview["blockers"]:
        raise _work_conflict(preview)
    try:
        if token is None:
            raise ValueError
        claims = verify_signed_token(token, _TOKEN_TYPE)
        if claims.get("sub") != str(user_id) or claims.get("ver") != token_version:
            raise ValueError
    except (ValueError, binascii.Error) as exc:
        raise AccountClosureConflictError(
            "ACCOUNT_CLOSURE_PREVIEW_REQUIRED", "请先核对注销将清除的内容，再确认注销。", preview,
        ) from exc
    if claims.get("scope") != scope_hash:
        raise AccountClosureConflictError(
            "ACCOUNT_CLOSURE_PREVIEW_CHANGED", "将清除的内容已变化，请重新核对后再确认注销。", preview,
        )


def _work_conflict(preview: dict) -> AccountClosureConflictError:
    blockers = preview["blockers"]
    message = "你的账号还有未结束的工作，请处理后刷新检查。"
    if len(blockers) == 1:
        message = _BLOCKER_MESSAGES.get(blockers[0]["kind"], message)
    return AccountClosureConflictError("ACCOUNT_CLOSURE_BLOCKED", message, preview)


async def preview_account_closure(db: AsyncSession, user_id: int, token_version: int) -> dict:
    try:
        await _require_account(db, user_id, token_version)
        blockers = await _blockers(db, user_id)
        images = await crud_images.images_for_owner(db, user_id)
        scope = await closure.owned_scope(db, user_id)
        return _preview(user_id, token_version, images, scope, blockers)[0]
    except (AccountNotFoundError, AccountSessionExpiredError):
        raise
    except Exception as exc:
        logger.exception("无法核对注销范围 user_id=%s", user_id)
        raise AccountClosureFailedError from exc


async def close_account(db: AsyncSession, user_id: int, token_version: int,
                        confirmation_token: str | None) -> dict[str, int]:
    try:
        await _require_account(db, user_id, token_version, lock=True)
        blockers = await _blockers(db, user_id, closing=True)
        images = await crud_images.images_for_owner(db, user_id, lock=not blockers)
        scope = await closure.owned_scope(db, user_id)
        preview, scope_hash = _preview(user_id, token_version, images, scope, blockers)
        _require_confirmation(confirmation_token, user_id, token_version, scope_hash, preview)
        try:
            assets = await lifecycle.collect_deletion_assets(db, images)
            operation_id = await cleanup.prepare_account_cleanup(
                db, user_id, image_paths=assets.image_paths, layer_names=assets.layer_names,
                comparison_result_ids=tuple(identity for identity, *_ in scope["comparisons"]),
                binary_result_ids=tuple(identity for identity, *_ in scope["binary_results"]),
            )
        except WorkflowConflictError as exc:
            raise AccountClosureConflictError(
                "ACCOUNT_CLOSURE_BLOCKED", str(exc),
                {**preview, "blockers": [_blocker("cleanup", [None])], "confirmation_token": None},
            ) from exc
    except (AccountNotFoundError, AccountSessionExpiredError, AccountClosureConflictError):
        await db.rollback()
        raise
    except Exception as exc:
        await db.rollback()
        logger.exception("无法准备注销账号 user_id=%s", user_id)
        raise AccountClosureFailedError from exc

    commit_started = False
    try:
        await invalidate_user(db, user_id)
        await pdf_reports.invalidate_user(db, user_id)
        await change_zip.invalidate_user(db, user_id)
        await crud_images.delete_images(db, images)
        deleted = await delete_user_record(db, user_id)
        if not deleted:
            raise AccountNotFoundError("用户不存在")
        # The flushed deletes wait for in-flight changes to the original resource rows.
        unresolved = await _cleanup_blockers(user_id)
        if unresolved:
            raise _work_conflict({**preview, "blockers": [_blocker("cleanup", unresolved)], "confirmation_token": None})
        commit_started = True
        await db.commit()
    except (AccountNotFoundError, AccountClosureConflictError):
        await db.rollback()
        cleanup.cancel_cleanup(operation_id)
        raise
    except Exception as exc:
        await db.rollback()
        # A lost commit acknowledgement leaves the account's removal uncertain.
        # Startup recovery checks the durable account row before removing files.
        if not commit_started:
            cleanup.cancel_cleanup(operation_id)
        logger.exception("无法确认账号注销 user_id=%s", user_id)
        raise AccountClosureFailedError from exc

    try:
        await recovery.recover_operation(db, operation_id)
    except Exception:
        logger.exception("账号已注销，资产清理待恢复 operation_id=%s", operation_id)

    return {
        "id": user_id,
        "deleted_images": len(images),
    }
