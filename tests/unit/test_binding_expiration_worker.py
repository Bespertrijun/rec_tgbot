from types import SimpleNamespace
from unittest.mock import AsyncMock

from reclaude_bot.jobs.binding_expiration import BindingExpirationWorker
from reclaude_bot.jobs.scheduler import BackgroundJobs


async def test_expiration_worker_starts_immediately_and_stops_cleanly():
    service = SimpleNamespace(run_once=AsyncMock(return_value=0))
    worker = BindingExpirationWorker(service)
    await worker.start()
    service.run_once.assert_awaited_once_with(now=None)
    assert worker._task is not None
    await worker.stop()
    assert worker._task is None


async def test_background_jobs_run_expiration_even_when_quota_start_is_disabled():
    expiration = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    jobs = BackgroundJobs(SimpleNamespace(), SimpleNamespace(), binding_expiration=expiration)
    await jobs.start(start_quota=False)
    expiration.start.assert_awaited_once()
    assert jobs._task is None
    await jobs.stop()
    expiration.stop.assert_awaited_once()
