from collections.abc import Collection
from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from models.binary_change_results import BinaryChangeRequest


async def get_request(db: AsyncSession, user_id: int, request_id: UUID) -> BinaryChangeRequest | None:
    return await db.get(BinaryChangeRequest, (user_id, request_id), populate_existing=True)


def add_request(db: AsyncSession, user_id: int, request_id: UUID, fingerprint: str) -> BinaryChangeRequest:
    request = BinaryChangeRequest(user_id=user_id, request_id=request_id, fingerprint=fingerprint)
    db.add(request)
    return request


async def request_for_attempt(
    db: AsyncSession, user_id: int, personal_task_id: int, attempt_no: int,
) -> BinaryChangeRequest | None:
    return await db.scalar(select(BinaryChangeRequest).where(
        BinaryChangeRequest.user_id == user_id, BinaryChangeRequest.personal_task_id == personal_task_id,
        BinaryChangeRequest.attempt_no == attempt_no, BinaryChangeRequest.is_primary.is_(True),
    ))


async def mark_deleted(
    db: AsyncSession, user_id: int, *, result_ids: Collection[str] = (), task_ids: Collection[int] = (),
) -> None:
    matches: list[ColumnElement[bool]] = []
    if result_ids:
        matches.append(BinaryChangeRequest.result_id.in_(result_ids))
    if task_ids:
        matches.append(BinaryChangeRequest.personal_task_id.in_(task_ids))
    if matches:
        await db.execute(update(BinaryChangeRequest).where(
            BinaryChangeRequest.user_id == user_id, or_(*matches),
        ).values(fingerprint=None, result_id=None, personal_task_id=None, attempt_no=None, is_primary=False,
                 selection=None, rejection=None))
