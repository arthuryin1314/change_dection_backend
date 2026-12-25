import asyncio
import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")

from services.change.orchestration import _await_artifact_task


def test_artifact_thread_task_finishes_before_cancellation_propagates():
    asyncio.run(_cancelled_outer())
    asyncio.run(_cancelled_outer(ConnectionError("隔离测试连接中断")))


async def _cancelled_outer(error: Exception | None = None):
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def writer():
        started.set()
        await release.wait()
        finished.set()
        if error is not None:
            raise error
        return {"artifact_version": "change-artifacts-v1"}

    outer = asyncio.create_task(_await_artifact_task(asyncio.create_task(writer())))
    await started.wait()
    outer.cancel()
    await asyncio.sleep(0)
    assert not outer.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert finished.is_set()
