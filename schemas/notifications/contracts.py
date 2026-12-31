from datetime import datetime
from typing import Annotated, Literal

from fastapi import Path, Query
from pydantic import BaseModel

from models.notifications import NotificationOutcome


_MAX_NOTIFICATION_ID = 2**63 - 1
NotificationId = Annotated[int, Path(ge=1, le=_MAX_NOTIFICATION_ID)]
BeforeNotificationId = Annotated[int | None, Query(ge=1, le=_MAX_NOTIFICATION_ID)]
NotificationPageSize = Annotated[int, Query(ge=1, le=100)]


class NotificationItem(BaseModel):
    id: int
    operation_type: str
    outcome: NotificationOutcome | None
    title: str
    reason: str | None
    created_at: datetime
    read_at: datetime | None


class NotificationPage(BaseModel):
    items: list[NotificationItem]
    next_before_id: int | None


class NotificationTarget(BaseModel):
    status: Literal["available", "deleted", "forbidden", "expired"]
    model_id: int | None = None
    version_id: int | None = None


class NotificationTaskTarget(BaseModel):
    status: Literal["available"] = "available"
    task_id: int


class NotificationIdentificationTarget(NotificationTaskTarget):
    request_id: str


class NotificationImageTarget(BaseModel):
    status: Literal["available"] = "available"
    image_id: int
    content_version: str | None


class NotificationChangeMappingTarget(BaseModel):
    status: Literal["available"] = "available"
    change_result_id: int


class OpenedNotification(BaseModel):
    item: NotificationItem
    target: NotificationIdentificationTarget | NotificationTaskTarget | NotificationImageTarget | NotificationChangeMappingTarget | NotificationTarget
    unread_count: int


class ReminderRequest(BaseModel):
    mode: Literal["offline", "online"]


class ReminderCounts(BaseModel):
    success: int = 0
    failed: int = 0
    partial: int = 0
    cancelled: int = 0
    stopped: int = 0


class NotificationReminders(BaseModel):
    cursor: int
    items: list[NotificationItem]
    counts: ReminderCounts
    has_more: bool
