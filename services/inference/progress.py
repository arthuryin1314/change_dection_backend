from sqlalchemy.ext.asyncio import AsyncSession

from crud.inference.worker_status import WorkerAvailability, get_availability
from models.inference_jobs import InferenceJob
from schemas.inference.progress import InferenceWaitReason


def wait_reason(
    task_status: str | None, execution_stage: str | None, availability: WorkerAvailability,
) -> InferenceWaitReason | None:
    if task_status not in ("QUEUED", "RUNNING"):
        return None
    if availability != "ONLINE":
        return availability
    if execution_stage == "RECOVERING":
        return "VERIFYING"
    return "QUEUED" if task_status == "QUEUED" else None


async def get_wait_reason(db: AsyncSession, job: InferenceJob) -> InferenceWaitReason | None:
    if job.status not in ("QUEUED", "RUNNING"):
        return None
    return wait_reason(job.status, job.execution_stage, await get_availability(db))
