from collections.abc import Sequence
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.inference_jobs import InferenceJob


async def get_classification_job(db: AsyncSession, result_id: str) -> InferenceJob | None:
    return await db.scalar(select(InferenceJob).where(InferenceJob.result_id == result_id))


def add_job(
    db: AsyncSession, version_id: int, image_path: str, *,
    result_id: str | None = None, binary_result_id: str | None = None,
) -> InferenceJob:
    job = InferenceJob(
        id=uuid4().hex, result_id=result_id, binary_result_id=binary_result_id,
        version_id=version_id, image_path=image_path, status="QUEUED",
    )
    db.add(job)
    return job


async def list_recoverable_job_ids(db: AsyncSession) -> Sequence[str]:
    return (await db.scalars(select(InferenceJob.id).where(
        InferenceJob.status != "QUEUED", InferenceJob.finished_at.is_(None),
    ))).all()


async def lock_job(db: AsyncSession, job_id: str, *, refresh: bool = False) -> InferenceJob | None:
    return await db.scalar(select(InferenceJob).where(InferenceJob.id == job_id)
                           .with_for_update().execution_options(populate_existing=refresh))


async def lock_next_queued_job(db: AsyncSession) -> InferenceJob | None:
    return await db.scalar(select(InferenceJob).where(InferenceJob.status == "QUEUED")
                           .order_by(InferenceJob.created_at, InferenceJob.id).with_for_update(skip_locked=True).limit(1))


def start_job(job: InferenceJob, *, container_name: str, worker_id: str, gpu_devices: list[str]) -> None:
    job.status, job.started_at = "RUNNING", datetime.now(timezone.utc)
    job.container_name, job.worker_id, job.gpu_devices = container_name, worker_id, gpu_devices


async def list_unfinished_jobs(db: AsyncSession, *, excluding_job_id: str | None = None) -> Sequence[InferenceJob]:
    query = select(InferenceJob).where(InferenceJob.status != "QUEUED", InferenceJob.finished_at.is_(None))
    if excluding_job_id is not None:
        query = query.where(InferenceJob.id != excluding_job_id)
    return (await db.scalars(query)).all()
