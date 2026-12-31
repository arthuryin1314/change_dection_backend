"""One PostgreSQL session advisory lock per GPU, shared by both workers."""
from contextlib import asynccontextmanager
from datetime import datetime
import hashlib

from crud.inference import jobs
from crud.inference.locks import release_advisory_lock, try_advisory_lock
from crud.inference.worker_status import list_active_gpu_profiles
from crud.model import builds
from models.inference_worker_status import WorkerKind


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
        profiles = await list_active_gpu_profiles(db, other)
        if not profiles:
            return set()
        versions = await (builds if other == "validation" else jobs).list_earlier_gpu_versions(db, accepted_at)
        reserved: set[str] = set()
        for version in versions:
            if version.manifest is None:
                continue
            resources = version.resource_requirements
            for profile in profiles:
                if (profile["framework"] == version.manifest["framework"]
                        and profile["cuda"] == version.manifest.get("cuda")
                        and version.dependency_sha256 in profile["dependency_sha256"]
                        and (version.image_digest is None or profile["image_digest"] in (None, version.image_digest))
                        and resources["gpu_count"] <= min(profile["max_gpu_count"], len(profile["devices"]))
                        and resources["cpu_cores"] <= profile["max_cpu_cores"]
                        and resources["memory_mb"] <= profile["max_memory_mb"]):
                    reserved.update(profile["devices"])
        return reserved
