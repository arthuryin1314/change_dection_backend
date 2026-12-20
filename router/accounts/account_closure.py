from fastapi import HTTPException
from starlette import status

from crud.accounts.users import delete_user as delete_user_record
from crud.accounts.users import get_user_by_id
from services.image import lifecycle
from services.resource import cleanup
from services.binary_change_tasks import binary_result_ids_for_owner, has_unfinished_binary_tasks


async def close_account(db, user_id: int) -> dict:
    try:
        if not await get_user_by_id(db, user_id, lock=True):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="用户不存在",
            )
        if await has_unfinished_binary_tasks(db, user_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="二值变化检测任务仍在处理或等待清理，请稍后再注销",
            )

        binary_result_ids = await binary_result_ids_for_owner(db, user_id)
        prepared = await lifecycle.prepare_user_image_deletion(db, user_id, binary_result_ids=binary_result_ids)
    except HTTPException:
        await db.rollback()
        raise
    except Exception as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="注销失败，请稍后重试",
        ) from exc

    commit_started = False
    try:
        deleted = await delete_user_record(db, user_id)
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="用户不存在",
            )
        commit_started = True
        await db.commit()
    except HTTPException:
        await db.rollback()
        cleanup.cancel_cleanup(prepared.operation_id)
        raise
    except Exception as exc:
        await db.rollback()
        # A lost commit acknowledgement leaves the account's removal uncertain.
        # Startup recovery checks the durable account row before removing files.
        if not commit_started:
            cleanup.cancel_cleanup(prepared.operation_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="注销失败，请稍后重试",
        ) from exc

    try:
        await cleanup.finish_cleanup(prepared.operation_id)
    except Exception:
        pass

    return {
        "id": user_id,
        "deleted_images": prepared.deleted_count,
    }
