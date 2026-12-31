import asyncio
import logging
from abc import ABC, abstractmethod


_WORKER_POLL_SECONDS = 3
_CLEANUP_SECONDS = 60


class ExportWorker(ABC):
    def __init__(self, logger: logging.Logger, label: str):
        self.wake = asyncio.Event()
        self.logger = logger
        self.label = label

    @abstractmethod
    async def process_next(self) -> bool: ...

    @abstractmethod
    async def cleanup_once(self) -> None: ...

    async def run_queue(self) -> None:
        while True:
            self.wake.clear()
            try:
                if await self.process_next():
                    continue
            except Exception:
                self.logger.exception("推进%s队列失败", self.label)
                await asyncio.sleep(_WORKER_POLL_SECONDS)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=_WORKER_POLL_SECONDS)
            except TimeoutError:
                pass

    async def run_cleanup(self) -> None:
        while True:
            await asyncio.sleep(_CLEANUP_SECONDS)
            try:
                await self.cleanup_once()
            except Exception:
                self.logger.exception("清理%s成果失败", self.label)
