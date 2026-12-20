from datetime import datetime

from crud.identification.results import expire_processing_results_without_job


async def recover_expired_processing_results(session_factory, *, now: datetime) -> int:
    async with session_factory() as session:
        expired = await expire_processing_results_without_job(session, now=now)
        await session.commit()
        return expired
