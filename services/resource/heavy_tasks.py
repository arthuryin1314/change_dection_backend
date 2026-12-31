import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from typing import Literal, ParamSpec, TypeVar
from uuid import UUID

from schemas.resource.heavy_tasks import HeavyTaskStatus, Resource

SlotResource = Resource | Literal["raster"]
_Capacity = Resource | Literal["shared_cpu"]
LIMITS: dict[_Capacity, int] = {"upload": 2, "disk": 1, "cpu": 1, "map": 1, "shared_cpu": 4}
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
        self._resources: dict[_Capacity, _ResourceSlots] = {}
        self._requests: dict[tuple[int, UUID], Counter[HeavyTaskStatus]] = {}
        workers = sum(LIMITS.values()) - LIMITS["cpu"]
        self._slot = HeavyTaskSlot(ThreadPoolExecutor(max_workers=workers, thread_name_prefix="heavy-task"))

    def status(self, user_id: int, task_id: UUID) -> HeavyTaskStatus | None:
        requests = self._requests.get((user_id, task_id))
        if requests:
            for status in requests:
                if status.state == "waiting":
                    return status
            return next(iter(requests))
        return None

    @asynccontextmanager
    async def _acquire(self, capacity: _Capacity) -> AsyncIterator[None]:
        slots = self._resources.get(capacity)
        if slots is None:
            slots = self._resources[capacity] = _ResourceSlots(asyncio.Semaphore(LIMITS[capacity]))
        slots.reservations += 1
        try:
            async with slots.available:
                yield
        finally:
            slots.reservations -= 1
            if not slots.reservations:
                del self._resources[capacity]

    @asynccontextmanager
    async def slot(self, resource: SlotResource, user_id: int, task_id: UUID | None = None) -> AsyncIterator[HeavyTaskSlot]:
        key = (user_id, task_id) if task_id is not None else None
        statuses = self._requests.setdefault(key, Counter()) if key is not None else Counter()
        reason: Resource = "cpu" if resource == "raster" else resource
        status = HeavyTaskStatus("waiting", reason)
        statuses[status] += 1
        try:
            async with AsyncExitStack() as acquired:
                if resource != "raster":
                    # Wait for the narrower CPU limit before reserving a shared CPU slot.
                    await acquired.enter_async_context(self._acquire(resource))
                if resource in ("cpu", "raster"):
                    await acquired.enter_async_context(self._acquire("shared_cpu"))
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


heavy_tasks = HeavyTasks()
