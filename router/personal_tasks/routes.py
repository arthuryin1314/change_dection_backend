from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from models.users import User
from schemas.personal_tasks.contracts import (
    TaskId, TaskKind, TaskPage, TaskPageSize, TaskRemovalConfirmation, TaskStatusFilter,
)
from services.personal_tasks import queries, removal
from utils.security.get_user_by_token import get_current_user
from utils.web.response import error_response, success_response


router = APIRouter(prefix="/api/tasks", tags=["personal-tasks"])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def _removal_error(exc: removal.TaskRemovalError):
    status = 404 if exc.code == "TASK_NOT_FOUND" else 409
    return error_response(status, str(exc), {"error_code": exc.code})


@router.get("")
async def list_tasks(
    db: Database, user: CurrentUser, page: TaskPage = 1, limit: TaskPageSize = 20,
    kind: TaskKind | None = None, status: TaskStatusFilter | None = None,
):
    result = await queries.get_page(db, user.id, page=page, limit=limit, kind=kind, status=status)
    return success_response(data=result.model_dump(mode="json"))


@router.get("/{task_id}")
async def get_task(task_id: TaskId, db: Database, user: CurrentUser):
    result = await queries.get_detail(db, user.id, task_id)
    if result is None:
        raise HTTPException(404, "找不到这条任务，请返回个人任务页核对")
    return success_response(data=result.model_dump(mode="json"))


@router.post("/{task_id}/removal-preview")
async def preview_task_removal(task_id: TaskId, db: Database, user: CurrentUser):
    try:
        result = await removal.preview_removal(db, user.id, task_id)
    except removal.TaskRemovalError as exc:
        return _removal_error(exc)
    return success_response(data=result.model_dump(mode="json"))


@router.post("/{task_id}/remove")
async def remove_task(task_id: TaskId, payload: TaskRemovalConfirmation, db: Database, user: CurrentUser):
    try:
        await removal.confirm_removal(db, user.id, task_id, payload.confirmation_token)
    except removal.TaskRemovalError as exc:
        return _removal_error(exc)
    return success_response(message="失败任务已移除")
