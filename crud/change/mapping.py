from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.change_results import ChangeMappingRequest, ChangeResult
from models.classification_results import ClassificationResult


async def get_request(db: AsyncSession, user_id: int, request_id: UUID) -> ChangeMappingRequest | None:
    return await db.get(ChangeMappingRequest, (user_id, request_id))


def add_request(db: AsyncSession, *, user_id: int, request_id: UUID, result_id: int,
                expected_attempt_id: UUID | None, attempt_id: UUID | None) -> ChangeMappingRequest:
    receipt = ChangeMappingRequest(user_id=user_id, request_id=request_id, result_id=result_id,
                                   expected_attempt_id=expected_attempt_id, attempt_id=attempt_id)
    db.add(receipt)
    return receipt


def request_stop(row: ChangeResult, now: datetime) -> None:
    row.mapping_status = "STOPPING"
    row.mapping_stop_requested_at = row.heartbeat_at = now
    row.mapping_message = "正在停止制图，已保存的转移矩阵仍可查看。"


def start_regeneration(row: ChangeResult, attempt: UUID, operation: UUID, owner: str, now: datetime) -> None:
    row.mapping_attempt_id = attempt
    row.mapping_operation_id = operation
    row.mapping_status = "RUNNING"
    row.mapping_stop_requested_at = None
    row.mapping_message = None
    row.status = "PROCESSING"
    row.phase = "GENERATING_ARTIFACTS"
    row.lease_owner = owner
    row.heartbeat_at = now


async def read_sources(db: AsyncSession, user_id: int, ids: set[str], *, lock: bool) -> list[ClassificationResult]:
    query = select(ClassificationResult).where(
        ClassificationResult.user_id == user_id, ClassificationResult.id.in_(ids),
    ).order_by(ClassificationResult.id)
    if lock:
        query = query.with_for_update(read=True)
    return list(await db.scalars(query))


def record_verified_artifacts(row: ChangeResult, metadata: dict) -> None:
    row.artifact_metadata = metadata


def finish_mapping(row: ChangeResult, status: str, now: datetime, *, message: str | None = None,
                   error_code: str | None = None, metadata: dict | None = None) -> None:
    row.mapping_status = status
    row.mapping_message = message
    row.status = row.phase = "SUCCEEDED" if status == "SUCCEEDED" else "FAILED"
    row.heartbeat_at = now
    if row.completed_at is None:
        row.completed_at = now
    row.error_http_status = 409 if error_code is not None else None
    row.error_code = error_code
    row.error_message = message
    row.error_data = {"retryable": False} if error_code is not None else None
    if metadata is not None:
        row.artifact_metadata = metadata
