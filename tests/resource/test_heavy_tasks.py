import asyncio
from contextlib import AsyncExitStack
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, Header
from httpx import ASGITransport, AsyncClient

from router.resource.routes import router
from services.resource.heavy_tasks import heavy_tasks
from utils.security.get_user_by_token import get_current_user


def test_waiting_task_starts_automatically_and_status_is_private():
    async def exercise():
        app = FastAPI()
        app.include_router(router)

        async def current_user(user_id: int = Header()):
            return SimpleNamespace(id=user_id)

        app.dependency_overrides[get_current_user] = current_user
        task_id = uuid4()
        entered = asyncio.Event()

        async def report():
            async with heavy_tasks.slot("cpu", 7, task_id):
                entered.set()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async with heavy_tasks.slot("cpu", 7):
                pending = asyncio.create_task(report())
                await asyncio.sleep(0)
                url = f"/api/heavy-tasks/{task_id}"
                own = await client.get(url, headers={"user-id": "7"})
                other = await client.get(url, headers={"user-id": "8"})
                assert own.json()["data"] == {"state": "waiting", "reason": "cpu"}
                assert other.json()["data"] is None
                assert not entered.is_set()

            await asyncio.wait_for(pending, timeout=2)
            assert entered.is_set()
            finished = await client.get(url, headers={"user-id": "7"})
            assert finished.json()["data"] is None

    asyncio.run(exercise())


def test_cancelling_running_work_keeps_its_slot_until_the_thread_exits():
    async def exercise():
        started = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        next_started = asyncio.Event()

        def write():
            loop.call_soon_threadsafe(started.set)
            assert release.wait(3)

        async def first_write():
            async with heavy_tasks.slot("disk", 7) as slot:
                await slot.run_sync(write)

        async def next_write():
            async with heavy_tasks.slot("disk", 7):
                next_started.set()

        first = asyncio.create_task(first_write())
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            first.cancel()
            following = asyncio.create_task(next_write())
            await asyncio.sleep(0)
            assert not next_started.is_set()
        finally:
            release.set()

        await asyncio.gather(first, return_exceptions=True)
        assert first.cancelled()
        await asyncio.wait_for(following, timeout=2)
        assert next_started.is_set()

    asyncio.run(exercise())


def test_raster_and_other_cpu_work_share_capacity_and_preserve_cpu_status():
    async def exercise():
        raster_id, cpu_id = uuid4(), uuid4()
        entered = []

        async def job(resource, task_id):
            async with heavy_tasks.slot(resource, 7, task_id):
                entered.append(resource)

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            async with AsyncExitStack() as holders:
                for user_id in range(8, 12):
                    await holders.enter_async_context(heavy_tasks.slot("raster", user_id))
                tasks.create_task(job("raster", raster_id))
                pending_cpu = tasks.create_task(job("cpu", cpu_id))
                await asyncio.sleep(0)
                assert entered == []
                for task_id in (raster_id, cpu_id):
                    status = heavy_tasks.status(7, task_id)
                    assert status is not None
                    assert (status.state, status.reason) == ("waiting", "cpu")
                    assert heavy_tasks.status(8, task_id) is None

                pending_cpu.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending_cpu
                assert heavy_tasks.status(7, cpu_id) is None
                tasks.create_task(job("cpu", cpu_id))

        assert entered == ["raster", "cpu"]
        assert heavy_tasks.status(7, raster_id) is None
        assert heavy_tasks.status(7, cpu_id) is None

    asyncio.run(exercise())


def test_waiting_for_cpu_sublimit_leaves_capacity_available_for_rasters():
    async def exercise():
        cpu_id = uuid4()
        entered = asyncio.Event()

        async def other_cpu_job():
            async with heavy_tasks.slot("cpu", 7, cpu_id):
                entered.set()

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            async with heavy_tasks.slot("cpu", 7), AsyncExitStack() as holders:
                tasks.create_task(other_cpu_job())
                await asyncio.sleep(0)
                for user_id in range(8, 11):
                    await holders.enter_async_context(heavy_tasks.slot("raster", user_id))
                assert not entered.is_set()
                status = heavy_tasks.status(7, cpu_id)
                assert status is not None
                assert status.state == "waiting"

        assert entered.is_set()
        assert heavy_tasks.status(7, cpu_id) is None

    asyncio.run(exercise())


def test_failed_work_returns_capacity_and_clears_its_visible_state():
    async def exercise():
        task_id = uuid4()

        def fail():
            raise OSError("write interrupted")

        with pytest.raises(OSError, match="write interrupted"):
            async with heavy_tasks.slot("disk", 7, task_id) as slot:
                await slot.run_sync(fail)
        assert heavy_tasks.status(7, task_id) is None
        async with asyncio.timeout(2):
            async with heavy_tasks.slot("disk", 7) as slot:
                assert await slot.run_sync(bytes, b"next file") == b"next file"

    asyncio.run(exercise())
