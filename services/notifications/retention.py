import asyncio
import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.notifications.inbox import delete_expired_read


logger = logging.getLogger(__name__)
RETENTION_CHECK_INTERVAL = 24 * 60 * 60


async def run_retention_cleanup(sessions: async_sessionmaker[AsyncSession]) -> None:
    while True:
        try:
            async with sessions.begin() as db:
                await delete_expired_read(db)
        except SQLAlchemyError:
            logger.exception("清理到期已读消息失败")
        await asyncio.sleep(RETENTION_CHECK_INTERVAL)
