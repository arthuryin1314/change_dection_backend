from collections.abc import Sequence
from datetime import datetime, timezone
from typing import NamedTuple
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob


class ClassificationProgress(NamedTuple):
    status: str
    task_status: str | None
    execution_stage: str | None
    failure_code: str | None
    record: ClassificationResult | None = None


def _classification_job_reference():
    return or_(InferenceJob.id == ClassificationResult.inference_job_id, and_(
        ClassificationResult.inference_job_id.is_(None), InferenceJob.result_id == ClassificationResult.id,
    ))


async def get_classification_job(db: AsyncSession, result_id: str, *, lock: bool = False) -> InferenceJob | None:
    query = (select(InferenceJob).join(ClassificationResult, _classification_job_reference())
             .where(ClassificationResult.id == result_id))
    if lock:
        query = query.with_for_update(of=InferenceJob).execution_options(populate_existing=True)
    return await db.scalar(query)


async def get_classification_progress(
    db: AsyncSession, user_id: int, result_ids: set[str],
) -> dict[str, ClassificationProgress]:
    if not result_ids:
        return {}
    rows = await db.execute(
        select(
            ClassificationResult, InferenceJob.status, InferenceJob.execution_stage,
            InferenceJob.failure["code"].as_string(),
        )
        .outerjoin(InferenceJob, _classification_job_reference())
        .where(ClassificationResult.user_id == user_id, ClassificationResult.id.in_(result_ids))
    )
    return {record.id: ClassificationProgress(record.status, task_status, stage, code, record)
            for record, task_status, stage, code in rows}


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
    job.execution_stage = "PREPARING" if job.result_id is not None else None
    job.container_name, job.worker_id, job.gpu_devices = container_name, worker_id, gpu_devices


async def mark_inference_started(db: AsyncSession, job_id: str, *, worker_id: str, container_name: str) -> bool:
    claimed = await db.scalar(update(InferenceJob).where(
        InferenceJob.id == job_id,
        InferenceJob.status == "RUNNING",
        InferenceJob.worker_id == worker_id,
        InferenceJob.container_name == container_name,
        InferenceJob.execution_stage == "PREPARING",
    ).values(execution_stage="INFERENCING").returning(InferenceJob.id))
    return claimed is not None


async def list_unfinished_jobs(db: AsyncSession, *, excluding_job_id: str | None = None) -> Sequence[InferenceJob]:
    query = select(InferenceJob).where(InferenceJob.status != "QUEUED", InferenceJob.finished_at.is_(None))
    if excluding_job_id is not None:
        query = query.where(InferenceJob.id != excluding_job_id)
    return (await db.scalars(query)).all()
