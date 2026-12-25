from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from crud.notifications import inbox as inbox_records
from models.users import User
from schemas.notifications.contracts import BeforeNotificationId, NotificationId, NotificationPageSize, ReminderRequest
from services.model.validation_notifications import (
    MODEL_VALIDATION, can_view_validation_notification, resolve_validation_notification,
)
from services.notifications import inbox
from utils.security.get_user_by_token import get_current_user
from utils.web.response import success_response


router = APIRouter(prefix="/api/notifications", tags=["notifications"])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
ACCESS_RULES = {
    MODEL_VALIDATION: inbox.NotificationAccess(can_view_validation_notification, resolve_validation_notification),
}


@router.get("")
async def list_notifications(
    db: Database, user: CurrentUser, limit: NotificationPageSize = 20, before_id: BeforeNotificationId = None,
):
    result = await inbox.get_page(db, user.id, user.is_admin, ACCESS_RULES, limit=limit, before_id=before_id)
    return success_response(data=result.model_dump(mode="json"))


@router.get("/unread")
async def unread_notifications(db: Database, user: CurrentUser):
    unread_count, latest_id = await inbox_records.unread_summary(db, user.id)
    return success_response(data={"unread_count": unread_count, "latest_id": latest_id})


@router.post("/reminders")
async def claim_reminders(payload: ReminderRequest, db: Database, user: CurrentUser):
    try:
        result = await inbox.claim_reminders(db, user.id, payload.mode, ACCESS_RULES)
    except inbox.NotificationAccountMissing as exc:
        raise HTTPException(401, "token过期或无效") from exc
    return success_response(data=result.model_dump(mode="json"))


@router.get("/read")
async def preview_clear_read(db: Database, user: CurrentUser):
    count, before = await inbox_records.read_clear_preview(db, user.id)
    return success_response(data={"count": count, "before": before.isoformat()})


@router.delete("/read")
async def clear_read(before: AwareDatetime, db: Database, user: CurrentUser):
    count = await inbox.clear_read(db, user.id, before)
    return success_response(data={"deleted_count": count})


@router.post("/read-all")
async def mark_all_read(db: Database, user: CurrentUser):
    count = await inbox.mark_all_read(db, user.id)
    return success_response(data={"unread_count": count})


@router.post("/{notification_id}/read")
async def mark_read(notification_id: NotificationId, db: Database, user: CurrentUser):
    try:
        count = await inbox.mark_read(db, user.id, notification_id)
    except inbox.NotificationNotFound as exc:
        raise HTTPException(404, "消息找不到或已过期") from exc
    return success_response(data={"unread_count": count})


@router.post("/{notification_id}/open")
async def open_notification(notification_id: NotificationId, db: Database, user: CurrentUser):
    try:
        result = await inbox.open_notification(db, user.id, notification_id, ACCESS_RULES)
    except inbox.NotificationNotFound as exc:
        raise HTTPException(404, "消息找不到或已过期") from exc
    except inbox.NotificationAccountMissing as exc:
        raise HTTPException(401, "token过期或无效") from exc
    return success_response(data=result.model_dump(mode="json"))
