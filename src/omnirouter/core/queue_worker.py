from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from omnirouter.domain.enums import PriorityLevel


@dataclass(order=True)
class QueuedJob:
    priority: int
    seq: int
    coro_factory: Callable[[], Awaitable[Any]] = field(compare=False)
    future: asyncio.Future[Any] = field(compare=False)


class PriorityQueueWorker:
    """Fila assincrona com prioridades (HIGH, NORMAL, BATCH) e workers concorrentes (sem HoL blocking)."""

    def __init__(self, batch_pacing_seconds: float = 1.5, max_concurrency: int = 4):
        self._queue: asyncio.PriorityQueue[QueuedJob] = asyncio.PriorityQueue()
        self._seq = 0
        self._tasks: list[asyncio.Task[None]] = []
        self._max_concurrency = max(1, max_concurrency)
        self._batch_paused = False
        self._batch_pacing_seconds = batch_pacing_seconds
        self._running = False

    @property
    def batch_paused(self) -> bool:
        return self._batch_paused

    def set_batch_paused(self, paused: bool) -> None:
        self._batch_paused = paused

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tasks = [
            asyncio.create_task(self._loop()) for _ in range(self._max_concurrency)
        ]

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks = []

    async def submit(
        self, priority: PriorityLevel, coro_factory: Callable[[], Awaitable[Any]]
    ) -> Any:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._seq += 1
        await self._queue.put(QueuedJob(int(priority), self._seq, coro_factory, fut))
        return await fut

    async def _loop(self) -> None:
        while self._running:
            job = await self._queue.get()
            try:
                if job.priority == int(PriorityLevel.BATCH):
                    while self._batch_paused and self._running:
                        await asyncio.sleep(0.5)
                    if self._batch_pacing_seconds > 0:
                        await asyncio.sleep(self._batch_pacing_seconds)
                result = await job.coro_factory()
                if not job.future.done():
                    job.future.set_result(result)
            except Exception as exc:
                if not job.future.done():
                    job.future.set_exception(exc)
            finally:
                self._queue.task_done()
