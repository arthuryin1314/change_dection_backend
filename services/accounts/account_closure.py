import binascii
import json
import logging
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import delete_user as delete_user_record
from crud.accounts.users import get_user_by_id
from crud.exports.records import invalidate_user
from crud.exports import change_zip, pdf_reports
from crud.image import records as crud_images
from services.accounts import closure_checks
from services.image import lifecycle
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
    "cleanup": "系统还在清理相关资源或核对操作结果，暂时不能注销账号。请稍后再试。",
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


async def _check_account(
    db: AsyncSession, user_id: int, token_version: int, *, closing: bool = False,
) -> tuple[closure_checks.ClosureWork, dict, str]:
    user = await get_user_by_id(db, user_id, lock=closing, refresh=True)
    if user is None:
        raise AccountNotFoundError("用户不存在")
    if user.token_version != token_version:
        raise AccountSessionExpiredError
    work = await closure_checks.inspect(db, user_id, closing=closing)
    preview, scope_hash = _preview(user_id, token_version, work)
    return work, preview, scope_hash


def _preview(user_id: int, token_version: int, work: closure_checks.ClosureWork) -> tuple[dict, str]:
    image_scope = [(image.id, image.content_version, image.img_path) for image in work.images]
    scope_hash = sha256(json.dumps([image_scope, work.scope], default=str, sort_keys=True).encode()).hexdigest()
    token = None
    if not work.blockers:
        token = sign_token(_TOKEN_TYPE, {
            "sub": str(user_id), "ver": token_version, "scope": scope_hash,
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        })
    return {
        "blockers": work.blockers,
        "counts": {"images": len(work.images), **{kind: len(entries) for kind, entries in work.scope.items()}},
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
        _, preview, _ = await _check_account(db, user_id, token_version)
        return preview
    except (AccountNotFoundError, AccountSessionExpiredError):
        raise
    except Exception as exc:
        logger.exception("无法核对注销范围 user_id=%s", user_id)
        raise AccountClosureFailedError from exc


async def close_account(db: AsyncSession, user_id: int, token_version: int,
                        confirmation_token: str | None) -> dict[str, int]:
    try:
        work, preview, scope_hash = await _check_account(db, user_id, token_version, closing=True)
        _require_confirmation(confirmation_token, user_id, token_version, scope_hash, preview)
        try:
            assets = await lifecycle.collect_deletion_assets(db, work.images)
            operation_id = await cleanup.prepare_account_cleanup(
                db, user_id, image_paths=assets.image_paths, layer_names=assets.layer_names,
                comparison_result_ids=tuple(identity for identity, *_ in work.scope["comparisons"]),
                binary_result_ids=tuple(identity for identity, *_ in work.scope["binary_results"]),
                upload_storage_ids=work.upload_storage_ids,
            )
        except WorkflowConflictError as exc:
            raise AccountClosureConflictError(
                "ACCOUNT_CLOSURE_BLOCKED", str(exc),
                {**preview, "blockers": [closure_checks.blocker("cleanup", [None])], "confirmation_token": None},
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
        await crud_images.delete_images(db, work.images)
        deleted = await delete_user_record(db, user_id)
        if not deleted:
            raise AccountNotFoundError("用户不存在")
        # The flushed deletes wait for in-flight changes to the original resource rows.
        unresolved = await closure_checks.unresolved_after_delete(user_id)
        if unresolved:
            raise _work_conflict({
                **preview, "blockers": [closure_checks.blocker("cleanup", unresolved)], "confirmation_token": None,
            })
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
        "deleted_images": len(work.images),
    }
