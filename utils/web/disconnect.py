import asyncio
from collections.abc import Awaitable
from typing import TypeVar

from fastapi import HTTPException, Request


_T = TypeVar("_T")


async def while_connected(request: Request, work: Awaitable[_T]) -> _T:
    """Cancel a queued request on disconnect after its request body has been consumed."""
    async def wait_for_disconnect():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.ensure_future(work)
    disconnect = asyncio.create_task(wait_for_disconnect())
    try:
        done, _ = await asyncio.wait((task, disconnect), return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return task.result()
        disconnect.result()
        raise HTTPException(400, "连接已中断，请返回原入口核对操作结果")
    finally:
        if not task.done():
            task.cancel()
        disconnect.cancel()
        await asyncio.gather(task, disconnect, return_exceptions=True)
