from dataclasses import asdict
from uuid import UUID

from fastapi import APIRouter, Depends

from schemas.resource.heavy_tasks import HeavyTaskStatusResponse
from services.resource.heavy_tasks import heavy_tasks
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api/heavy-tasks", tags=["heavy-tasks"])


@router.get("/{task_id}", response_model=HeavyTaskStatusResponse, summary="查询本人当前请求的资源状态")
async def get_heavy_task_status(task_id: UUID, current_user=Depends(get_current_user)):
    status = heavy_tasks.status(current_user.id, task_id)
    return api_response(200, "已查询资源状态", asdict(status) if status else None, headers={"Cache-Control": "no-store"})
