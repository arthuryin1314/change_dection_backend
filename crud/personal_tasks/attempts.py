from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.classification_results import ClassificationResult
from models.personal_tasks import PersonalTask, PersonalTaskAttempt, TaskKind


async def find_task_for_result(db: AsyncSession, user_id: int, kind: TaskKind, business_id: str) -> PersonalTask | None:
    return await db.scalar(select(PersonalTask).join(PersonalTaskAttempt).where(
        PersonalTask.user_id == user_id, PersonalTask.kind == kind, PersonalTaskAttempt.business_id == business_id,
    ).limit(1))


async def find_identification_retry(db: AsyncSession, row: ClassificationResult) -> PersonalTask | None:
    return await db.scalar(select(PersonalTask).join(PersonalTaskAttempt, and_(
        PersonalTaskAttempt.task_id == PersonalTask.id,
        PersonalTaskAttempt.attempt_no == PersonalTask.current_attempt_no,
    )).join(ClassificationResult, ClassificationResult.id == PersonalTaskAttempt.business_id).where(
        PersonalTask.user_id == row.user_id, PersonalTask.kind == "identification",
        PersonalTask.legacy_unverified.is_(False), PersonalTaskAttempt.status.in_(("FAILED", "TIMEOUT")),
        ClassificationResult.user_id == row.user_id, ClassificationResult.source_image_id == row.source_image_id,
        ClassificationResult.identity_sha256 == row.identity_sha256,
    ).order_by(PersonalTaskAttempt.finished_at.desc(), PersonalTask.id.desc()).limit(1))


def pending_attempts(
    *,
    inference_job_id: str | None = None, comparison_id: int | None = None,
):
    statement = select(PersonalTaskAttempt, PersonalTask).join(PersonalTask).where(PersonalTaskAttempt.status == "PROCESSING")
    if inference_job_id is not None:
        return statement.where(PersonalTaskAttempt.inference_job_id == inference_job_id)
    return statement.where(
        PersonalTaskAttempt.business_id == str(comparison_id), PersonalTask.kind == "classification_change",
    )
