"""Release unneeded records in a locked, queued classification job."""

from datetime import datetime
from pathlib import Path
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.change import results as comparisons
from crud.identification import results as identifications
from crud.image.records import get_image_by_id
from crud.personal_tasks.attempts import active_identification_results
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob


async def _classification_users(
    db: AsyncSession, user_id: int, job: InferenceJob, *, record_status: str = "PROCESSING",
) -> tuple[list[ClassificationResult], set[str]]:
    records = await identifications.pending_job_records(db, job, status=record_status)
    result_ids = {record.id for record in records}
    users = await active_identification_results(db, user_id, result_ids)
    users |= await comparisons.list_classification_sources_in_use(db, user_id, result_ids, processing_only=True)
    return records, users


async def release_classification_users(db: AsyncSession, user_id: int, job: InferenceJob, now: datetime) -> None:
    records, users = await _classification_users(db, user_id, job)

    if not users:
        job.cancel_queued(now)
    elif job.result_id not in users:
        primary = next(record for record in records if record.id == job.result_id)
        replacement = min((record for record in records if record.id in users), key=lambda record: record.id)
        image_id = cast(int | None, replacement.source_image_id)
        image = await get_image_by_id(db, image_id, user_id) if image_id is not None else None
        if image is not None and image.img_path:
            job.result_id, job.image_path = replacement.id, str(Path(image.img_path).resolve())
            if job.classification_repair is not None:
                identifications.share_inference_output(replacement, primary)
        else:
            # Historical references may lack their original path. Keep the input the Worker can verify.
            users.add(primary.id)

    for record in records:
        if record.id not in users:
            record.status, record.completed_at = "CANCELLED", now
            if users:
                record.inference_job_id = None


async def stop_classification_if_unused(
    db: AsyncSession, user_id: int, job: InferenceJob, now: datetime,
) -> bool:
    """Keep the worker's original target while any live task shares this calculation."""
    if job.has_failed:
        _, users = await _classification_users(db, user_id, job, record_status="FAILED")
        return bool(users)
    records, users = await _classification_users(db, user_id, job)
    if not users:
        if job.can_cancel_queued:
            job.cancel_queued(now)
        elif job.can_request_stop:
            job.request_stop(now)

    for record in records:
        if record.id in users or (users and record.id == job.result_id):
            continue
        if job.status == "STOPPING":
            record.status = "STOPPING"
        else:
            record.status, record.completed_at = "STOPPED", now
            if users:
                record.inference_job_id = None
    return bool(users)
