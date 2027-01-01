from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from models.users import User
from schemas.history.contracts import (
    ComparisonDeletionPreview,
    HistoryDeletionConfirmation,
    HistoryMode,
    HistoryPage,
    HistoryPageSize,
    IdentificationDeletionPreview,
)
from services.history.deletion import HistorySessionExpired, confirm_history_deletion, preview_history_deletion
from services.history.unified import list_unified_history as unified_history
from services.image.errors import WorkflowConflictError
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api")
_DELETE_PREVIEW_MESSAGE = "已列出可删除的记录，尚未删除任何记录"
_DELETE_CONFIRM_MESSAGE = "删除请求已处理，请核对删除结果"


@router.get("/change-results/history/unified", tags=["change-results"])
async def list_unified_history(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
    mode: HistoryMode | None = None,
    page: HistoryPage = 1,
    page_size: HistoryPageSize = 20,
):
    data = await unified_history(db, current_user.id, mode=mode, page=page, page_size=page_size)
    return api_response(200, "查询成功", data)


@router.post("/identification-results/history/delete-preview", tags=["identification-results"])
async def preview_identification_history_deletion(
    payload: IdentificationDeletionPreview,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await preview_history_deletion(db, current_user.id, "identification", payload.result_ids)
    return api_response(200, _DELETE_PREVIEW_MESSAGE, data)


@router.post("/identification-results/history/delete-confirm", tags=["identification-results"])
async def delete_identification_history(
    payload: HistoryDeletionConfirmation,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    try:
        data = await confirm_history_deletion(
            db, current_user.id, "identification", payload.confirmation_token, token_version=current_user.token_version,
        )
    except HistorySessionExpired as exc:
        raise HTTPException(401, str(exc)) from exc
    except WorkflowConflictError as exc:
        detail = {"message": str(exc), "data": exc.data} if exc.data else str(exc)
        raise HTTPException(409, detail) from exc
    return api_response(200, _DELETE_CONFIRM_MESSAGE, data)


@router.post("/change-results/history/delete-preview", tags=["change-results"])
async def preview_comparison_history_deletion(
    payload: ComparisonDeletionPreview,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await preview_history_deletion(db, current_user.id, "classification", payload.result_ids)
    return api_response(200, _DELETE_PREVIEW_MESSAGE, data)


@router.post("/change-results/history/delete-confirm", tags=["change-results"])
async def delete_comparison_history(
    payload: HistoryDeletionConfirmation,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    try:
        data = await confirm_history_deletion(
            db, current_user.id, "classification", payload.confirmation_token, token_version=current_user.token_version,
        )
    except HistorySessionExpired as exc:
        raise HTTPException(401, str(exc)) from exc
    except WorkflowConflictError as exc:
        detail = {"message": str(exc), "data": exc.data} if exc.data else str(exc)
        raise HTTPException(409, detail) from exc
    return api_response(200, _DELETE_CONFIRM_MESSAGE, data)
