from __future__ import annotations

import asyncio
from datetime import datetime

import structlog

from reclaude_bot.application.binding_expiration import BindingExpirationService

log = structlog.get_logger(__name__)


class BindingExpirationWorker:
    def __init__(self, service: BindingExpirationService, *, interval: float = 60.0) -> None:
        if interval <= 0:
            raise ValueError("interval must be positive")
        self.service = service
        self.interval = interval
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self.run_once()
        self._stop.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def run_once(self, *, now: datetime | None = None) -> int:
        return await self.service.run_once(now=now)

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except TimeoutError:
                try:
                    await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.exception("binding_expiration_worker_pass_failed", error=type(exc).__name__)
