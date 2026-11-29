"""Journal startup, migration, fencing and retention contracts."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pytest

from gdelt_raw import backfill, journal_admin, journal_retention
from gdelt_raw.backfill import BackfillQueue
from gdelt_raw.journal_admin import bootstrap_journal, restore_journal, snapshot_journal
from gdelt_raw.run import _entries_from_base, initialize_backfill, run_forward
from gdelt_raw.state import JOURNAL_META, PROJECTIONS, GDELTState, JournalNotReadyError

INITIAL = "20260425000000"
SLICE = "20260425001500"


def state():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    redis.info = AsyncMock(return_value={"maxmemory": 100, "used_memory": 60})
    return GDELTState(redis)


async def test_empty_journal_blocks_start_before_writes(tmp_path, monkeypatch):
    journal = state()
    read = AsyncMock()
    monkeypatch.setattr("gdelt_raw.run.fetch_lastupdate", read)
    with pytest.raises(JournalNotReadyError):
        await run_forward(journal, None, None, tmp_path)
    read.assert_not_awaited()
    assert await journal.get_last_slice("parquet") is None
    assert await journal.r.dbsize() == 0


async def test_initial_catchup_uses_bounded_batches_from_imported_cursor(tmp_path, monkeypatch):
    journal = state()
    await bootstrap_journal(journal, INITIAL)
    latest = "20260425030000"
    monkeypatch.setattr("gdelt_raw.run.fetch_lastupdate", AsyncMock(
        return_value=_entries_from_base(latest),
    ))
    monkeypatch.setattr("gdelt_raw.run.replay_pending", AsyncMock())
    processed = []

    async def process(entries, **kwargs):
        sid = entries[0].slice_id
        processed.append(sid)
        await journal.advance_last_slice("parquet", sid)

    monkeypatch.setattr("gdelt_raw.run.run_forward_slice", process)
    await run_forward(journal, None, None, tmp_path)
    assert len(processed) == 8
    assert processed[0] == SLICE
    assert await journal.journal_phase() == "catchup"
    await run_forward(journal, None, None, tmp_path)
    assert len(set(processed)) == len(processed) == 12
    assert processed[-1] == latest
    assert await journal.journal_phase() == "ready"


async def test_catchup_keeps_newly_published_slices_when_upstream_advances(tmp_path, monkeypatch):
    journal = state()
    await bootstrap_journal(journal, INITIAL)
    initial_head, new_head = "20260425030000", "20260425060000"
    missing = "20260425033000"
    attempted = []
    processed = []

    async def process(entries, **kwargs):
        sid = entries[0].slice_id
        attempted.append(sid)
        if sid == missing:
            request = httpx.Request("GET", entries[0].url)
            raise httpx.HTTPStatusError(
                "missing upstream file", request=request,
                response=httpx.Response(404, request=request),
            )
        processed.append(sid)
        await journal.advance_last_slice("parquet", sid)

    observed_heads = [initial_head, new_head, new_head, new_head]
    monkeypatch.setattr("gdelt_raw.run.fetch_lastupdate", AsyncMock(
        side_effect=[_entries_from_base(sid) for sid in observed_heads],
    ))
    monkeypatch.setattr("gdelt_raw.run.replay_pending", AsyncMock())
    monkeypatch.setattr("gdelt_raw.run.run_forward_slice", process)

    phases = []
    for _ in observed_heads:
        before = len(attempted)
        await run_forward(journal, None, None, tmp_path)
        assert len(attempted) - before <= 8
        phases.append(await journal.journal_phase())

    start = datetime(2026, 4, 25, 0, 15)
    expected = [(start + timedelta(minutes=15 * i)).strftime("%Y%m%d%H%M%S") for i in range(24)]
    assert attempted == expected
    assert processed == [sid for sid in expected if sid != missing]
    assert phases[1] == "catchup"
    assert await journal.r.hget("gdelt:journal:skipped", missing) == "upstream_404"
    assert await journal.r.hlen("gdelt:journal:skipped") == 1
    assert await journal.get_last_slice("parquet") == new_head
    assert await journal.journal_phase() == "ready"


async def _simulate_cutover(tmp_path, monkeypatch, *, gap, slices_per_tick, ticks=80):
    """Drive run_forward while GDELT publishes ``slices_per_tick`` new slices per tick.

    Returns the cutover-window slices that were never processed and the
    number of skipped-slice journal entries.
    """
    journal = state()
    await bootstrap_journal(journal, INITIAL)
    fmt, step = "%Y%m%d%H%M%S", timedelta(minutes=15)
    initial = datetime.strptime(INITIAL, fmt)
    head = {"dt": initial + gap * step}

    async def fetch():
        return _entries_from_base(head["dt"].strftime(fmt))

    processed = set()

    async def process(entries, **kwargs):
        processed.add(entries[0].slice_id)
        await journal.advance_last_slice("parquet", entries[0].slice_id)

    monkeypatch.setattr("gdelt_raw.run.fetch_lastupdate", fetch)
    monkeypatch.setattr("gdelt_raw.run.replay_pending", AsyncMock())
    monkeypatch.setattr("gdelt_raw.run.run_forward_slice", process)
    for _ in range(ticks):
        await run_forward(journal, None, None, tmp_path)
        head["dt"] += slices_per_tick * step
    last_seen = head["dt"] - slices_per_tick * step
    expected = []
    cur = initial + step
    while cur <= last_seen:
        expected.append(cur.strftime(fmt))
        cur += step
    assert await journal.journal_phase() == "ready"
    missing = [sid for sid in expected if sid not in processed]
    return missing, await journal.r.hlen("gdelt:journal:skipped")


@pytest.mark.parametrize("gap", [16, 40, 56, 64, 65, 68, 72, 73, 100, 200])
async def test_cutover_never_drops_a_slice_at_one_new_slice_per_tick(tmp_path, monkeypatch, gap):
    missing, skipped = await _simulate_cutover(
        tmp_path, monkeypatch, gap=gap, slices_per_tick=1)
    assert missing == []
    assert skipped == 0


@pytest.mark.parametrize("slices_per_tick", [2, 3, 4])
@pytest.mark.parametrize("gap", [16, 40, 56, 64, 65, 66, 67, 68, 69, 70, 71, 72, 100, 200])
async def test_cutover_survives_late_ticks_up_to_the_job_timeout(
    tmp_path, monkeypatch, gap, slices_per_tick,
):
    """The forward job runs every 900 s with max_instances=1 and a 1800 s run
    timeout, so a slow tick lets up to four slices pile up before the next one.
    Catch-up must still finish and hand over without losing a cutover slice."""
    missing, skipped = await _simulate_cutover(
        tmp_path, monkeypatch, gap=gap, slices_per_tick=slices_per_tick)
    assert missing == []
    assert skipped == 0


async def test_interrupted_legacy_import_keeps_identity_and_can_be_retried(tmp_path, monkeypatch):
    original, target = state(), state()
    await original.set_last_slice("parquet", INITIAL)
    await original.r.zadd("gdelt:pending:qdrant", {SLICE: int(SLICE)})
    await original.r.set("gdelt:backfill:job-a:total", "2")
    await original.r.set("gdelt:backfill:job-a:state", "done")
    await original.r.sadd("gdelt:backfill:job-a:done", SLICE)
    await original.r.set("cache:sentinel", "preserved")
    output = tmp_path / "legacy.json"
    await snapshot_journal(original.r, output, legacy=True)
    queue_value = journal_admin._queue_value
    calls = 0

    def interrupt(pipe, key, entry):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt("fixture interruption")
        queue_value(pipe, key, entry)

    with monkeypatch.context() as patch:
        patch.setattr(journal_admin, "_queue_value", interrupt)
        with pytest.raises(KeyboardInterrupt):
            await restore_journal(target, output)
    with pytest.raises(JournalNotReadyError):
        await target.journal_phase()
    result = await restore_journal(target, output)
    assert result["restored"] < result["keys"]
    assert (await restore_journal(target, output))["restored"] == 0
    assert await target.journal_phase() == "catchup"
    assert await target.due_projections("qdrant", 10) == [SLICE]
    assert await target.r.zrange("gdelt:backfill:job-a:pending", 0, -1) == [SLICE]
    assert await BackfillQueue(target, "job-a").status() == "needs_reconciliation"
    assert not await target.r.exists("cache:sentinel")
    assert await original.r.get("cache:sentinel") == "preserved"


async def test_expired_backfill_claim_is_fenced(monkeypatch):
    journal = state()
    start = datetime(2026, 4, 25, 0, 15)
    await initialize_backfill(journal, job_id="lease", start=start, end=start)
    clock = [10.0]
    monkeypatch.setattr(backfill, "time", lambda: clock[0])
    queue = BackfillQueue(journal, "lease")
    sid, previous = await queue.claim(5)
    assert await queue.claim(5) is None
    clock[0] += 6
    recovered, current = await queue.claim(5)
    assert sid == recovered == SLICE
    assert not await queue.finish(sid, previous, error="stale result")
    assert await queue.finish(sid, current)
    assert await queue.status() == "done"


async def test_retention_preserves_open_job_references(monkeypatch):
    journal = state()
    await bootstrap_journal(journal, INITIAL)
    await journal.r.hset(JOURNAL_META, "phase", "ready")
    await journal.commit_slice(SLICE, advance=True, recovered=True)
    for store in PROJECTIONS:
        token = await journal.claim_projection(store, SLICE, 60)
        assert await journal.finish_projection(store, SLICE, token)
    start = datetime(2026, 4, 25, 0, 15)
    await initialize_backfill(journal, job_id="retain", start=start, end=start)
    monkeypatch.setattr(journal_retention, "time", lambda: backfill.time() + 91 * 86400)
    assert await journal_retention.compact_journal(journal, batch_size=100) == {
        "slices": 0, "jobs": 0,
    }
    queue = BackfillQueue(journal, "retain")
    sid, token = await queue.claim(60)
    assert await queue.finish(sid, token)
    assert await journal_retention.compact_journal(journal, batch_size=100) == {
        "slices": 1, "jobs": 1,
    }
    assert await journal.is_slice_fully_done(SLICE)
    assert await queue.status() == "done"
    assert await queue.requeue_failed() == 0
    assert not await journal.r.exists(f"gdelt:slice:{SLICE}:qdrant")
    await journal.commit_slice(SLICE, advance=False, recovered=True)
    assert not await journal.list_pending("qdrant")


async def test_bootstrap_with_inventory_only_queues_the_missing_store(tmp_path):
    import json

    journal = state()
    inventory = tmp_path / "inventory.jsonl"
    inventory.write_text(json.dumps({
        "slice": SLICE, "state": "missing_projections", "missing": {
            "neo4j": {"events": 0, "documents": 0, "mentions": 0},
            "qdrant": {"points": 1},
        },
    }) + "\n")
    await bootstrap_journal(journal, INITIAL, inventory=inventory)
    assert await journal.get_last_slice("parquet") == INITIAL
    assert await journal.get_store_state(SLICE, "neo4j") == "done"
    assert await journal.list_pending("neo4j") == []
    assert await journal.list_pending("qdrant") == [SLICE]


async def test_projection_quarantine_exposes_failure_until_targeted_retry(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from gdelt_raw import state as state_module
    from gdelt_raw.recovery import replay_pending

    journal = state()
    await journal.add_pending("neo4j", SLICE)
    clock = [1000.0]
    monkeypatch.setattr(state_module, "time", lambda: clock[0])
    neo4j = SimpleNamespace(write_from_parquet=AsyncMock())
    qdrant = SimpleNamespace(upsert_from_parquet=AsyncMock())
    for _ in range(5):
        await replay_pending(
            journal, parquet_base=tmp_path, neo4j_writer=neo4j, qdrant_writer=qdrant,
        )
        clock[0] += 86400
    assert await journal.list_pending("neo4j") == []
    detail = await journal.r.hget("gdelt:quarantine:neo4j", SLICE)
    assert json.loads(detail) == {"reason": f"missing Parquet for neo4j/{SLICE}", "attempts": 5}
    assert await journal.retry_quarantined("neo4j", SLICE)
    assert await journal.due_projections("neo4j", 10) == [SLICE]
    assert not await journal.retry_quarantined("neo4j", SLICE)
