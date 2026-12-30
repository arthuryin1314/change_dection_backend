from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Header
from pydantic import BaseModel

HeavyTaskId = Annotated[UUID | None, Header(alias="X-Heavy-Task-Id")]
Resource = Literal["upload", "disk", "cpu", "map"]
Phase = Literal["waiting", "running"]


@dataclass(frozen=True)
class HeavyTaskStatus:
    state: Phase
    reason: Resource


class HeavyTaskStatusResponse(BaseModel):
    code: int
    message: str
    data: HeavyTaskStatus | None
