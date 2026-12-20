import os
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from models.users import User
from schemas.history.contracts import (
    ComparisonDeletionPreview,
    HistoryDeletionConfirmation,
    IdentificationDeletionPreview,
)
from services.change import orchestration as change_orchestration
from services.history.deletion import confirm_history_deletion, preview_history_deletion
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api")
RESULT_STORAGE_ROOT = Path(
    os.environ.get("CLASSIFICATION_RESULT_DIR", "uploads/classification_results")
)


@router.post("/identification-results/history/delete-preview", tags=["identification-results"])
async def preview_identification_history_deletion(
    payload: IdentificationDeletionPreview,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await preview_history_deletion(db, current_user.id, "identification", payload.result_ids)
    return api_response(200, "删除预览成功", data)


@router.post("/identification-results/history/delete-confirm", tags=["identification-results"])
async def delete_identification_history(
    payload: HistoryDeletionConfirmation,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await confirm_history_deletion(
        db, current_user.id, "identification", payload.confirmation_token, (RESULT_STORAGE_ROOT,),
    )
    return api_response(200, "删除已处理", data)


@router.post("/change-results/history/delete-preview", tags=["change-results"])
async def preview_comparison_history_deletion(
    payload: ComparisonDeletionPreview,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await preview_history_deletion(db, current_user.id, "classification", payload.result_ids)
    return api_response(200, "删除预览成功", data)


@router.post("/change-results/history/delete-confirm", tags=["change-results"])
async def delete_comparison_history(
    payload: HistoryDeletionConfirmation,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await confirm_history_deletion(
        db, current_user.id, "classification", payload.confirmation_token,
        (change_orchestration.artifact_root(), change_orchestration.SNAPSHOT_ROOT),
    )
    return api_response(200, "删除已处理", data)
