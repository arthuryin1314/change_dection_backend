from collections.abc import Collection
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from models.classification_results import ClassificationResult
from models.identification_requests import IdentificationRequest


async def get_request(db: AsyncSession, user_id: int, request_id: UUID) -> IdentificationRequest | None:
    return await db.get(IdentificationRequest, (user_id, request_id), populate_existing=True)


async def get_request_with_result(
    db: AsyncSession, user_id: int, request_id: UUID,
) -> tuple[IdentificationRequest, ClassificationResult | None] | None:
    receipt = IdentificationRequest
    query = select(receipt, ClassificationResult).outerjoin(ClassificationResult, and_(
        ClassificationResult.id == receipt.result_id, ClassificationResult.user_id == receipt.user_id,
    )).where(
        receipt.user_id == user_id, receipt.request_id == request_id,
    ).execution_options(populate_existing=True)
    row = (await db.execute(query)).one_or_none()
    return (row[0], row[1]) if row is not None else None


def add_request(db: AsyncSession, user_id: int, request_id: UUID, fingerprint: str) -> IdentificationRequest:
    request = IdentificationRequest(user_id=user_id, request_id=request_id, fingerprint=fingerprint)
    db.add(request)
    return request


async def request_for_attempt(
    db: AsyncSession, user_id: int, task_id: int, attempt_no: int,
) -> IdentificationRequest | None:
    return await db.scalar(select(IdentificationRequest).where(
        IdentificationRequest.user_id == user_id, IdentificationRequest.task_id == task_id,
        IdentificationRequest.attempt_no == attempt_no, IdentificationRequest.is_primary.is_(True),
    ))


async def mark_deleted(
    db: AsyncSession, user_id: int, *, result_ids: Collection[str] = (), task_ids: Collection[int] = (),
) -> None:
    matches: list[ColumnElement[bool]] = []
    if result_ids:
        matches.append(IdentificationRequest.result_id.in_(result_ids))
    if task_ids:
        matches.append(IdentificationRequest.task_id.in_(task_ids))
    if matches:
        await db.execute(update(IdentificationRequest).where(
            IdentificationRequest.user_id == user_id, or_(*matches),
        ).values(fingerprint=None, result_id=None, task_id=None, attempt_no=None,
                 selection=None, rejection=None, is_primary=False))
