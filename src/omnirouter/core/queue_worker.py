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
    """Fila assincrona com prioridades (HIGH, NORMAL, BATCH) e pausa controlada para lotes."""

    def __init__(self, batch_pacing_seconds: float = 1.5):
        self._queue: asyncio.PriorityQueue[QueuedJob] = asyncio.PriorityQueue()
        self._seq = 0
        self._task: asyncio.Task[None] | None = None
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
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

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
