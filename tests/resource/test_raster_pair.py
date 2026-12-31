import asyncio
from contextlib import AsyncExitStack
from threading import Event, get_ident
from uuid import uuid4

import pytest

from services.resource.heavy_tasks import LIMITS, HeavyTasks


def test_report_reads_two_periods_in_parallel_and_preserves_input_order():
    async def exercise():
        heavy = HeavyTasks()
        loop = asyncio.get_running_loop()
        after_finished = Event()

        def read(period):
            if period == "before":
                assert after_finished.wait(timeout=3)
            else:
                after_finished.set()
            return period, get_ident()

        async with heavy.slot("raster", 1) as slot:
            before, after = await slot.run_sync(heavy.map_raster_pair, loop, read, ("before", "after"))

        assert (before[0], after[0]) == ("before", "after")
        assert before[1] != after[1]

    asyncio.run(exercise())


def test_report_reads_serially_when_raster_budget_is_full_and_a_task_is_waiting():
    async def exercise():
        heavy = HeavyTasks()
        loop = asyncio.get_running_loop()
        waiting_id = uuid4()
        available_to_waiter = asyncio.Event()

        async def wait_for_slot():
            async with heavy.slot("raster", 2, waiting_id):
                available_to_waiter.set()

        def read(period):
            return period, get_ident()

        async with AsyncExitStack() as stack:
            for _ in range(LIMITS["shared_cpu"]):
                slot = await stack.enter_async_context(heavy.slot("raster", 1))
            waiter = asyncio.create_task(wait_for_slot())
            await asyncio.sleep(0)
            assert heavy.status(2, waiting_id).state == "waiting"
            before, after = await asyncio.wait_for(
                slot.run_sync(heavy.map_raster_pair, loop, read, ("before", "after")), timeout=3,
            )
            assert (before[0], after[0]) == ("before", "after")
            assert before[1] == after[1]
            assert not available_to_waiter.is_set()

        await asyncio.wait_for(waiter, timeout=3)
        assert available_to_waiter.is_set()

    asyncio.run(exercise())


@pytest.mark.parametrize("outcome", ["first_failed", "second_failed", "cancelled"])
def test_report_keeps_both_slots_until_started_periods_finish(outcome):
    async def exercise():
        heavy = HeavyTasks()
        loop = asyncio.get_running_loop()
        after_started = asyncio.Event()
        allow_after_to_finish = Event()
        probe_acquired = asyncio.Event()

        def read(period):
            if period == "after":
                loop.call_soon_threadsafe(after_started.set)
                assert allow_after_to_finish.wait(timeout=3)
                if outcome == "second_failed":
                    raise ValueError("second period")
            elif outcome == "first_failed":
                raise ValueError("first period")
            return period

        async def report():
            async with heavy.slot("raster", 1) as slot:
                return await slot.run_sync(heavy.map_raster_pair, loop, read, ("before", "after"))

        async def probe():
            async with heavy.slot("raster", 2):
                probe_acquired.set()

        async with AsyncExitStack() as stack:
            for _ in range(LIMITS["shared_cpu"] - 2):
                await stack.enter_async_context(heavy.slot("raster", 3))
            running = asyncio.create_task(report())
            try:
                await asyncio.wait_for(after_started.wait(), timeout=3)
                if outcome == "cancelled":
                    running.cancel()
                waiter = asyncio.create_task(probe())
                await asyncio.sleep(0)
                assert not running.done()
                assert not probe_acquired.is_set()
            finally:
                allow_after_to_finish.set()

            if outcome == "cancelled":
                with pytest.raises(asyncio.CancelledError):
                    await running
            else:
                period = "first" if outcome == "first_failed" else "second"
                with pytest.raises(ValueError, match=f"{period} period"):
                    await running
            await asyncio.wait_for(waiter, timeout=3)
            assert probe_acquired.is_set()

    asyncio.run(exercise())
