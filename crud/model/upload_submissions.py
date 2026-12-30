from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.system_models import ModelUploadSubmission, SystemModelVersion


async def get_upload_submission(
    db: AsyncSession, initiator_id: int, submission_id: UUID,
) -> tuple[ModelUploadSubmission, SystemModelVersion | None] | None:
    result = await db.execute(
        select(ModelUploadSubmission, SystemModelVersion)
        .outerjoin(SystemModelVersion, ModelUploadSubmission.version_id == SystemModelVersion.id)
        .where(ModelUploadSubmission.initiator_id == initiator_id, ModelUploadSubmission.submission_id == submission_id)
    )
    row = result.one_or_none()
    return (row[0], row[1]) if row is not None else None


def add_upload_submission(db: AsyncSession, submission: ModelUploadSubmission) -> None:
    db.add(submission)
