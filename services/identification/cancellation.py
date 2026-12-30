"""Release unneeded records in a locked, queued classification job."""

from datetime import datetime
from pathlib import Path
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.change import results as comparisons
from crud.identification import results as identifications
from crud.image.records import get_image_by_id
from crud.personal_tasks.attempts import active_identification_results
from models.inference_jobs import InferenceJob


async def release_classification_users(db: AsyncSession, user_id: int, job: InferenceJob, now: datetime) -> None:
    records = await identifications.pending_job_records(db, job)
    result_ids = {record.id for record in records}
    users = await active_identification_results(db, user_id, result_ids)
    users |= await comparisons.list_classification_sources_in_use(db, user_id, result_ids, processing_only=True)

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
