from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from crud.notifications import inbox as inbox_records
from models.personal_tasks import TASK_TITLES
from models.users import User
from schemas.notifications.contracts import BeforeNotificationId, NotificationId, NotificationPageSize, ReminderRequest
from services.change.mapping_actions import resolve_mapping_notification
from services.change.mapping_execution import MAPPING_OPERATION
from services.image import map_publications
from services.model.validation_notifications import (
    MODEL_VALIDATION, can_view_validation_notification, resolve_validation_notification,
)
from services.notifications import inbox
from services.personal_tasks.queries import can_view_task_notification, resolve_task_notification
from utils.security.get_user_by_token import get_current_user
from utils.web.response import success_response


class NotificationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle_notifications(request: Request):
            try:
                return await handler(request)
            except inbox.NotificationNotFound as exc:
                raise HTTPException(404, "消息找不到或已过期") from exc
            except inbox.NotificationAccountMissing as exc:
                raise HTTPException(401, "token过期或无效") from exc

        return handle_notifications


router = APIRouter(prefix="/api/notifications", tags=["notifications"], route_class=NotificationRoute)
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
ACCESS_RULES: dict[str, inbox.NotificationAccess] = {
    MODEL_VALIDATION: inbox.NotificationAccess(can_view_validation_notification, resolve_validation_notification),
    map_publications.OPERATION_TYPE: inbox.NotificationAccess(
        map_publications.can_view_notification, map_publications.resolve_notification,
    ),
    MAPPING_OPERATION: inbox.NotificationAccess(can_view_task_notification, resolve_mapping_notification),
    **{kind: inbox.NotificationAccess(can_view_task_notification, partial(resolve_task_notification, kind=kind))
       for kind in TASK_TITLES},
}


@router.get("")
async def list_notifications(
    db: Database, user: CurrentUser, limit: NotificationPageSize = 20, before_id: BeforeNotificationId = None,
):
    result = await inbox.get_page(db, user.id, user.is_admin, ACCESS_RULES, limit=limit, before_id=before_id)
    return success_response(data=result.model_dump(mode="json"))


@router.get("/unread")
async def unread_notifications(db: Database, user: CurrentUser, include_active_count: bool = False):
    unread_count, latest_id, active_count = await inbox_records.unread_summary(
        db, user.id, include_active_count=include_active_count,
    )
    allowed_types = sorted(inbox.visible_types(ACCESS_RULES, user.is_admin))
    return success_response(data={
        "unread_count": unread_count, "latest_id": latest_id, "allowed_types": allowed_types,
        **({"active_count": active_count} if active_count is not None else {}),
    })


@router.post("/reminders")
async def claim_reminders(payload: ReminderRequest, db: Database, user: CurrentUser):
    result = await inbox.claim_reminders(db, user.id, payload.mode, ACCESS_RULES)
    return success_response(data=result.model_dump(mode="json"))


@router.get("/read")
async def preview_clear_read(db: Database, user: CurrentUser):
    count, before = await inbox.preview_clear_read(db, user.id)
    return success_response(data={"count": count, "before": before.isoformat()})


@router.delete("/read")
async def clear_read(before: AwareDatetime, db: Database, user: CurrentUser):
    count = await inbox.clear_read(db, user.id, before)
    return success_response(data={"deleted_count": count})


@router.post("/read-all")
async def mark_all_read(db: Database, user: CurrentUser):
    count, latest_id = await inbox.mark_all_read(db, user.id)
    return success_response(data={"unread_count": count, "read_through_id": latest_id})


@router.post("/{notification_id}/read")
async def mark_read(notification_id: NotificationId, db: Database, user: CurrentUser):
    count = await inbox.mark_read(db, user.id, notification_id)
    return success_response(data={"unread_count": count})


@router.post("/{notification_id}/open")
async def open_notification(notification_id: NotificationId, db: Database, user: CurrentUser):
    result = await inbox.open_notification(db, user.id, notification_id, ACCESS_RULES)
    return success_response(data=result.model_dump(mode="json"))
