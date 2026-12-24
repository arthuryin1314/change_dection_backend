from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from crud.history import unified
from models.users import User
from schemas.history.contracts import (
    ComparisonDeletionPreview,
    HistoryDeletionConfirmation,
    HistoryMode,
    HistoryPage,
    HistoryPageSize,
    IdentificationDeletionPreview,
)
from services.history.deletion import confirm_history_deletion, preview_history_deletion
from services.image.errors import WorkflowConflictError
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response


router = APIRouter(prefix="/api")
_DELETE_PREVIEW_MESSAGE = "已列出可删除的记录，尚未删除任何记录"
_DELETE_CONFIRM_MESSAGE = "删除请求已处理，请核对删除结果"


def _history_image_summary(snapshot: dict | None) -> dict:
    source = {} if snapshot is None else snapshot
    return {"name": source.get("name"), "capture_date": source.get("capture_date")}


@router.get("/change-results/history/unified", tags=["change-results"])
async def list_unified_history(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
    mode: HistoryMode | None = None,
    page: HistoryPage = 1,
    page_size: HistoryPageSize = 20,
):
    rows, total = await unified.list_unified_history(
        db, current_user.id, mode=mode, offset=(page - 1) * page_size, limit=page_size,
    )
    return api_response(200, "查询成功", {
        "items": [{
            "mode": row.mode,
            "result_id": row.classification_id if row.mode == "classification" else row.binary_id,
            "completed_at": row.completed_at.isoformat() if row.completed_at is not None else None,
            "result_status": "AVAILABLE" if row.available else "INCOMPLETE",
            "model_available": row.model_available,
            "source": {
                "before": _history_image_summary(row.before),
                "after": _history_image_summary(row.after),
                "model": {"name": row.model_name},
            },
        } for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    })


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
            db, current_user.id, "identification", payload.confirmation_token,
        )
    except WorkflowConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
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
            db, current_user.id, "classification", payload.confirmation_token,
        )
    except WorkflowConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    return api_response(200, _DELETE_CONFIRM_MESSAGE, data)
