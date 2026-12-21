from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.system_models import ModelBuildAttempt, SystemModelVersion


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
    return await db.scalar(select(SystemModelVersion).where(
        SystemModelVersion.status == "UPLOADING", SystemModelVersion.package_sha256.is_not(None),
    ).order_by(SystemModelVersion.id).with_for_update(skip_locked=True).limit(1))


def add_build_attempt(db: AsyncSession, attempt: ModelBuildAttempt) -> None:
    db.add(attempt)


async def get_build_attempt(db: AsyncSession, attempt_id: int) -> ModelBuildAttempt:
    return await db.get_one(ModelBuildAttempt, attempt_id)


async def get_attempt_version(db: AsyncSession, attempt: ModelBuildAttempt) -> SystemModelVersion:
    return await db.get_one(SystemModelVersion, attempt.version_id)


async def get_pinned_image_digest(db: AsyncSession, version_id: int) -> str | None:
    return await db.scalar(select(ModelBuildAttempt.image_digest).where(
        ModelBuildAttempt.version_id == version_id, ModelBuildAttempt.image_digest.is_not(None),
    ).order_by(ModelBuildAttempt.id).limit(1))
