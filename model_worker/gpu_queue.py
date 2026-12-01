"""One PostgreSQL session advisory lock per GPU, shared by both workers."""
from contextlib import asynccontextmanager
import hashlib

from sqlalchemy import select, text
from models.inference_jobs import InferenceJob
from models.system_models import ModelBuildAttempt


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
                    if await connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": gpu_lock_key(device)}):
                        if check_occupancy and await self._occupied(db, device):
                            await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": gpu_lock_key(device)})
                            continue
                        owned.append(device)
                yield owned if len(owned) == count else None
            finally:
                for device in owned:
                    await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": gpu_lock_key(device)})

    @staticmethod
    async def _occupied(db, device):
        jobs = (await db.scalars(select(InferenceJob).where(InferenceJob.finished_at.is_(None),
                                                           InferenceJob.status != "QUEUED"))).all()
        if any(device in job.gpu_devices for job in jobs):
            return True
        attempts = (await db.scalars(select(ModelBuildAttempt).where(ModelBuildAttempt.finished_at.is_(None)))).all()
        return any(attempt.result is not None and "gpu_devices" in attempt.result
                   and device in attempt.result["gpu_devices"] for attempt in attempts)
