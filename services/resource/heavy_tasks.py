import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from typing import Literal, ParamSpec, TypeVar
from uuid import UUID

from schemas.resource.heavy_tasks import HeavyTaskStatus, Resource

SlotResource = Resource | Literal["raster"]
LIMITS: dict[SlotResource, int] = {"upload": 2, "disk": 1, "cpu": 1, "map": 1, "raster": 4}
_P = ParamSpec("_P")
_T = TypeVar("_T")


@dataclass
class _ResourceSlots:
    available: asyncio.Semaphore
    reservations: int = 0


class HeavyTaskSlot:
    def __init__(self, executor: ThreadPoolExecutor) -> None:
        self._executor = executor

    @staticmethod
    async def complete(work: Awaitable[_T]) -> _T:
        """Keep the slot and request resources until started work settles."""
        task = asyncio.ensure_future(work)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

    async def run_sync(self, work: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs) -> _T:
        call = partial(work, *args, **kwargs)
        future = asyncio.get_running_loop().run_in_executor(self._executor, copy_context().run, call)
        return await self.complete(future)


class HeavyTasks:
    """Process-local resource limits shared by the single Web event loop."""

    def __init__(self) -> None:
        self._resources: dict[SlotResource, _ResourceSlots] = {}
        self._requests: dict[tuple[int, UUID], Counter[HeavyTaskStatus]] = {}
        self._slot = HeavyTaskSlot(ThreadPoolExecutor(max_workers=sum(LIMITS.values()), thread_name_prefix="heavy-task"))

    def status(self, user_id: int, task_id: UUID) -> HeavyTaskStatus | None:
        requests = self._requests.get((user_id, task_id))
        if requests:
            for status in requests:
                if status.state == "waiting":
                    return status
            return next(iter(requests))
        return None

    @asynccontextmanager
    async def slot(self, resource: SlotResource, user_id: int, task_id: UUID | None = None) -> AsyncIterator[HeavyTaskSlot]:
        slots = self._resources.get(resource)
        if slots is None:
            slots = self._resources[resource] = _ResourceSlots(asyncio.Semaphore(LIMITS[resource]))
        slots.reservations += 1
        key = (user_id, task_id) if task_id is not None else None
        statuses = self._requests.setdefault(key, Counter()) if key is not None else Counter()
        reason: Resource = "cpu" if resource == "raster" else resource
        status = HeavyTaskStatus("waiting", reason)
        statuses[status] += 1
        try:
            async with slots.available:
                statuses[status] -= 1
                if not statuses[status]:
                    del statuses[status]
                status = HeavyTaskStatus("running", reason)
                statuses[status] += 1
                yield self._slot
        finally:
            statuses[status] -= 1
            if not statuses[status]:
                del statuses[status]
            if key is not None and not statuses:
                del self._requests[key]
            slots.reservations -= 1
            if not slots.reservations:
                del self._resources[resource]


heavy_tasks = HeavyTasks()
