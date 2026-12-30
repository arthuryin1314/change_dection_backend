"""Identify an accepted upload without inferring receipt from the model catalog."""
import hashlib
import json
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from crud.model import upload_submissions
from models.system_models import ModelUploadSubmission, SystemModelVersion
from schemas.model.contracts import MLModelUpdateRequest
from services.model.validation_notifications import lock_validation_initiator


class UploadSubmissionDeleted(LookupError):
    pass


class UploadSubmissionConflict(ValueError):
    pass


class UploadSubmissionNotAccepted(LookupError):
    pass


def upload_fingerprint(
    model_id: int | None, metadata: MLModelUpdateRequest | None, package_sha256: str,
) -> str:
    canonical = json.dumps({
        "model_id": model_id,
        "metadata": metadata.model_dump(mode="json") if metadata is not None else None,
        "package_sha256": package_sha256,
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def get_uploaded_version(
    db: AsyncSession, initiator_id: int, submission_id: UUID, *, request_fingerprint: str | None = None,
) -> SystemModelVersion | None:
    found = await upload_submissions.get_upload_submission(db, initiator_id, submission_id)
    if found is None:
        return None
    submission, version = found
    if version is None:
        if submission.request_fingerprint is None:
            raise UploadSubmissionNotAccepted("系统已确认这次提交未受理。请根据需要重新提交。")
        raise UploadSubmissionDeleted("这次提交对应的模型已删除。请回到模型仓库核对。")
    if request_fingerprint is not None and submission.request_fingerprint != request_fingerprint:
        raise UploadSubmissionConflict("提交编号已用于其他模型资料或模型包。请核对原提交后再操作。")
    return version


async def resolve_upload_submission(
    db: AsyncSession, initiator_id: int, submission_id: UUID,
) -> SystemModelVersion | None:
    """Serialize the final check with admission and account closure."""
    await lock_validation_initiator(db, initiator_id)
    try:
        version = await get_uploaded_version(db, initiator_id, submission_id)
    except UploadSubmissionNotAccepted:
        return None
    if version is not None:
        return version
    upload_submissions.add_upload_submission(db, ModelUploadSubmission(
        initiator_id=initiator_id, submission_id=submission_id,
    ))
    await db.commit()
    return None
