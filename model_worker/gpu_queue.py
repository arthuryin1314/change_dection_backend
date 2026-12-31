"""One PostgreSQL session advisory lock per GPU, shared by both workers."""
from contextlib import asynccontextmanager
from datetime import datetime
import hashlib

from crud.inference import jobs
from crud.inference.locks import release_advisory_lock, try_advisory_lock
from crud.inference.worker_status import list_active_worker_gpu_profiles
from crud.model import builds
from model_worker.config import RuntimeEnvironment
from models.inference_worker_status import WorkerKind
from schemas.model.manifest import Framework


def gpu_lock_key(device):
    return int.from_bytes(hashlib.sha256(("rs-gpu:" + device).encode()).digest()[:8], "big", signed=True)


class GpuPool:
    def __init__(self, sessions):
        self.sessions = sessions

    @asynccontextmanager
    async def acquire(self, candidates, count, *, check_occupancy=True,
                      request: tuple[WorkerKind, datetime] | None = None):
        # Keep the session connection pinned until every container is gone.
        # Rollback/commit cannot release a session-level advisory lock.
        async with self.sessions() as db:
            connection = await db.connection()
            owned: list[str] = []
            try:
                reserved = await self._earlier_candidates(db, *request) if request is not None and candidates else set()
                for device in candidates:
                    if len(owned) == count:
                        break
                    if device in reserved:
                        continue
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
        unfinished = await jobs.list_unfinished_jobs(db)
        if any(device in job.gpu_devices for job in unfinished):
            return True
        attempts = await builds.list_unfinished_attempts(db)
        return any(attempt.result is not None and "gpu_devices" in attempt.result
                   and device in attempt.result["gpu_devices"] for attempt in attempts)

    @staticmethod
    async def _earlier_candidates(db, kind: WorkerKind, accepted_at: datetime) -> set[str]:
        other: WorkerKind = "validation" if kind == "inference" else "inference"
        workers = await list_active_worker_gpu_profiles(db, other)
        if not workers:
            return set()
        approvals = [[(profile, RuntimeEnvironment.model_validate(profile)) for profile in worker] for worker in workers]
        versions = await (builds if other == "validation" else jobs).list_earlier_gpu_versions(db, accepted_at)
        reserved: set[str] = set()
        for version, pinned_digest in versions:
            if version.manifest is None:
                continue
            framework = Framework.model_validate(version.manifest["framework"])
            cuda = version.manifest.get("cuda")
            resources = version.resource_requirements
            for worker in approvals:
                matching = [profile for profile, approval in worker
                            if approval.matches(framework, cuda, version.dependency_sha256, pinned_digest)]
                if len(matching) != 1:
                    continue
                profile = matching[0]
                if (resources["gpu_count"] <= min(profile["max_gpu_count"], len(profile["devices"]))
                        and resources["cpu_cores"] <= profile["max_cpu_cores"]
                        and resources["memory_mb"] <= profile["max_memory_mb"]):
                    reserved.update(profile["devices"])
        return reserved
