from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import polars as pl
import pytest

from gdelt_raw.recovery import replay_pending
from gdelt_raw.state import GDELTState


@pytest.mark.asyncio
async def test_reconcile_flags_store_lagging_parquet():
    """parquet checkpoint is store-independent and advances first; a store whose
    last_slice trails it is a candidate stranded slice (WP-10)."""
    from gdelt_raw.recovery import reconcile_forward_state

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)

    await state.set_last_slice("parquet", "20260425121500")
    await state.set_last_slice("neo4j", "20260425120000")   # lags
    await state.set_last_slice("qdrant", "20260425121500")  # in sync

    report = await reconcile_forward_state(state)
    assert report["parquet"] == "20260425121500"
    assert report["lagging"] == ["neo4j"]
    assert report["neo4j"] == "20260425120000"


@pytest.mark.asyncio
async def test_reconcile_no_lag_when_all_in_sync():
    from gdelt_raw.recovery import reconcile_forward_state

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)

    for store in ("parquet", "neo4j", "qdrant"):
        await state.set_last_slice(store, "20260425121500")
    report = await reconcile_forward_state(state)
    assert report["lagging"] == []


@pytest.mark.asyncio
async def test_reconcile_no_lag_when_parquet_not_yet_set():
    """No parquet checkpoint yet → no reference point → nothing lags."""
    from gdelt_raw.recovery import reconcile_forward_state

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)

    report = await reconcile_forward_state(state)
    assert report["parquet"] is None
    assert report["lagging"] == []


@pytest.mark.asyncio
async def test_pending_store_replay_from_parquet(tmp_path):
    """Slice S was parquet-done but neo4j failed. Replay must succeed
    without re-downloading."""
    # Create parquet fixtures for slice 20260425120000 date=2026-04-25
    slice_id = "20260425120000"
    date = "2026-04-25"
    for stream, df in [
        ("events", pl.DataFrame({"event_id": ["gdelt:event:1"]})),
        ("gkg", pl.DataFrame({"doc_id": ["gdelt:gkg:r1"]})),
        ("mentions", pl.DataFrame({"event_id": ["gdelt:event:1"]})),
    ]:
        p = tmp_path / stream / f"date={date}"
        p.mkdir(parents=True)
        df.write_parquet(p / f"{slice_id}.parquet")

    # Setup state: parquet done, neo4j pending
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    for st in ("events", "gkg", "mentions"):
        await state.set_stream_parquet(slice_id, st, "done")
    await state.set_store_state(slice_id, "neo4j", "pending")
    await state.add_pending("neo4j", slice_id)

    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock()
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock(return_value=0)

    await replay_pending(state, parquet_base=tmp_path, neo4j_writer=neo4j,
                        qdrant_writer=qdrant)

    neo4j.write_from_parquet.assert_awaited_once()
    assert await state.get_store_state(slice_id, "neo4j") == "done"
    assert slice_id not in await state.list_pending("neo4j")


@pytest.mark.asyncio
async def test_qdrant_recovery_independent_of_neo4j(tmp_path):
    """Qdrant can replay even if Neo4j is still pending."""
    slice_id = "20260425120000"
    date = "2026-04-25"
    p = tmp_path / "gkg" / f"date={date}"
    p.mkdir(parents=True)
    pl.DataFrame({"doc_id": ["gdelt:gkg:r1"]}).write_parquet(p / f"{slice_id}.parquet")

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    await state.set_stream_parquet(slice_id, "gkg", "done")
    await state.set_store_state(slice_id, "qdrant", "pending_embed")
    await state.add_pending("qdrant", slice_id)
    # Leave neo4j unresolved on purpose

    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock()
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock(return_value=1)

    await replay_pending(state, parquet_base=tmp_path, neo4j_writer=neo4j,
                        qdrant_writer=qdrant)
    qdrant.upsert_from_parquet.assert_awaited_once()
    assert await state.get_store_state(slice_id, "qdrant") == "done"


def _make_parquet_streams(tmp_path, slice_id, date="2026-04-25"):
    for stream in ("events", "gkg", "mentions"):
        p = tmp_path / stream / f"date={date}"
        p.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({"x": [1]}).write_parquet(p / f"{slice_id}.parquet")


@pytest.mark.asyncio
async def test_replay_advances_last_slice_and_clears_reconcile_lag(tmp_path):
    """A successful replay must advance last_slice[store] so reconcile no longer
    reports the store lagging — the detection signal has to track the repair it
    recommends (WP-10)."""
    from gdelt_raw.recovery import reconcile_forward_state

    slice_id = "20260425121500"
    _make_parquet_streams(tmp_path, slice_id)
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    await state.set_last_slice("parquet", slice_id)   # parquet advanced
    await state.add_pending("neo4j", slice_id)        # stores stranded
    await state.add_pending("qdrant", slice_id)

    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock()
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock(return_value=0)

    assert (await reconcile_forward_state(state))["lagging"] == ["neo4j", "qdrant"]
    await replay_pending(state, parquet_base=tmp_path, neo4j_writer=neo4j,
                        qdrant_writer=qdrant)

    assert await state.get_last_slice("neo4j") == slice_id
    assert await state.get_last_slice("qdrant") == slice_id
    assert (await reconcile_forward_state(state))["lagging"] == []


@pytest.mark.asyncio
async def test_replay_does_not_regress_newer_last_slice(tmp_path):
    """Replaying an OLDER pending slice must not regress a newer store pointer."""
    old_slice, new_slice = "20260425120000", "20260425121500"
    _make_parquet_streams(tmp_path, old_slice)
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    await state.set_last_slice("neo4j", new_slice)    # already ahead
    await state.add_pending("neo4j", old_slice)

    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock()
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock(return_value=0)

    await replay_pending(state, parquet_base=tmp_path, neo4j_writer=neo4j,
                        qdrant_writer=qdrant)

    assert await state.get_last_slice("neo4j") == new_slice  # not regressed to old


@pytest.mark.asyncio
async def test_ten_blocked_slices_do_not_starve_a_healthy_slice(tmp_path):
    from datetime import datetime, timedelta

    state = GDELTState(fakeredis.aioredis.FakeRedis(decode_responses=True))
    start = datetime(2026, 4, 25, 9)
    older = [(start + timedelta(minutes=15 * i)).strftime("%Y%m%d%H%M%S") for i in range(10)]
    healthy = "20260425120000"
    for sid in [*older, healthy]:
        await state.add_pending("neo4j", sid)
    _make_parquet_streams(tmp_path, healthy)
    neo4j = MagicMock(write_from_parquet=AsyncMock())
    qdrant = MagicMock(upsert_from_parquet=AsyncMock())

    for _ in range(2):
        await replay_pending(
            state, parquet_base=tmp_path, neo4j_writer=neo4j, qdrant_writer=qdrant, limit=10,
        )

    neo4j.write_from_parquet.assert_awaited_once_with(tmp_path, healthy, "2026-04-25")
    assert await state.get_store_state(healthy, "neo4j") == "done"
    assert set(await state.list_pending("neo4j")) == set(older)
