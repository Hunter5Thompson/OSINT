"""Scheduler startup, deadline and resource ownership regressions."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import scheduler


@pytest.mark.asyncio
async def test_initial_collectors_share_the_registered_schedule():
    jobs = scheduler.create_scheduler()
    jobs.start(paused=True)
    try:
        now = datetime.now(UTC)
        rss = jobs.get_job("rss_collector")
        assert rss.max_instances == 1 and rss.coalesce
        assert now - timedelta(seconds=2) <= rss.next_run_time <= now
        assert jobs.get_job("hapi_collector").next_run_time > now
        assert jobs.get_job("gdelt_raw_forward").next_run_time > now
    finally:
        jobs.shutdown(wait=False)


@pytest.mark.asyncio
async def test_hung_feed_times_out_closes_and_runs_again(monkeypatch):
    closed = AsyncMock()
    hanging = MagicMock(collect=AsyncMock(side_effect=asyncio.Event().wait), close=closed)
    healthy = MagicMock(collect=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(scheduler, "_construct_off_loop", AsyncMock(side_effect=[hanging, healthy]))
    monkeypatch.setattr(scheduler, "_get_redis_client", MagicMock())
    monkeypatch.setattr(scheduler, "_RUN_TIMEOUT", {"rss": 0.02}, raising=False)

    await asyncio.wait_for(scheduler.run_rss_collector(), timeout=0.25)
    closed.assert_awaited_once()
    await scheduler.run_rss_collector()
    healthy.collect.assert_awaited_once()
    healthy.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_keeps_the_feed_occupied_until_the_write_ends(monkeypatch):
    import threading

    from apscheduler.triggers.interval import IntervalTrigger

    import feeds.thread_work

    entered, release = threading.Event(), threading.Event()
    other = asyncio.Event()
    calls = 0

    def block_write():
        entered.set()
        assert release.wait(2)

    async def collect():
        nonlocal calls
        calls += 1
        if calls == 1:
            await feeds.thread_work.run_blocking(block_write)

    async def unrelated():
        other.set()

    owner = MagicMock(collect=collect, close=AsyncMock())
    monkeypatch.setattr(scheduler, "_construct_off_loop", AsyncMock(return_value=owner))
    monkeypatch.setattr(scheduler, "_get_redis_client", MagicMock())
    monkeypatch.setattr(scheduler, "_RUN_TIMEOUT", {"rss": 0.02})
    jobs = scheduler.AsyncIOScheduler(job_defaults={"coalesce": True, "max_instances": 1})
    jobs.add_job(scheduler.run_rss_collector, IntervalTrigger(seconds=0.025))
    jobs.add_job(unrelated, IntervalTrigger(seconds=0.03))
    jobs.start()
    try:
        await asyncio.wait_for(other.wait(), 1)
        assert await asyncio.to_thread(entered.wait, 1)
        await asyncio.sleep(0.08)
        assert calls == 1
        assert owner.close.await_count == 0
        release.set()
        async with asyncio.timeout(1):
            while calls < 2:
                await asyncio.sleep(0.01)
        assert owner.close.await_count >= 1
    finally:
        release.set()
        jobs.shutdown(wait=False)
