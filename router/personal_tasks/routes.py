from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from models.users import User
from schemas.personal_tasks.contracts import TaskId, TaskKind, TaskPage, TaskPageSize, TaskStatusFilter
from services.personal_tasks import queries
from utils.security.get_user_by_token import get_current_user
from utils.web.response import success_response


router = APIRouter(prefix="/api/tasks", tags=["personal-tasks"])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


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
