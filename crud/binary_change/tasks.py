from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModel, SystemModelVersion
from models.users import User


def _owner_tasks(user_id: int):
    return select(BinaryChangeResult, InferenceJob).join(
        InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
    ).where(BinaryChangeResult.user_id == user_id)


async def get_for_owner(db: AsyncSession, user_id: int, task_id: str) -> tuple[BinaryChangeResult, InferenceJob] | None:
    task = (await db.execute(_owner_tasks(user_id).where(BinaryChangeResult.id == task_id))).one_or_none()
    return (task[0], task[1]) if task is not None else None


async def list_succeeded(db: AsyncSession, user_id: int, *, offset: int, limit: int):
    query = _owner_tasks(user_id).where(InferenceJob.status == "SUCCEEDED")
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    tasks = (await db.execute(query.order_by(InferenceJob.finished_at.desc(), BinaryChangeResult.id.desc())
                              .limit(limit).offset(offset))).all()
    return tasks, total


async def lock_owner(db: AsyncSession, user_id: int) -> int | None:
    return await db.scalar(select(User.id).where(User.id == user_id).with_for_update(read=True, key_share=True))


async def lock_model_and_get_production(
    db: AsyncSession, model_id: int,
) -> tuple[SystemModel | None, SystemModelVersion | None]:
    model = await db.scalar(select(SystemModel).where(SystemModel.id == model_id).with_for_update())
    if model is None or model.production_version_id is None:
        return model, None
    return model, await db.get(SystemModelVersion, model.production_version_id)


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
    job = InferenceJob(
        id=uuid4().hex, binary_result_id=row.id, version_id=model["version_id"],
        image_path=inputs[0]["path"], status="QUEUED",
    )
    db.add(row)
    db.add(job)
    return row, job


async def delete_task(db: AsyncSession, row: BinaryChangeResult) -> None:
    await db.delete(row)
    await db.flush()


def requeue_task(row: BinaryChangeResult, job: InferenceJob, inputs: list[dict], version_id: int) -> None:
    row.inputs, row.artifact = inputs, None
    job.requeue(version_id=version_id, image_path=inputs[0]["path"])
    job.container_name, job.worker_id, job.gpu_devices = None, None, []


async def has_unfinished_binary_tasks(db: AsyncSession, user_id: int) -> bool:
    task_id = await db.scalar(select(InferenceJob.id).join(
        BinaryChangeResult, BinaryChangeResult.id == InferenceJob.binary_result_id,
    ).where(
        BinaryChangeResult.user_id == user_id, InferenceJob.finished_at.is_(None),
    ).limit(1))
    return task_id is not None


async def binary_result_ids_for_owner(db: AsyncSession, user_id: int) -> tuple[str, ...]:
    return tuple(await db.scalars(select(BinaryChangeResult.id).where(BinaryChangeResult.user_id == user_id)))
