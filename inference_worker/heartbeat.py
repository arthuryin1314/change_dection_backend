import asyncio
from contextlib import asynccontextmanager, suppress
import logging

from asyncpg import PostgresError
from sqlalchemy.exc import SQLAlchemyError

from crud.inference.worker_status import delete_inactive_workers, record_heartbeat, record_worker_stop


logger = logging.getLogger(__name__)
HEARTBEAT_INTERVAL_SECONDS = 2


async def _refresh(sessions, worker_id: str) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        try:
            async with sessions() as db:
                await record_heartbeat(db, worker_id)
                await db.commit()
        except (OSError, PostgresError, SQLAlchemyError) as error:
            logger.warning("更新推理服务心跳失败 worker=%s error=%s", worker_id, type(error).__name__)


@asynccontextmanager
async def worker_heartbeat(sessions, worker_id: str):
    async with sessions() as db:
        await delete_inactive_workers(db)
        await record_heartbeat(db, worker_id)
        await db.commit()
    task = asyncio.create_task(_refresh(sessions, worker_id))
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
            logger.warning("记录推理服务停止失败，等待心跳过期 worker=%s error=%s", worker_id, type(error).__name__)
