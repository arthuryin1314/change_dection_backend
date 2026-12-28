from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from crud.inference.jobs import add_job
from models.binary_change_results import BinaryAreaSummary, BinaryArtifactMetadata, BinaryChangeResult
from models.inference_jobs import InferenceJob


def _owner_tasks(user_id: int):
    return select(BinaryChangeResult, InferenceJob).join(
        InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
    ).where(BinaryChangeResult.user_id == user_id)


async def get_for_owner(
    db: AsyncSession, user_id: int, task_id: str, *, lock: bool = False,
) -> tuple[BinaryChangeResult, InferenceJob] | None:
    query = _owner_tasks(user_id).where(BinaryChangeResult.id == task_id)
    if lock:
        query = query.with_for_update(of=InferenceJob)
    task = (await db.execute(query)).one_or_none()
    return (task[0], task[1]) if task is not None else None


async def list_succeeded(db: AsyncSession, user_id: int, *, offset: int, limit: int):
    query = _owner_tasks(user_id).where(InferenceJob.status == "SUCCEEDED")
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    tasks = (await db.execute(query.order_by(InferenceJob.finished_at.desc(), BinaryChangeResult.id.desc())
                              .limit(limit).offset(offset))).all()
    return tasks, total


async def get_inference_result(db: AsyncSession, result_id: str) -> BinaryChangeResult | None:
    return await db.get(BinaryChangeResult, result_id)


def save_inference_artifact(row: BinaryChangeResult, artifact: BinaryArtifactMetadata) -> None:
    row.artifact = artifact


async def backfill_result_areas(
    db: AsyncSession, task_id: str, artifact: BinaryArtifactMetadata, areas: BinaryAreaSummary,
) -> None:
    await db.execute(update(BinaryChangeResult).where(
        BinaryChangeResult.id == task_id,
        BinaryChangeResult.artifact["sha256"].as_string() == artifact["sha256"],
        BinaryChangeResult.artifact["areas"].as_string().is_(None),
    ).values(artifact={**artifact, "areas": areas}).execution_options(synchronize_session=False))


async def lock_task_by_identity(
    db: AsyncSession, user_id: int, identity: str,
) -> tuple[BinaryChangeResult, InferenceJob] | None:
    row = await db.scalar(select(BinaryChangeResult).where(
        BinaryChangeResult.user_id == user_id, BinaryChangeResult.identity_sha256 == identity,
    ).with_for_update())
    if row is None:
        return None
    job = (await db.execute(select(InferenceJob).where(InferenceJob.binary_result_id == row.id))).scalar_one()
    return row, job


def add_task(
    db: AsyncSession, user_id: int, identity: str, inputs: list[dict], model: dict,
) -> tuple[BinaryChangeResult, InferenceJob]:
    row = BinaryChangeResult(id=uuid4().hex, user_id=user_id, identity_sha256=identity, inputs=inputs, model=model)
    db.add(row)
    job = add_job(db, model["version_id"], inputs[0]["path"], binary_result_id=row.id)
    return row, job


def requeue_task(row: BinaryChangeResult, job: InferenceJob, inputs: list[dict], version_id: int) -> None:
    row.inputs, row.artifact = inputs, None
    job.requeue(version_id=version_id, image_path=inputs[0]["path"])


async def has_unfinished_binary_tasks(db: AsyncSession, user_id: int) -> bool:
    task_id = await db.scalar(select(InferenceJob.id).join(
        BinaryChangeResult, BinaryChangeResult.id == InferenceJob.binary_result_id,
    ).where(
        BinaryChangeResult.user_id == user_id, InferenceJob.finished_at.is_(None),
    ).limit(1))
    return task_id is not None


async def binary_result_ids_for_owner(db: AsyncSession, user_id: int) -> tuple[str, ...]:
    return tuple(await db.scalars(select(BinaryChangeResult.id).where(BinaryChangeResult.user_id == user_id)))
