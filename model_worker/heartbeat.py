import asyncio
from contextlib import asynccontextmanager, suppress
import logging

from asyncpg import PostgresError
from sqlalchemy.exc import SQLAlchemyError

from crud.inference.worker_status import delete_inactive_workers, record_heartbeat, record_worker_stop
from model_worker.runtime import DockerRuntime, RuntimeFailure
from models.inference_worker_status import WorkerGpuProfile, WorkerKind


logger = logging.getLogger(__name__)
HEARTBEAT_INTERVAL_SECONDS = 2


async def _refresh(sessions, worker_id: str, kind: WorkerKind, profiles: list[WorkerGpuProfile]) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        try:
            async with sessions() as db:
                await record_heartbeat(db, worker_id, kind, profiles)
                await db.commit()
        except (OSError, PostgresError, SQLAlchemyError) as error:
            logger.warning("更新执行服务心跳失败 worker=%s type=%s error=%s", worker_id, kind, type(error).__name__)


@asynccontextmanager
async def worker_heartbeat(sessions, worker_id: str, *, runtime: DockerRuntime, kind: WorkerKind = "inference"):
    try:
        profiles = await asyncio.to_thread(runtime.gpu_queue_profiles)
    except (OSError, RuntimeFailure, ValueError, KeyError) as error:
        logger.warning("无法读取执行服务的 GPU 队列配置 worker=%s type=%s error=%s", worker_id, kind, error)
        profiles = []
    async with sessions() as db:
        await delete_inactive_workers(db, kind)
        await record_heartbeat(db, worker_id, kind, profiles)
        await db.commit()
    task = asyncio.create_task(_refresh(sessions, worker_id, kind, profiles))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        try:
            async with sessions() as db:
                await record_worker_stop(db, worker_id)
                await db.commit()
        except (OSError, PostgresError, SQLAlchemyError) as error:
            logger.warning("记录执行服务停止失败，等待心跳过期 worker=%s type=%s error=%s",
                           worker_id, kind, type(error).__name__)
