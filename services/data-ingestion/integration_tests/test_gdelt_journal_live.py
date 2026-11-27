"""Exercise GDELT journal durability with dedicated Redis containers."""

import asyncio
import signal
import sys
from datetime import datetime, timedelta
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import structlog
from redis.asyncio import Redis
from redis.exceptions import OutOfMemoryError

from gdelt_raw import run
from gdelt_raw import state as state_module
from gdelt_raw.config import get_settings
from gdelt_raw.journal_admin import bootstrap_journal, restore_journal, snapshot_journal
from gdelt_raw.recovery import replay_pending
from gdelt_raw.state import JOURNAL_META, PROJECTIONS, GDELTState
from integration_tests.gdelt_fixtures import publish_slice

pytestmark = [pytest.mark.integration, pytest.mark.live]

PREVIOUS = "20260425000000"
PENDING = "20260425001500"
NEXT = "20260425003000"


@pytest.fixture
async def journal(journal_container):
    async with Redis.from_url(journal_container.redis_url, decode_responses=True) as redis:
        state = GDELTState(redis)
        await bootstrap_journal(state, PREVIOUS)
        await redis.hset(JOURNAL_META, "phase", "ready")
        yield state


@pytest.fixture
def writers():
    return (
        SimpleNamespace(write_from_parquet=AsyncMock()),
        SimpleNamespace(upsert_from_parquet=AsyncMock()),
    )


async def test_redis_write_refusal_preserves_work_and_forward_recovers_old_parquet(
    journal, writers, tmp_path, monkeypatch,
):
    graph, vector = writers
    await journal.commit_slice(PENDING, advance=True, recovered=True)
    for sid in (PENDING, NEXT):
        publish_slice(tmp_path, sid)
    redis = journal.r
    assert await redis.config_get("maxmemory-policy") == {"maxmemory-policy": "noeviction"}
    memory = await redis.info("memory")
    counted = memory["used_memory"] - memory.get("mem_not_counted_for_evict", 0)
    original_limit = memory["maxmemory"]
    await redis.config_set("maxmemory", counted + 1024**2)

    filler = []
    for i in range(80):
        key = f"test:filler:{i}"
        try:
            await redis.set(key, "x" * 65536)
        except OutOfMemoryError:
            break
        filler.append(key)
    else:
        pytest.fail("Redis did not hit write refusal")
    assert filler
    # Force the pre-command OOM condition even if the last allocation was oversized.
    memory = await redis.info("memory")
    counted = memory["used_memory"] - memory.get("mem_not_counted_for_evict", 0)
    await redis.config_set("maxmemory", counted - 65536)
    with structlog.testing.capture_logs() as logs:
        assert await journal.memory_status() >= 1
    assert any(log["event"] == "gdelt_journal_memory_critical" for log in logs)
    with pytest.raises(OutOfMemoryError):
        await run.run_forward_slice(
            run._entries_from_base(NEXT), state=journal, parquet_base=tmp_path,
            neo4j_writer=graph, qdrant_writer=vector, tmp_dir=tmp_path / "downloads",
        )
    assert await journal.get_last_slice("parquet") == PENDING
    for store in PROJECTIONS:
        assert await journal.list_pending(store) == [PENDING]
    graph.write_from_parquet.assert_not_awaited()
    vector.upsert_from_parquet.assert_not_awaited()

    await redis.delete(*filler)
    await redis.config_set("maxmemory", original_limit)
    assert await journal.memory_status() < 0.70
    latest = "20260425060000"
    for sid in run.enumerate_slices_for_range(
        datetime(2026, 4, 25, 4, 15), datetime(2026, 4, 25, 6),
    ):
        publish_slice(tmp_path, sid)
    monkeypatch.setattr(run, "fetch_lastupdate", AsyncMock(
        return_value=run._entries_from_base(latest),
    ))
    await run.run_forward(journal, graph, vector, tmp_path)
    assert await journal.get_last_slice("parquet") == latest
    for sid in (PENDING, NEXT):
        assert await journal.is_slice_fully_done(sid)
        graph.write_from_parquet.assert_any_await(tmp_path, sid, "2026-04-25")
        vector.upsert_from_parquet.assert_any_await(tmp_path, sid, "2026-04-25")


async def test_aof_restart_and_snapshot_restore_preserve_cursor_and_pending_work(
    journal, journal_container, cache_url, tmp_path,
):
    redis = journal.r
    assert await redis.config_get("appendfsync") == {"appendfsync": "always"}
    assert await redis.config_get("appendonly") == {"appendonly": "yes"}
    await journal.commit_slice(PENDING, advance=True, recovered=True)

    restarted_url = await journal_container.restart_redis()
    # Reconnect explicitly to the restarted server and read the restored AOF.
    async with Redis.from_url(restarted_url, decode_responses=True) as restarted:
        recovered = GDELTState(restarted)
        assert await recovered.get_last_slice("parquet") == PENDING
        for store in PROJECTIONS:
            assert await recovered.list_pending(store) == [PENDING]
        snapshot = tmp_path / "journal.json"
        await snapshot_journal(restarted, snapshot, legacy=False)

    async with Redis.from_url(cache_url, decode_responses=True) as destination:
        restored = GDELTState(destination)
        assert (await restore_journal(restored, snapshot))["restored"] > 0
        assert (await restore_journal(restored, snapshot))["restored"] == 0
        assert await restored.get_last_slice("parquet") == PENDING
        for store in PROJECTIONS:
            assert await restored.list_pending(store) == [PENDING]


@pytest.mark.parametrize("phase", ["parquet", "journal", "store"])
async def test_forward_restarts_after_sigkill(
    phase, journal, journal_container, writers, tmp_path, monkeypatch,
):
    base = tmp_path / "parquet"
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "integration_tests.gdelt_crash_worker",
        journal_container.redis_url, str(tmp_path), PENDING, phase,
    )
    try:
        assert await asyncio.wait_for(child.wait(), 30) == -signal.SIGKILL
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()

    if phase == "parquet":
        assert await journal.get_last_slice("parquet") == PREVIOUS
        for store in PROJECTIONS:
            assert await journal.list_pending(store) == []
        await run.recover_published_slices(journal, base, PREVIOUS)
    else:
        assert await journal.get_last_slice("parquet") == PENDING
    for store in PROJECTIONS:
        assert await journal.list_pending(store) == [PENDING]
    if phase == "store":
        assert (tmp_path / "writer-receipt").read_text() == f"neo4j/{PENDING}\n"
        assert await journal.get_store_state(PENDING, "neo4j") is None
        after_expiry = time() + get_settings().projection_timeout_seconds + 61
        monkeypatch.setattr(state_module, "time", lambda: after_expiry)

    graph, vector = writers
    await replay_pending(journal, parquet_base=base, neo4j_writer=graph, qdrant_writer=vector)
    graph.write_from_parquet.assert_awaited_once_with(base, PENDING, "2026-04-25")
    vector.upsert_from_parquet.assert_awaited_once_with(base, PENDING, "2026-04-25")
    assert await journal.is_slice_fully_done(PENDING)


async def test_journal_capacity_after_90_days_and_aof_rewrite(journal, record_property):
    redis = journal.r
    start = datetime(2026, 1, 1)
    for day in range(90):
        async with redis.pipeline(transaction=True) as batch:
            for quarter in range(96):
                clock = start + timedelta(days=day, minutes=15 * quarter)
                sid = clock.strftime("%Y%m%d%H%M%S")
                for suffix in ("events:parquet", "mentions:parquet", "gkg:parquet", *PROJECTIONS):
                    batch.set(f"gdelt:slice:{sid}:{suffix}", "done")
                batch.zadd("gdelt:completed_slices", {sid: clock.timestamp()})
            await batch.execute()
    job = await run.initialize_backfill(
        journal, job_id="capacity-30d", start=start,
        end=start + timedelta(days=30, minutes=-15),
    )
    assert job.total == 2880
    ratio = await journal.memory_status()
    assert ratio < 0.70

    before = await redis.info("persistence")
    await redis.bgrewriteaof()
    async with asyncio.timeout(30):
        while True:
            after = await redis.info("persistence")
            if not (after["aof_rewrite_in_progress"] or after["aof_rewrite_scheduled"]):
                break
            await asyncio.sleep(0.1)
    assert after["aof_last_bgrewrite_status"] == "ok"
    record_property("memory_ratio", ratio)
    record_property("aof_bytes_before", before["aof_current_size"])
    record_property("aof_bytes_after", after["aof_current_size"])
