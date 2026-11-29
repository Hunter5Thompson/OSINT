from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import httpx
import polars as pl
import pytest
import structlog

from gdelt_raw.downloader import LastUpdateEntry
from gdelt_raw.run import run_forward, run_forward_slice
from gdelt_raw.state import JOURNAL_META, GDELTState


@pytest.mark.asyncio
async def test_parquet_written_before_external_stores(tmp_path, monkeypatch):
    """Order invariant: parquet-state done before neo4j/qdrant are even called."""
    call_log: list[str] = []

    # Mocks
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})

    async def fake_download(entry, out_dir):
        f = out_dir / entry.url.rsplit("/", 1)[-1]
        f.write_bytes(b"x")
        return f

    # Stub the pipeline pieces
    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock(
        side_effect=lambda *a, **k: call_log.append("neo4j")
    )
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock(
        side_effect=lambda *a, **k: call_log.append("qdrant") or 0
    )

    async def fake_filter_write(parsed, slice_id, *, state, parquet_base):
        call_log.append("parquet")
        for st in ("events", "mentions", "gkg"):
            await state.set_stream_parquet(slice_id, st, "done")
        return None

    with patch("gdelt_raw.run.download_slice", side_effect=fake_download), \
         patch("gdelt_raw.run._extract_and_parse", new=AsyncMock(return_value=MagicMock(
            events_df=MagicMock(), mentions_df=MagicMock(), gkg_df=MagicMock(),
            stream_states={"events":"done","mentions":"done","gkg":"done"},
         ))), \
         patch("gdelt_raw.run._filter_and_write_parquet", new=fake_filter_write):

        entries = [
            LastUpdateEntry(0, "m", "http://x/y.export.CSV.zip", "events", "20260425120000"),
            LastUpdateEntry(0, "m", "http://x/y.mentions.CSV.zip", "mentions", "20260425120000"),
            LastUpdateEntry(0, "m", "http://x/y.gkg.csv.zip", "gkg", "20260425120000"),
        ]
        await run_forward_slice(
            entries, state=state, parquet_base=tmp_path,
            neo4j_writer=neo4j, qdrant_writer=qdrant, tmp_dir=tmp_path / "work",
        )

    assert call_log.index("parquet") < call_log.index("neo4j")
    assert call_log.index("parquet") < call_log.index("qdrant")


@pytest.mark.asyncio
async def test_store_state_not_advanced_on_failure(tmp_path, monkeypatch):
    """If Neo4j raises, neo4j state must stay 'failed:*' and NOT advance
    last_slice:neo4j. Parquet last_slice must still advance (truth-layer)."""
    import fakeredis.aioredis

    from gdelt_raw.downloader import LastUpdateEntry
    from gdelt_raw.run import run_forward_slice
    from gdelt_raw.state import GDELTState

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})

    # Stub download + parse + filter — mark parquet streams as done
    async def fake_download(entry, out_dir, **kwargs):
        f = out_dir / entry.url.rsplit("/", 1)[-1]
        f.write_bytes(b"z")
        return f

    async def fake_extract(entries, work, *, verify_md5=True):
        import polars as pl

        from gdelt_raw.run import ParsedSlice
        return ParsedSlice(
            events_df=pl.DataFrame({"global_event_id": []}),
            mentions_df=pl.DataFrame({"global_event_id": []}),
            gkg_df=pl.DataFrame({"gkg_record_id": []}),
            stream_states={"events": "done", "mentions": "done", "gkg": "done"},
        )

    async def fake_filter_write(parsed, slice_id, *, state, parquet_base):
        for st in ("events", "mentions", "gkg"):
            await state.set_stream_parquet(slice_id, st, "done")
        return None

    monkeypatch.setattr("gdelt_raw.run.download_slice", fake_download)
    monkeypatch.setattr("gdelt_raw.run._extract_and_parse", fake_extract)
    monkeypatch.setattr("gdelt_raw.run._filter_and_write_parquet", fake_filter_write)

    # Neo4j writer that raises, Qdrant writer that succeeds
    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock(side_effect=RuntimeError("boom"))
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock(return_value=0)

    entries = [
        LastUpdateEntry(0, "m", "http://x/y.export.CSV.zip", "events", "20260425120000"),
        LastUpdateEntry(0, "m", "http://x/y.mentions.CSV.zip", "mentions", "20260425120000"),
        LastUpdateEntry(0, "m", "http://x/y.gkg.csv.zip", "gkg", "20260425120000"),
    ]
    await run_forward_slice(
        entries, state=state, parquet_base=tmp_path,
        neo4j_writer=neo4j, qdrant_writer=qdrant, tmp_dir=tmp_path / "work",
    )

    # Neo4j failed — state reflects it, last_slice:neo4j NOT advanced
    n_state = await state.get_store_state("20260425120000", "neo4j")
    assert n_state and n_state.startswith("failed")
    assert "20260425120000" in await state.list_pending("neo4j")
    assert await state.get_last_slice("neo4j") is None

    # Qdrant succeeded — independent of Neo4j
    assert await state.get_store_state("20260425120000", "qdrant") == "done"
    assert await state.get_last_slice("qdrant") == "20260425120000"

    # Parquet last_slice DID advance — truth layer moves forward
    assert await state.get_last_slice("parquet") == "20260425120000"


@pytest.mark.asyncio
async def test_failed_parquet_stream_stops_external_store_writes(tmp_path, monkeypatch):
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})

    async def fake_extract(entries, work, *, verify_md5=True):
        from gdelt_raw.run import ParsedSlice

        return ParsedSlice(
            events_df=pl.DataFrame({"global_event_id": []}),
            mentions_df=pl.DataFrame({"global_event_id": []}),
            gkg_df=pl.DataFrame({"gkg_record_id": []}),
            stream_states={"events": "failed", "mentions": "done", "gkg": "done"},
        )

    async def fake_filter_write(parsed, slice_id, *, state, parquet_base):
        await state.set_stream_parquet(slice_id, "events", "failed")
        await state.set_stream_parquet(slice_id, "mentions", "done")
        await state.set_stream_parquet(slice_id, "gkg", "done")
        return None

    monkeypatch.setattr("gdelt_raw.run._extract_and_parse", fake_extract)
    monkeypatch.setattr("gdelt_raw.run._filter_and_write_parquet", fake_filter_write)

    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock()
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock()
    entries = [
        LastUpdateEntry(0, "m", "http://x/y.export.CSV.zip", "events", "20260425120000"),
        LastUpdateEntry(0, "m", "http://x/y.mentions.CSV.zip", "mentions", "20260425120000"),
        LastUpdateEntry(0, "m", "http://x/y.gkg.csv.zip", "gkg", "20260425120000"),
    ]

    with pytest.raises(RuntimeError, match="incomplete"):
        await run_forward_slice(
            entries, state=state, parquet_base=tmp_path,
            neo4j_writer=neo4j, qdrant_writer=qdrant, tmp_dir=tmp_path / "work",
        )

    neo4j.write_from_parquet.assert_not_called()
    qdrant.upsert_from_parquet.assert_not_called()
    assert await state.get_last_slice("parquet") is None
    assert await state.get_store_state("20260425120000", "neo4j") is None
    assert await state.get_store_state("20260425120000", "qdrant") is None
    # An incomplete-parquet slice raises before any store write is attempted, so
    # write-ahead add_pending is never reached — no ghost pending entries.
    assert await state.list_pending("neo4j") == []
    assert await state.list_pending("qdrant") == []


@pytest.mark.asyncio
async def test_slice_is_pending_before_external_write(tmp_path, monkeypatch):
    """WP-10 write-ahead: a SIGKILL mid-write must leave the slice recoverable.
    Prove the pending entry exists DURING the writer call (enqueued before the
    write, not only in the except handler), and is removed on success."""
    import fakeredis.aioredis

    from gdelt_raw.downloader import LastUpdateEntry
    from gdelt_raw.run import run_forward_slice
    from gdelt_raw.state import GDELTState

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})

    # Stub download + parse + filter — mark parquet streams as done
    async def fake_download(entry, out_dir, **kwargs):
        f = out_dir / entry.url.rsplit("/", 1)[-1]
        f.write_bytes(b"z")
        return f

    async def fake_extract(entries, work, *, verify_md5=True):
        from gdelt_raw.run import ParsedSlice
        return ParsedSlice(
            events_df=pl.DataFrame({"global_event_id": []}),
            mentions_df=pl.DataFrame({"global_event_id": []}),
            gkg_df=pl.DataFrame({"gkg_record_id": []}),
            stream_states={"events": "done", "mentions": "done", "gkg": "done"},
        )

    async def fake_filter_write(parsed, slice_id, *, state, parquet_base):
        for st in ("events", "mentions", "gkg"):
            await state.set_stream_parquet(slice_id, st, "done")
        return None

    monkeypatch.setattr("gdelt_raw.run.download_slice", fake_download)
    monkeypatch.setattr("gdelt_raw.run._extract_and_parse", fake_extract)
    monkeypatch.setattr("gdelt_raw.run._filter_and_write_parquet", fake_filter_write)

    seen_pending: dict[str, list[str]] = {}

    async def _neo4j_write(parquet_base, slice_id, date):
        # Capture the pending set DURING the write (before it returns)
        seen_pending["neo4j"] = await state.list_pending("neo4j")

    async def _qdrant_write(parquet_base, slice_id, date):
        seen_pending["qdrant"] = await state.list_pending("qdrant")
        return 0

    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock(side_effect=_neo4j_write)
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock(side_effect=_qdrant_write)

    entries = [
        LastUpdateEntry(0, "m", "http://x/y.export.CSV.zip", "events", "20260425120000"),
        LastUpdateEntry(0, "m", "http://x/y.mentions.CSV.zip", "mentions", "20260425120000"),
        LastUpdateEntry(0, "m", "http://x/y.gkg.csv.zip", "gkg", "20260425120000"),
    ]
    await run_forward_slice(
        entries, state=state, parquet_base=tmp_path,
        neo4j_writer=neo4j, qdrant_writer=qdrant, tmp_dir=tmp_path / "work",
    )

    # Enqueued BEFORE the write (captured mid-call), both stores
    assert "20260425120000" in seen_pending["neo4j"]
    assert "20260425120000" in seen_pending["qdrant"]
    # Removed on success (after run completes)
    assert "20260425120000" not in await state.list_pending("neo4j")
    assert "20260425120000" not in await state.list_pending("qdrant")


@pytest.mark.asyncio
async def test_forward_skips_latest_slice_when_cdn_file_not_available(tmp_path, monkeypatch):
    """Forward sweep should tolerate GDELT lastupdate/CDN eventual consistency.

    Sometimes lastupdate.txt advertises a fresh slice before all zip files are
    readable from the CDN. That should skip the tick without advancing state;
    the scheduler will retry on the next interval.
    """
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    slice_id = "20260425210000"
    entries = [
        LastUpdateEntry(0, "m", f"http://x/{slice_id}.export.CSV.zip", "events", slice_id),
        LastUpdateEntry(0, "m", f"http://x/{slice_id}.mentions.CSV.zip", "mentions", slice_id),
        LastUpdateEntry(0, "m", f"http://x/{slice_id}.gkg.csv.zip", "gkg", slice_id),
    ]
    request = httpx.Request("GET", entries[0].url)
    response = httpx.Response(404, request=request)

    async def fake_run_forward_slice(*args, **kwargs):
        raise httpx.HTTPStatusError("not ready", request=request, response=response)

    monkeypatch.setattr("gdelt_raw.run.fetch_lastupdate", AsyncMock(return_value=entries))
    monkeypatch.setattr("gdelt_raw.run.replay_pending", AsyncMock())
    monkeypatch.setattr("gdelt_raw.run.run_forward_slice", fake_run_forward_slice)

    neo4j = MagicMock()
    qdrant = MagicMock()

    await run_forward(state, neo4j, qdrant, tmp_path)

    assert await state.get_last_slice("parquet") is None
    assert await state.get_last_slice("neo4j") is None
    assert await state.get_last_slice("qdrant") is None


# ── Forward gap-fill: lastupdate.txt announces a slice ~8 min before its files
#    exist, so "latest only" 404s on (almost) every tick and never catches up. ──


def _lastupdate_for(slice_id: str) -> list[LastUpdateEntry]:
    base = "https://data.gdeltproject.org/gdeltv2"
    return [
        LastUpdateEntry(1, "md5e", f"{base}/{slice_id}.export.CSV.zip", "events", slice_id),
        LastUpdateEntry(1, "md5m", f"{base}/{slice_id}.mentions.CSV.zip", "mentions", slice_id),
        LastUpdateEntry(1, "md5g", f"{base}/{slice_id}.gkg.csv.zip", "gkg", slice_id),
    ]


def _recording_forward_slice(state, calls, unavailable=()):
    async def fake(entries, *, state=state, verify_md5=True, **kwargs):
        sid = entries[0].slice_id
        if sid in unavailable:
            req = httpx.Request("GET", entries[0].url)
            raise httpx.HTTPStatusError(
                "not ready", request=req, response=httpx.Response(404, request=req))
        calls.append((sid, verify_md5, [e.url for e in entries]))
        await state.set_last_slice("parquet", sid)
    return fake


async def _forward_with(monkeypatch, tmp_path, *, last_done, latest, unavailable=()):
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    if last_done:
        await state.set_last_slice("parquet", last_done)
    calls: list = []
    monkeypatch.setattr("gdelt_raw.run.fetch_lastupdate",
                        AsyncMock(return_value=_lastupdate_for(latest)))
    monkeypatch.setattr("gdelt_raw.run.replay_pending", AsyncMock())
    monkeypatch.setattr("gdelt_raw.run.run_forward_slice",
                        _recording_forward_slice(state, calls, unavailable))
    await run_forward(state, MagicMock(), MagicMock(), tmp_path)
    return state, calls


@pytest.mark.asyncio
async def test_forward_catches_up_missed_slices_oldest_first(tmp_path, monkeypatch):
    state, calls = await _forward_with(
        monkeypatch, tmp_path, last_done="20260926110000", latest="20260926114500")

    assert [c[0] for c in calls] == ["20260926111500", "20260926113000", "20260926114500"]
    # historical slices: no MD5 in lastupdate -> verify off, https URLs from base_url
    assert calls[0][1] is False
    assert calls[0][2][0] == "https://data.gdeltproject.org/gdeltv2/20260926111500.export.CSV.zip"
    # the announced slice keeps its lastupdate MD5 verification
    assert calls[-1][1] is True
    assert await state.get_last_slice("parquet") == "20260926114500"


@pytest.mark.asyncio
async def test_forward_stops_at_unpublished_slice_and_retries_next_tick(tmp_path, monkeypatch):
    state, calls = await _forward_with(
        monkeypatch, tmp_path, last_done="20260926110000", latest="20260926114500",
        unavailable={"20260926114500"})

    assert [c[0] for c in calls] == ["20260926111500", "20260926113000"]
    assert await state.get_last_slice("parquet") == "20260926113000"


@pytest.mark.asyncio
async def test_forward_does_not_skip_past_a_missing_slice(tmp_path, monkeypatch):
    """Order matters: a later slice must not advance last_slice past a gap."""
    state, calls = await _forward_with(
        monkeypatch, tmp_path, last_done="20260926110000", latest="20260926114500",
        unavailable={"20260926111500"})

    assert calls == []
    assert await state.get_last_slice("parquet") == "20260926110000"


@pytest.mark.asyncio
async def test_forward_catchup_is_bounded_to_recent_window(tmp_path, monkeypatch):
    """A weeks-old last_slice must not trigger thousands of downloads per tick;
    older gaps are the backfill CLI's job."""
    from gdelt_raw.config import get_settings

    monkeypatch.setenv("GDELT_FORWARD_MAX_CATCHUP_SLICES", "4")
    get_settings.cache_clear()
    try:
        state, calls = await _forward_with(
            monkeypatch, tmp_path, last_done="20260814174500", latest="20260926114500")
    finally:
        get_settings.cache_clear()

    assert [c[0] for c in calls] == [
        "20260926110000", "20260926111500", "20260926113000", "20260926114500"]


@pytest.mark.asyncio
async def test_forward_window_records_every_discarded_slice(tmp_path, monkeypatch):
    """Slices the regular window drops are journaled with a reason, not only logged."""
    from gdelt_raw.config import get_settings

    monkeypatch.setenv("GDELT_FORWARD_MAX_CATCHUP_SLICES", "4")
    get_settings.cache_clear()
    try:
        state, calls = await _forward_with(
            monkeypatch, tmp_path, last_done="20260926100000", latest="20260926114500")
    finally:
        get_settings.cache_clear()

    assert [c[0] for c in calls] == [
        "20260926110000", "20260926111500", "20260926113000", "20260926114500"]
    # hget, not hgetall: fakeredis 2.36 + redis-py 8 skips decoding for hgetall.
    dropped = ["20260926101500", "20260926103000", "20260926104500"]
    assert [await state.r.hget("gdelt:journal:skipped", sid) for sid in dropped] == [
        "forward_window"] * 3
    assert await state.r.hlen("gdelt:journal:skipped") == 3


@pytest.mark.asyncio
async def test_forward_first_run_processes_only_announced_slice(tmp_path, monkeypatch):
    _, calls = await _forward_with(
        monkeypatch, tmp_path, last_done=None, latest="20260926114500")
    assert [c[0] for c in calls] == ["20260926114500"]


# ── GDELT sometimes never publishes a file (live 2026-09-26: 19:45 gkg 404 while
#    20:00/20:15 were complete). Stopping there forever would stall ingestion. ──


@pytest.mark.asyncio
async def test_forward_skips_slice_missing_beyond_grace_window(tmp_path, monkeypatch):
    from gdelt_raw.config import get_settings

    monkeypatch.setenv("GDELT_FORWARD_MISSING_GRACE_SLICES", "4")
    get_settings.cache_clear()
    try:
        with structlog.testing.capture_logs() as logs:
            state, calls = await _forward_with(
                monkeypatch, tmp_path, last_done="20260926190000", latest="20260926204500",
                unavailable={"20260926194500"})
    finally:
        get_settings.cache_clear()

    assert [c[0] for c in calls] == [
        "20260926191500", "20260926193000",
        "20260926200000", "20260926201500", "20260926203000", "20260926204500"]
    assert await state.get_last_slice("parquet") == "20260926204500"
    skipped = [e for e in logs if e["event"] == "gdelt_slice_missing_skipped"]
    assert [e["slice"] for e in skipped] == ["20260926194500"]


@pytest.mark.asyncio
async def test_forward_waits_for_recent_missing_slice(tmp_path, monkeypatch):
    """Within the grace window a 404 is 'not published yet': block, don't skip."""
    state, calls = await _forward_with(
        monkeypatch, tmp_path, last_done="20260926190000", latest="20260926203000",
        unavailable={"20260926194500"})

    assert [c[0] for c in calls] == ["20260926191500", "20260926193000"]
    assert await state.get_last_slice("parquet") == "20260926193000"


def test_missing_grace_default_tolerates_late_files():
    """Files ~40 min late were observed live; the default must wait longer."""
    from gdelt_raw.config import GDELTSettings

    assert GDELTSettings(_env_file=None).forward_missing_grace_slices >= 6


@pytest.mark.asyncio
async def test_older_slice_does_not_regress_forward_checkpoints(tmp_path):
    """Backfill writes historical slices through run_forward_slice while the
    forward scheduler keeps running; an old slice must never pull last_slice
    back, or the next forward tick would re-walk the whole gap."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = GDELTState(r)
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    newest, old = "20260926213000", "20260814180000"
    for store in ("parquet", "neo4j", "qdrant"):
        await state.set_last_slice(store, newest)

    neo4j = MagicMock()
    neo4j.write_from_parquet = AsyncMock()
    qdrant = MagicMock()
    qdrant.upsert_from_parquet = AsyncMock(return_value=0)

    async def fake_filter_write(parsed, slice_id, *, state, parquet_base):
        for st in ("events", "mentions", "gkg"):
            await state.set_stream_parquet(slice_id, st, "done")

    with patch("gdelt_raw.run._extract_and_parse", new=AsyncMock()), \
         patch("gdelt_raw.run._filter_and_write_parquet", new=fake_filter_write):
        entries = [
            LastUpdateEntry(0, "", f"http://x/{old}.export.CSV.zip", "events", old),
            LastUpdateEntry(0, "", f"http://x/{old}.mentions.CSV.zip", "mentions", old),
            LastUpdateEntry(0, "", f"http://x/{old}.gkg.csv.zip", "gkg", old),
        ]
        await run_forward_slice(
            entries, state=state, parquet_base=tmp_path,
            neo4j_writer=neo4j, qdrant_writer=qdrant, tmp_dir=tmp_path / "work",
            verify_md5=False,
        )

    for store in ("parquet", "neo4j", "qdrant"):
        assert await state.get_last_slice(store) == newest
    assert await state.is_slice_fully_done(old)


@pytest.mark.asyncio
async def test_cancelled_first_store_leaves_both_projections_pending(tmp_path, monkeypatch):
    import asyncio

    slice_id = "20260425120000"
    state = GDELTState(fakeredis.aioredis.FakeRedis(decode_responses=True))
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})

    async def publish(_parsed, sid, *, state, parquet_base):
        for stream in ("events", "mentions", "gkg"):
            await state.set_stream_parquet(sid, stream, "done")

    monkeypatch.setattr("gdelt_raw.run._extract_and_parse", AsyncMock())
    monkeypatch.setattr("gdelt_raw.run._filter_and_write_parquet", publish)
    neo4j = MagicMock(write_from_parquet=AsyncMock(side_effect=asyncio.CancelledError))
    qdrant = MagicMock(upsert_from_parquet=AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await run_forward_slice(
            _lastupdate_for(slice_id), state=state, parquet_base=tmp_path,
            neo4j_writer=neo4j, qdrant_writer=qdrant, tmp_dir=tmp_path / "work",
        )

    assert await state.get_last_slice("parquet") == slice_id
    assert await state.list_pending("neo4j") == [slice_id]
    assert await state.list_pending("qdrant") == [slice_id]
    qdrant.upsert_from_parquet.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_second_queue_cannot_advance_cursor_or_write_store(tmp_path, monkeypatch):
    from redis.exceptions import ResponseError

    slice_id = "20260425120000"
    state = GDELTState(fakeredis.aioredis.FakeRedis(decode_responses=True))
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    await state.r.set("gdelt:pending:qdrant", "wrong type")

    async def publish(_parsed, sid, *, state, parquet_base):
        for stream in ("events", "mentions", "gkg"):
            await state.set_stream_parquet(sid, stream, "done")

    monkeypatch.setattr("gdelt_raw.run._extract_and_parse", AsyncMock())
    monkeypatch.setattr("gdelt_raw.run._filter_and_write_parquet", publish)
    neo4j = MagicMock(write_from_parquet=AsyncMock())
    qdrant = MagicMock(upsert_from_parquet=AsyncMock())

    with pytest.raises(ResponseError):
        await run_forward_slice(
            _lastupdate_for(slice_id), state=state, parquet_base=tmp_path,
            neo4j_writer=neo4j, qdrant_writer=qdrant, tmp_dir=tmp_path / "work",
        )

    assert await state.get_last_slice("parquet") is None
    assert await state.list_pending("neo4j") == []
    neo4j.write_from_parquet.assert_not_awaited()
    qdrant.upsert_from_parquet.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_recovers_published_slice_outside_normal_catchup(tmp_path, monkeypatch):
    from gdelt_raw.writers.parquet_writer import write_stream_parquet

    state = GDELTState(fakeredis.aioredis.FakeRedis(decode_responses=True))
    state.r.info = AsyncMock(return_value={"used_memory": 0, "maxmemory": 128 * 1024**2})
    await state.r.hset(JOURNAL_META, mapping={"version": "1", "phase": "ready"})
    await state.set_last_slice("parquet", "20260425000000")
    sid = "20260425001500"
    for stream in ("events", "mentions", "gkg"):
        write_stream_parquet(
            pl.DataFrame({"fixture": [1]}), base_path=tmp_path, stream=stream,
            date="2026-04-25", slice_id=sid,
        )
    monkeypatch.setattr("gdelt_raw.run.fetch_lastupdate", AsyncMock(
        return_value=_lastupdate_for("20260425060000"),
    ))
    calls = []
    monkeypatch.setattr("gdelt_raw.run.run_forward_slice", _recording_forward_slice(state, calls))
    neo4j = MagicMock(write_from_parquet=AsyncMock())
    qdrant = MagicMock(upsert_from_parquet=AsyncMock())

    await run_forward(state, neo4j, qdrant, tmp_path)

    assert sid not in [entry[0] for entry in calls]
    neo4j.write_from_parquet.assert_awaited_once_with(tmp_path, sid, "2026-04-25")
    qdrant.upsert_from_parquet.assert_awaited_once_with(tmp_path, sid, "2026-04-25")
    assert await state.is_slice_fully_done(sid)
