from datetime import timedelta
from typing import Literal

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.inference_worker_status import InferenceWorkerStatus, WorkerGpuProfile, WorkerKind


HEARTBEAT_STALE_AFTER = timedelta(seconds=10)
WorkerAvailability = Literal["ONLINE", "WORKER_OFFLINE", "WORKER_UNRESPONSIVE"]


async def delete_inactive_workers(db: AsyncSession, kind: WorkerKind = "inference") -> None:
    status = InferenceWorkerStatus
    await db.execute(delete(status).where(
        status.worker_kind == kind,
        status.stopped | (status.heartbeat_at < func.clock_timestamp() - HEARTBEAT_STALE_AFTER),
    ))


async def record_heartbeat(
    db: AsyncSession, worker_id: str, kind: WorkerKind = "inference", gpu_profiles: list[WorkerGpuProfile] | None = None,
) -> None:
    values = dict(heartbeat_at=func.clock_timestamp(), stopped=False, worker_kind=kind, gpu_profiles=gpu_profiles)
    heartbeat = insert(InferenceWorkerStatus).values(worker_id=worker_id, **values)
    await db.execute(heartbeat.on_conflict_do_update(index_elements=["worker_id"], set_=values))


async def record_worker_stop(db: AsyncSession, worker_id: str) -> None:
    await db.execute(update(InferenceWorkerStatus).where(InferenceWorkerStatus.worker_id == worker_id).values(
        heartbeat_at=func.clock_timestamp(), stopped=True,
    ))


def select_availability():
    status = InferenceWorkerStatus
    online = (~status.stopped) & (status.heartbeat_at >= func.statement_timestamp() - HEARTBEAT_STALE_AFTER)
    latest = select(case(
        (status.stopped, "WORKER_OFFLINE"), (online, "ONLINE"), else_="WORKER_UNRESPONSIVE",
    )).where(status.worker_kind == "inference").order_by(online.desc(), status.stopped, status.heartbeat_at.desc()).limit(1)
    return func.coalesce(latest.scalar_subquery(), "WORKER_OFFLINE")


async def get_availability(db: AsyncSession) -> WorkerAvailability:
    return (await db.execute(select(select_availability()))).scalar_one()


async def list_active_gpu_profiles(db: AsyncSession, kind: WorkerKind) -> list[WorkerGpuProfile]:
    status = InferenceWorkerStatus
    configurations = await db.scalars(select(status.gpu_profiles).where(
        status.worker_kind == kind, ~status.stopped,
        status.heartbeat_at >= func.statement_timestamp() - HEARTBEAT_STALE_AFTER,
    ))
    return [profile for profiles in configurations if profiles is not None for profile in profiles]
