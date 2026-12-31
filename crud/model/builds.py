from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.system_models import ModelBuildAttempt, ModelValidationOperation, SystemModelVersion


async def list_build_attempts(db: AsyncSession, version_id: int) -> Sequence[ModelBuildAttempt]:
    return (await db.scalars(select(ModelBuildAttempt).where(
        ModelBuildAttempt.version_id == version_id,
    ).order_by(ModelBuildAttempt.id.desc()))).all()


async def list_unfinished_attempts(db: AsyncSession) -> Sequence[ModelBuildAttempt]:
    return (await db.scalars(select(ModelBuildAttempt).where(ModelBuildAttempt.finished_at.is_(None)))).all()


async def count_unfinished_attempts(db: AsyncSession, version_ids: list[int]) -> dict[int, int]:
    counts = await db.execute(select(ModelBuildAttempt.version_id, func.count()).where(
        ModelBuildAttempt.version_id.in_(version_ids), ModelBuildAttempt.finished_at.is_(None),
    ).group_by(ModelBuildAttempt.version_id))
    return dict(counts.tuples().all())


async def has_unfinished_attempt(db: AsyncSession, version_id: int | None = None) -> bool:
    query = select(ModelBuildAttempt.id).where(ModelBuildAttempt.finished_at.is_(None))
    if version_id is not None:
        query = query.where(ModelBuildAttempt.version_id == version_id)
    return (await db.scalar(query.limit(1))) is not None


async def lock_next_queued_version(db: AsyncSession) -> SystemModelVersion | None:
    version, operation = SystemModelVersion, ModelValidationOperation
    head = (select(version.id).outerjoin(operation, and_(operation.version_id == version.id, operation.attempt_id.is_(None)))
            .where(version.status == "UPLOADING", version.package_sha256.is_not(None))
            .order_by(func.coalesce(operation.accepted_at, version.created_at), version.id).limit(1).scalar_subquery())
    return await db.scalar(select(version).where(version.id == head, version.status == "UPLOADING")
                           .with_for_update(skip_locked=True))


async def list_earlier_gpu_versions(db: AsyncSession, accepted_at: datetime) -> list[tuple[SystemModelVersion, str | None]]:
    version, attempt, operation = SystemModelVersion, ModelBuildAttempt, ModelValidationOperation
    pinned_digest = _pinned_image_digest_query(version.id).correlate(version).scalar_subquery()
    query = (select(version, pinned_digest)
             .outerjoin(attempt, and_(attempt.version_id == version.id, attempt.finished_at.is_(None)))
             .outerjoin(operation, and_(operation.version_id == version.id,
                                       operation.attempt_id.is_not_distinct_from(attempt.id)))
             .where(func.coalesce(operation.accepted_at, version.created_at) < accepted_at,
                    version.resource_requirements["gpu_count"].as_integer() > 0,
                    or_(and_(version.status == "UPLOADING", version.package_sha256.is_not(None)),
                        and_(version.status.in_(("BUILDING", "VALIDATING")), attempt.id.is_not(None),
                             attempt.result["gpu_devices"].is_(None)))))
    return [(model_version, digest) for model_version, digest in await db.execute(query)]


def add_build_attempt(db: AsyncSession, attempt: ModelBuildAttempt) -> None:
    db.add(attempt)


async def get_build_attempt(db: AsyncSession, attempt_id: int) -> ModelBuildAttempt:
    return await db.get_one(ModelBuildAttempt, attempt_id)


async def get_attempt_version(db: AsyncSession, attempt: ModelBuildAttempt) -> SystemModelVersion:
    return await db.get_one(SystemModelVersion, attempt.version_id)


async def get_pinned_image_digest(db: AsyncSession, version_id: int) -> str | None:
    return await db.scalar(_pinned_image_digest_query(version_id))


def _pinned_image_digest_query(version_id):
    return select(ModelBuildAttempt.image_digest).where(
        ModelBuildAttempt.version_id == version_id, ModelBuildAttempt.image_digest.is_not(None),
    ).order_by(ModelBuildAttempt.id).limit(1)
