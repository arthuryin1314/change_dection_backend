"""One PostgreSQL session advisory lock per GPU, shared by both workers."""
from contextlib import asynccontextmanager
import hashlib

from crud.inference.jobs import list_unfinished_jobs
from crud.inference.locks import release_advisory_lock, try_advisory_lock
from crud.model.builds import list_unfinished_attempts


def gpu_lock_key(device):
    return int.from_bytes(hashlib.sha256(("rs-gpu:" + device).encode()).digest()[:8], "big", signed=True)


class GpuPool:
    def __init__(self, sessions):
        self.sessions = sessions

    @asynccontextmanager
    async def acquire(self, candidates, count, *, check_occupancy=True):
        # Keep the session connection pinned until every container is gone.
        # Rollback/commit cannot release a session-level advisory lock.
        async with self.sessions() as db:
            connection = await db.connection()
            owned = []
            try:
                for device in candidates:
                    if len(owned) == count:
                        break
                    if await try_advisory_lock(connection, gpu_lock_key(device)):
                        if check_occupancy and await self._occupied(db, device):
                            await release_advisory_lock(connection, gpu_lock_key(device))
                            continue
                        owned.append(device)
                yield owned if len(owned) == count else None
            finally:
                for device in owned:
                    await release_advisory_lock(connection, gpu_lock_key(device))

    @staticmethod
    async def _occupied(db, device):
        jobs = await list_unfinished_jobs(db)
        if any(device in job.gpu_devices for job in jobs):
            return True
        attempts = await list_unfinished_attempts(db)
        return any(attempt.result is not None and "gpu_devices" in attempt.result
                   and device in attempt.result["gpu_devices"] for attempt in attempts)
