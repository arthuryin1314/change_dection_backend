from collections.abc import Sequence
from datetime import datetime, timezone
from typing import NamedTuple
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModelVersion


class ClassificationProgress(NamedTuple):
    status: str
    task_status: str | None
    execution_stage: str | None
    failure_code: str | None
    record: ClassificationResult | None = None
    job: InferenceJob | None = None
    job_user_id: int | None = None
    job_identity_sha256: str | None = None
    required_gpu_count: int | None = None


QUEUE_ORDER = (InferenceJob.created_at, InferenceJob.id)


def classification_job_reference(result=ClassificationResult, job=InferenceJob):
    return or_(job.id == result.inference_job_id, and_(
        result.inference_job_id.is_(None), job.result_id == result.id,
    ))


async def get_classification_job(db: AsyncSession, result_id: str, *, lock: bool = False) -> InferenceJob | None:
    query = (select(InferenceJob).join(ClassificationResult, classification_job_reference())
             .where(ClassificationResult.id == result_id))
    if lock:
        query = query.with_for_update(of=InferenceJob).execution_options(populate_existing=True)
    return await db.scalar(query)


async def get_queue_position(db: AsyncSession, job: InferenceJob) -> int | None:
    if job.status != "QUEUED":
        return None
    count = await db.scalar(select(func.count()).select_from(InferenceJob).where(
        InferenceJob.status == "QUEUED", tuple_(*QUEUE_ORDER) < (job.created_at, job.id),
    ))
    assert count is not None
    return count + 1


async def cleanup_is_pending(db: AsyncSession, job_id: str) -> bool:
    return await db.scalar(select(InferenceJob.id).where(
        InferenceJob.id == job_id, InferenceJob.status.in_(("FAILED", "TIMEOUT")), InferenceJob.finished_at.is_(None),
    )) is not None


async def get_classification_progress(
    db: AsyncSession, user_id: int, result_ids: set[str],
) -> dict[str, ClassificationProgress]:
    if not result_ids:
        return {}
    job_result = aliased(ClassificationResult)
    rows = await db.execute(
        select(
            ClassificationResult, InferenceJob, job_result.user_id, job_result.identity_sha256,
            SystemModelVersion.resource_requirements["gpu_count"].as_integer(),
        )
        .outerjoin(InferenceJob, classification_job_reference())
        .outerjoin(job_result, InferenceJob.result_id == job_result.id)
        .outerjoin(SystemModelVersion, InferenceJob.version_id == SystemModelVersion.id)
        .where(ClassificationResult.user_id == user_id, ClassificationResult.id.in_(result_ids))
    )
    return {
        record.id: ClassificationProgress(
            record.status, job.status if job else None, job.execution_stage if job else None,
            job.failure.get("code") if job and job.failure else None, record, job, job_owner, job_identity, gpu_count,
        )
        for record, job, job_owner, job_identity, gpu_count in rows
    }


def add_job(
    db: AsyncSession, version_id: int, image_path: str, *,
    result_id: str | None = None, binary_result_id: str | None = None, binary_repair_id: str | None = None,
) -> InferenceJob:
    job = InferenceJob(
        id=uuid4().hex, result_id=result_id, binary_result_id=binary_result_id, binary_repair_id=binary_repair_id,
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


async def get_attempt_status(db: AsyncSession, job_id: str, *, worker_id: str, container_name: str) -> str | None:
    return await db.scalar(select(InferenceJob.status).where(
        InferenceJob.id == job_id,
        InferenceJob.worker_id == worker_id,
        InferenceJob.container_name == container_name,
    ))


async def lock_jobs(db: AsyncSession, job_ids: set[str]) -> dict[str, InferenceJob]:
    jobs = await db.scalars(select(InferenceJob).where(InferenceJob.id.in_(job_ids)).order_by(InferenceJob.id)
                            .with_for_update().execution_options(populate_existing=True))
    return {job.id: job for job in jobs}


async def lock_next_queued_job(db: AsyncSession) -> InferenceJob | None:
    head = (select(InferenceJob.id).where(InferenceJob.status == "QUEUED")
            .order_by(*QUEUE_ORDER).limit(1).scalar_subquery())
    # A cancellation can temporarily lock a shared job that will stay at the head.
    return await db.scalar(select(InferenceJob).where(InferenceJob.id == head, InferenceJob.status == "QUEUED")
                           .with_for_update(skip_locked=True))


def start_job(job: InferenceJob, *, container_name: str, worker_id: str, gpu_devices: list[str],
              runtime_identity: dict | None = None) -> None:
    job.status, job.started_at = "RUNNING", datetime.now(timezone.utc)
    job.execution_stage = "PREPARING" if job.result_id is not None else None
    job.last_execution_stage = job.execution_stage
    job.container_name, job.worker_id, job.gpu_devices = container_name, worker_id, gpu_devices
    job.runtime_identity = runtime_identity


async def mark_inference_started(db: AsyncSession, job_id: str, *, worker_id: str, container_name: str) -> bool:
    claimed = await db.scalar(update(InferenceJob).where(
        InferenceJob.id == job_id,
        InferenceJob.status == "RUNNING",
        InferenceJob.worker_id == worker_id,
        InferenceJob.container_name == container_name,
        InferenceJob.execution_stage == "PREPARING",
    ).values(execution_stage="INFERENCING", last_execution_stage="INFERENCING").returning(InferenceJob.id))
    return claimed is not None


async def list_unfinished_jobs(db: AsyncSession, *, excluding_job_id: str | None = None) -> Sequence[InferenceJob]:
    query = select(InferenceJob).where(InferenceJob.status != "QUEUED", InferenceJob.finished_at.is_(None))
    if excluding_job_id is not None:
        query = query.where(InferenceJob.id != excluding_job_id)
    return (await db.scalars(query)).all()


async def list_earlier_gpu_versions(db: AsyncSession, accepted_at: datetime) -> list[tuple[SystemModelVersion, str | None]]:
    earlier_versions = select(InferenceJob.version_id).where(
        InferenceJob.status == "QUEUED", InferenceJob.created_at <= accepted_at,
    )
    versions = await db.scalars(select(SystemModelVersion).where(
        SystemModelVersion.id.in_(earlier_versions), SystemModelVersion.resource_requirements["gpu_count"].as_integer() > 0,
    ))
    return [(version, version.image_digest) for version in versions]
