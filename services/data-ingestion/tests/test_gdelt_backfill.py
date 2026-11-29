"""Tests for GDELT backfill flow (resumable, parallel)."""

from datetime import datetime
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from gdelt_raw.backfill import BackfillQueue
from gdelt_raw.run import enumerate_slices_for_range, initialize_backfill
from gdelt_raw.state import JOURNAL_META, GDELTState


def test_enumerate_slices_full_day():
    slices = list(enumerate_slices_for_range(
        datetime(2026, 4, 25), datetime(2026, 4, 25, 23, 45)
    ))
    assert slices[0] == "20260425000000"
    assert slices[-1] == "20260425234500"
    assert len(slices) == 96


def test_enumerate_slices_partial():
    slices = list(enumerate_slices_for_range(
        datetime(2026, 4, 25, 0, 0), datetime(2026, 4, 25, 1, 0)
    ))
    assert slices == [
        "20260425000000", "20260425001500", "20260425003000",
        "20260425004500", "20260425010000",
    ]


def test_enumerate_slices_31_days():
    slices = list(enumerate_slices_for_range(
        datetime(2026, 3, 26), datetime(2026, 4, 25, 23, 45)
    ))
    assert len(slices) == 31 * 96


@pytest.mark.asyncio
async def test_backfill_initializes_pending_set():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    job = await initialize_backfill(
        state, job_id="job-a",
        start=datetime(2026, 4, 25, 0, 0),
        end=datetime(2026, 4, 25, 1, 0),
    )
    assert job.job_id == "job-a"
    assert job.total == 5
    pending = await r.zrange("gdelt:backfill:job-a:pending", 0, -1)
    assert len(pending) == 5


@pytest.mark.asyncio
async def test_backfill_marks_slice_done_removes_from_pending():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    await initialize_backfill(
        state, job_id="job-b",
        start=datetime(2026, 4, 25, 0, 0),
        end=datetime(2026, 4, 25, 0, 0),
    )
    queue = BackfillQueue(state, "job-b")
    sid, token = await queue.claim(60)
    assert await queue.finish(sid, token)
    pending = await r.zrange("gdelt:backfill:job-b:pending", 0, -1)
    done = await r.smembers("gdelt:backfill:job-b:done")
    assert pending == []
    assert done == {"20260425000000"}


@pytest.mark.asyncio
async def test_backfill_failed_slice_is_retryable():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    await initialize_backfill(
        state, job_id="job-c",
        start=datetime(2026, 4, 25, 0, 0),
        end=datetime(2026, 4, 25, 0, 0),
    )
    queue = BackfillQueue(state, "job-c")
    sid, token = await queue.claim(60)
    assert await queue.finish(sid, token, error="boom")
    # Failed slices move to :failed AND remain re-enqueueable via resume
    failed = await r.smembers("gdelt:backfill:job-c:failed")
    assert "20260425000000" in failed


@pytest.mark.asyncio
async def test_resume_reenqueues_failed_slices():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    await initialize_backfill(
        state, job_id="job-d",
        start=datetime(2026, 4, 25, 0, 0),
        end=datetime(2026, 4, 25, 0, 30),
    )
    queue = BackfillQueue(state, "job-d")
    sid, token = await queue.claim(60)
    assert await queue.finish(sid, token)
    sid, token = await queue.claim(60)
    assert await queue.finish(sid, token, error="net")
    # Pending now contains only 20260425003000
    await queue.requeue_failed()
    # After resume, failed is empty and pending contains the retry
    pending = await r.zrange("gdelt:backfill:job-d:pending", 0, -1)
    assert "20260425001500" in pending
    assert await r.smembers("gdelt:backfill:job-d:failed") == set()


@pytest.mark.asyncio
async def test_backfill_job_stays_open_until_both_stores_confirm(tmp_path, monkeypatch):
    from gdelt_raw.run import run_backfill

    state = GDELTState(fakeredis.aioredis.FakeRedis(decode_responses=True))
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    start = datetime(2026, 4, 25, 12)
    sid = "20260425120000"

    async def fake_slice(entries, **kwargs):
        for stream in ("events", "mentions", "gkg"):
            await state.set_stream_parquet(sid, stream, "done")
        await state.set_store_state(sid, "neo4j", "done")
        await state.set_store_state(sid, "qdrant", "failed:unavailable")
        await state.add_pending("qdrant", sid)

    monkeypatch.setattr("gdelt_raw.run.run_forward_slice", fake_slice)
    await run_backfill(
        start, start, state=state, neo4j_writer=None, qdrant_writer=None,
        parquet_base=tmp_path, job_id="partial", parallel=1,
    )

    assert await state.r.get("gdelt:backfill:partial:state") != "done"
    assert await state.r.smembers("gdelt:backfill:partial:done") == set()
    assert await state.list_pending("qdrant") == [sid]


@pytest.mark.asyncio
async def test_cancelled_backfill_worker_does_not_drop_the_claimed_slice(tmp_path, monkeypatch):
    import asyncio

    from gdelt_raw.run import run_backfill

    state = GDELTState(fakeredis.aioredis.FakeRedis(decode_responses=True))
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    start = datetime(2026, 4, 25, 12)
    monkeypatch.setattr(
        "gdelt_raw.run.run_forward_slice", AsyncMock(side_effect=asyncio.CancelledError),
    )
    with pytest.raises(asyncio.CancelledError):
        await run_backfill(
            start, start, state=state, neo4j_writer=None, qdrant_writer=None,
            parquet_base=tmp_path, job_id="interrupted", parallel=1,
        )
    assert await state.r.zrange("gdelt:backfill:interrupted:pending", 0, -1) == ["20260425120000"]
