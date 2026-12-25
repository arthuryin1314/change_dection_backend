from collections.abc import Sequence

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.notifications import NotificationOperation
from models.system_models import ModelBuildAttempt, ModelValidationOperation, SystemModelVersion


def add_validation_operation(db: AsyncSession, operation: ModelValidationOperation) -> None:
    db.add(operation)


async def get_queued_operation(db: AsyncSession, version_id: int) -> ModelValidationOperation | None:
    query = select(ModelValidationOperation).where(
        ModelValidationOperation.version_id == version_id,
        ModelValidationOperation.attempt_id.is_(None),
    )
    return (await db.execute(query)).scalar_one_or_none()


async def find_attempt_operation(db: AsyncSession, attempt_id: int) -> ModelValidationOperation | None:
    query = select(ModelValidationOperation).where(ModelValidationOperation.attempt_id == attempt_id)
    return (await db.execute(query)).scalar_one_or_none()


async def list_finished_attempts_missing_registration(
    db: AsyncSession, operation_type: str,
) -> Sequence[tuple[ModelBuildAttempt, SystemModelVersion]]:
    query = select(ModelBuildAttempt, SystemModelVersion).join(
        SystemModelVersion, SystemModelVersion.id == ModelBuildAttempt.version_id,
    ).join(
        ModelValidationOperation, ModelValidationOperation.attempt_id == ModelBuildAttempt.id,
    ).outerjoin(NotificationOperation, and_(
        NotificationOperation.operation_type == operation_type,
        NotificationOperation.operation_id == ModelValidationOperation.operation_id,
    )).where(
        ModelBuildAttempt.stage.in_(("AVAILABLE", "FAILED")),
        ModelValidationOperation.initiator_id.is_not(None),
        NotificationOperation.operation_id.is_(None),
    ).order_by(ModelBuildAttempt.id)
    candidates = await db.execute(query)
    return [(attempt, version) for attempt, version in candidates]
