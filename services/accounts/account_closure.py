import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import delete_user as delete_user_record
from crud.accounts.users import get_user_by_id
from crud.binary_change.tasks import binary_result_ids_for_owner, has_unfinished_binary_tasks
from crud.change.results import has_processing_comparison
from crud.change.results import result_ids_for_owner as comparison_result_ids_for_owner
from crud.exports.records import has_active_exports, invalidate_user
from crud.exports import change_zip, pdf_reports
from crud.identification.results import has_unfinished_classification, try_area_guard
from crud.image import records as crud_images
from crud.image.map_publications import has_pending as has_pending_map_publications
from services.exports.change_zip_requests import delivery as change_zip_delivery
from services.image import lifecycle, upload_sessions
from services.image.errors import WorkflowConflictError
from services.resource import cleanup, recovery


logger = logging.getLogger(__name__)


class AccountNotFoundError(Exception):
    pass


class AccountClosureBlockedError(Exception):
    pass


class AccountClosureFailedError(Exception):
    pass


async def close_account(db: AsyncSession, user_id: int) -> dict[str, int]:
    try:
        if not await get_user_by_id(db, user_id, lock=True):
            raise AccountNotFoundError("用户不存在")
        if await has_unfinished_binary_tasks(db, user_id):
            raise AccountClosureBlockedError("二值变化检测任务还没有完全结束，暂时不能注销账号。请等任务结束后再试。")
        if await has_unfinished_classification(db, user_id):
            raise AccountClosureBlockedError("单期地物识别任务还没有完全结束，暂时不能注销账号。请等任务结束后再试。")
        if await has_processing_comparison(db, user_id):
            raise AccountClosureBlockedError("地物分类对比任务还没有结束，暂时不能注销账号。请等任务结束后再试。")
        if await has_active_exports(db, user_id):
            raise AccountClosureBlockedError("矢量导出任务还没有结束，暂时不能注销账号。请等任务结束后再试。")
        if await pdf_reports.has_active_reports(db, user_id):
            raise AccountClosureBlockedError("PDF 报告还没有生成完成，暂时不能注销账号。请等任务结束后再试。")
        if await change_zip.has_active(db, user_id, change_zip_delivery.active_export_ids()):
            raise AccountClosureBlockedError("分类对比 ZIP 仍在打包或下载，暂时不能注销账号。请等工作结束后再试。")
        if await has_pending_map_publications(db, user_id):
            raise AccountClosureBlockedError("地图预览仍在处理，暂时不能注销账号。请在影像管理查看地图状态，等处理结束后再试。")
        if not await try_area_guard(db, user_id, scanning=False):
            raise AccountClosureBlockedError("地物识别的面积正在统计，暂时不能注销账号。请等统计结束后再试。")

        images = await crud_images.lock_images_for_owner(db, user_id)
        assets = await lifecycle.collect_deletion_assets(db, images)
        operation_id = await cleanup.prepare_account_cleanup(
            db, user_id, image_paths=assets.image_paths, layer_names=assets.layer_names,
            comparison_result_ids=await comparison_result_ids_for_owner(db, user_id),
            binary_result_ids=await binary_result_ids_for_owner(db, user_id),
        )
    except (AccountNotFoundError, AccountClosureBlockedError):
        await db.rollback()
        raise
    except WorkflowConflictError as exc:
        await db.rollback()
        raise AccountClosureBlockedError(str(exc)) from exc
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
        if (await asyncio.to_thread(recovery.has_unresolved_account_operations, user_id)
                or await asyncio.to_thread(upload_sessions.has_unresolved_account_uploads, user_id)):
            raise AccountClosureBlockedError("系统还在确认之前的影像或历史记录操作是否成功，暂时不能注销账号。请稍后再试。")
        commit_started = True
        await db.commit()
    except (AccountNotFoundError, AccountClosureBlockedError):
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
