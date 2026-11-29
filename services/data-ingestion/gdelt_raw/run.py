"""Forward and backfill orchestration for GDELT raw ingestion."""

from __future__ import annotations

import asyncio
import fcntl
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import count, islice
from pathlib import Path

import httpx
import polars as pl
import structlog

from gdelt_raw.backfill import BackfillQueue
from gdelt_raw.config import get_settings
from gdelt_raw.downloader import (
    LastUpdateEntry,
    download_slice,
    fetch_lastupdate,
)
from gdelt_raw.filter import FilterResult, apply_filters
from gdelt_raw.parser import parse_events, parse_gkg, parse_mentions
from gdelt_raw.recovery import apply_projection, replay_pending
from gdelt_raw.state import JOURNAL_META, JOURNAL_SKIPPED, STREAMS, GDELTState
from gdelt_raw.writers.parquet_writer import (
    confirm_published_slice,
    write_stream_parquet,
)

log = structlog.get_logger(__name__)


@dataclass
class ParsedSlice:
    events_df: pl.DataFrame
    mentions_df: pl.DataFrame
    gkg_df: pl.DataFrame
    stream_states: dict[str, str]   # "done" | "failed"


class GDELTSliceIncompleteError(RuntimeError):
    """Raised when one or more raw streams failed before all parquet files exist."""


def _slice_date(slice_id: str) -> str:
    return f"{slice_id[0:4]}-{slice_id[4:6]}-{slice_id[6:8]}"


async def _extract_and_parse(
    entries: list[LastUpdateEntry], tmp_dir: Path,
    *, verify_md5: bool = True,
) -> ParsedSlice:
    settings = get_settings()
    downloads = await asyncio.gather(*[
        download_slice(e, tmp_dir, verify_md5=verify_md5) for e in entries
    ])
    extracted: dict[str, Path] = {}
    for entry, zpath in zip(entries, downloads, strict=True):
        with zipfile.ZipFile(zpath) as z:
            z.extractall(tmp_dir)
            names = z.namelist()
            extracted[entry.stream] = tmp_dir / names[0]

    stream_states = {}
    quarantine = tmp_dir / "quarantine"
    ev_res = parse_events(extracted["events"], quarantine_dir=quarantine)
    me_res = parse_mentions(extracted["mentions"], quarantine_dir=quarantine)
    gk_res = parse_gkg(extracted["gkg"], quarantine_dir=quarantine)
    for name, res in [("events", ev_res), ("mentions", me_res), ("gkg", gk_res)]:
        stream_states[name] = (
            "failed" if res.parse_error_pct > settings.max_parse_error_pct else "done"
        )

    return ParsedSlice(
        events_df=ev_res.df, mentions_df=me_res.df, gkg_df=gk_res.df,
        stream_states=stream_states,
    )


@asynccontextmanager
async def _publish_lock(parquet_base: Path, slice_id: str):
    # Shard local filesystem locks to keep their number bounded. The protected
    # section performs only local writes, never awaits external services.
    directory = parquet_base / ".publish-locks"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / str(int(slice_id) % 127)).open("ab") as file:
        while True:
            try:
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        yield


async def _filter_and_write_parquet(
    parsed: ParsedSlice, slice_id: str, *,
    state: GDELTState, parquet_base: Path,
) -> FilterResult | None:
    from gdelt_raw.transform import (
        canonicalize_events,
        canonicalize_gkg,
        canonicalize_mentions,
    )
    settings = get_settings()
    fr = apply_filters(
        parsed.events_df, parsed.mentions_df, parsed.gkg_df,
        cameo_roots=settings.cameo_root_allowlist,
        theme_alpha=settings.theme_allowlist,
        theme_nuclear_override=settings.nuclear_override_themes,
    )
    # Canonicalize BEFORE persisting — parquet holds writer-schema directly.
    canonical = {
        "events": canonicalize_events(fr.events) if parsed.stream_states["events"] == "done"
                  else None,
        "gkg": canonicalize_gkg(fr.gkg) if parsed.stream_states["gkg"] == "done"
               else None,
        "mentions": canonicalize_mentions(fr.mentions) if parsed.stream_states["mentions"] == "done"
                    else None,
    }
    date = _slice_date(slice_id)
    async with _publish_lock(parquet_base, slice_id):
        complete = confirm_published_slice(parquet_base, slice_id)
        if not complete and all(df is not None for df in canonical.values()):
            for stream, df in canonical.items():
                write_stream_parquet(df, base_path=parquet_base, stream=stream,
                                     date=date, slice_id=slice_id)
            complete = True
    for stream in STREAMS:
        await state.set_stream_parquet(slice_id, stream, "done" if complete else "failed")
    return fr


async def run_forward_slice(
    entries: list[LastUpdateEntry],
    *,
    state: GDELTState,
    parquet_base: Path,
    neo4j_writer,
    qdrant_writer,
    tmp_dir: Path,
    verify_md5: bool = True,
    advance: bool = True,
) -> None:
    slice_id = entries[0].slice_id
    log.info("gdelt_forward_start", slice=slice_id, verify_md5=verify_md5)

    work = tmp_dir / slice_id
    work.mkdir(parents=True, exist_ok=True)

    if confirm_published_slice(parquet_base, slice_id):
        await state.commit_slice(slice_id, advance=advance, recovered=True)
    else:
        parsed = await _extract_and_parse(entries, work, verify_md5=verify_md5)
        await _filter_and_write_parquet(parsed, slice_id, state=state,
                                        parquet_base=parquet_base)
        parquet_states = {s: await state.get_stream_parquet(slice_id, s) for s in STREAMS}
        if any(value != "done" for value in parquet_states.values()):
            log.error("gdelt_slice_incomplete", slice=slice_id, streams=parquet_states)
            raise GDELTSliceIncompleteError(
                f"incomplete GDELT slice {slice_id}: parquet stream states={parquet_states}"
            )
        await state.commit_slice(slice_id, advance=advance)

    await apply_projection(
        state, "neo4j", slice_id, parquet_base=parquet_base,
        write=neo4j_writer.write_from_parquet, verify_files=False,
    )
    await apply_projection(
        state, "qdrant", slice_id, parquet_base=parquet_base,
        write=qdrant_writer.upsert_from_parquet, verify_files=False,
    )

    log.info("gdelt_forward_done", slice=slice_id)


async def recover_published_slices(
    state: GDELTState, parquet_base: Path, after: str,
) -> None:
    """Recover durable publications in the open cursor interval before catch-up."""
    oldest_date = f"date={_slice_date(after)}"
    for partition in sorted((parquet_base / "events").glob("date=*")):
        if partition.name < oldest_date:
            continue
        for file in sorted(partition.glob("*.parquet")):
            sid = file.stem
            if len(sid) != 14 or not sid.isascii() or not sid.isdigit() or sid <= after:
                continue
            if await state.is_slice_fully_done(sid):
                continue
            async with _publish_lock(parquet_base, sid):
                complete = confirm_published_slice(parquet_base, sid)
            if complete:
                await state.commit_slice(sid, advance=False, recovered=True)


async def run_forward(state: GDELTState, neo4j_writer, qdrant_writer,
                     parquet_base: Path) -> None:
    """Entry point called by scheduler and the CLI."""
    settings = get_settings()
    phase = await state.journal_phase()
    await state.memory_status()
    last_done = await state.get_last_slice("parquet")
    if last_done is not None:
        async with asyncio.timeout(settings.forward_timeout_seconds):
            await recover_published_slices(state, parquet_base, last_done)
    try:
        async with asyncio.timeout(settings.scheduled_replay_timeout_seconds):
            await replay_pending(state, parquet_base=parquet_base,
                                 neo4j_writer=neo4j_writer, qdrant_writer=qdrant_writer)
    except TimeoutError:
        log.warning("gdelt_scheduled_replay_budget_exhausted")
    async with asyncio.timeout(settings.forward_timeout_seconds):
        await _forward_tick(state, neo4j_writer, qdrant_writer, parquet_base, phase, last_done)
    if phase == "ready":
        try:
            async with asyncio.timeout(settings.automatic_backfill_budget_seconds):
                await resume_active_backfill(state, neo4j_writer, qdrant_writer, parquet_base)
        except TimeoutError:
            log.warning("gdelt_automatic_backfill_budget_exhausted")


async def _forward_tick(
    state: GDELTState, neo4j_writer, qdrant_writer, parquet_base: Path,
    phase: str, last_done: str | None,
) -> None:
    by_slice: dict[str, list[LastUpdateEntry]] = {}
    for entry in await fetch_lastupdate():
        by_slice.setdefault(entry.slice_id, []).append(entry)
    latest_slice = max(by_slice)
    settings = get_settings()
    limit = settings.forward_max_catchup_slices
    target = latest_slice
    if phase == "catchup":
        if last_done is None:
            raise RuntimeError("GDELT catch-up has no confirmed lower bound")
        await state.r.hsetnx(JOURNAL_META, "catchup_target", latest_slice)
        target = await state.r.hget(JOURNAL_META, "catchup_target")
        fmt = "%Y%m%d%H%M%S"
        start = datetime.strptime(last_done, fmt) + timedelta(minutes=15)
        todo = islice(enumerate_slices_for_range(start, datetime.strptime(target, fmt)), limit)
    else:
        todo, dropped = _forward_slice_ids(last_done, latest_slice, limit)
        if dropped:
            await state.r.hset(JOURNAL_SKIPPED, mapping=dict.fromkeys(dropped, "forward_window"))
    # lastupdate.txt announces a slice minutes before its files exist, so walk
    # oldest -> newest and stop at the first unpublished one without advancing
    # state; the next tick resumes there. A slice still missing well behind the
    # announced one was never published (GDELT drops files) and is skipped.
    # Older slices carry no MD5.
    for sid in todo:
        announced = by_slice.get(sid)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                await run_forward_slice(
                    announced or _entries_from_base(sid),
                    state=state, parquet_base=parquet_base,
                    neo4j_writer=neo4j_writer, qdrant_writer=qdrant_writer,
                    tmp_dir=Path(tmp), verify_md5=announced is not None,
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    if (_slices_between(sid, latest_slice)
                            >= settings.forward_missing_grace_slices):
                        log.warning("gdelt_slice_missing_skipped", slice=sid,
                                    url=str(exc.request.url), latest=latest_slice)
                        if phase == "catchup":
                            await state.r.hset(JOURNAL_SKIPPED, sid, "upstream_404")
                            await state.advance_last_slice("parquet", sid)
                        continue
                    log.warning(
                        "gdelt_latest_slice_unavailable",
                        slice=sid,
                        url=str(exc.request.url),
                        status=exc.response.status_code,
                    )
                    return
                raise
    if phase == "catchup":
        cursor = await state.get_last_slice("parquet")
        if cursor < target:
            return
        if _slices_between(cursor, latest_slice) > limit // 2:
            # Hand over only with half the regular window free: a tick that fires
            # late must still fit the window, or its oldest cutover slices drop.
            await state.r.hset(JOURNAL_META, "catchup_target", latest_slice)
            return
        await state.r.hset(JOURNAL_META, "phase", "ready")
        log.info("gdelt_journal_catchup_complete", target=target, latest=latest_slice)


def _slices_between(older: str, newer: str) -> int:
    fmt = "%Y%m%d%H%M%S"
    delta = datetime.strptime(newer, fmt) - datetime.strptime(older, fmt)
    return int(delta.total_seconds() // 900)


def _entries_from_base(slice_id: str) -> list[LastUpdateEntry]:
    """Slice file entries built from base_url (no MD5 — not in lastupdate.txt)."""
    base = get_settings().base_url
    return [
        LastUpdateEntry(0, "", f"{base}/{slice_id}.export.CSV.zip", "events", slice_id),
        LastUpdateEntry(0, "", f"{base}/{slice_id}.mentions.CSV.zip", "mentions", slice_id),
        LastUpdateEntry(0, "", f"{base}/{slice_id}.gkg.csv.zip", "gkg", slice_id),
    ]


def _forward_slice_ids(
    last_done: str | None, latest: str, max_slices: int,
) -> tuple[list[str], list[str]]:
    """Slices after ``last_done`` up to ``latest``, capped to the newest ``max_slices``.

    Returns ``(todo, dropped)``; ``dropped`` are the older slices the cap discards.
    """
    if last_done is None:
        return [latest], []
    fmt = "%Y%m%d%H%M%S"
    start = datetime.strptime(last_done, fmt) + timedelta(minutes=15)
    ids = list(enumerate_slices_for_range(start, datetime.strptime(latest, fmt)))
    if len(ids) > max_slices:
        log.warning("gdelt_forward_gap_exceeds_catchup", first_missing=ids[0],
                    resume_from=ids[-max_slices], skipped=len(ids) - max_slices)
        return ids[-max_slices:], ids[:-max_slices]
    return ids, []


# ---------------------------------------------------------------------------
# Backfill — resumable, parallel slice processing over a date range.
# ---------------------------------------------------------------------------


def enumerate_slices_for_range(start: datetime, end: datetime) -> Iterator[str]:
    """Yield slice_ids at 15-min steps, inclusive of both endpoints (aligned to :00,:15,:30,:45)."""
    start = start.replace(minute=(start.minute // 15) * 15, second=0, microsecond=0)
    cur = start
    while cur <= end:
        yield cur.strftime("%Y%m%d%H%M%S")
        cur = cur + timedelta(minutes=15)


@dataclass
class BackfillJob:
    job_id: str
    total: int


async def initialize_backfill(
    state: GDELTState, *, job_id: str, start: datetime, end: datetime,
) -> BackfillJob:
    if end < start:
        raise ValueError("backfill end precedes start")
    slice_ids = list(enumerate_slices_for_range(start, end))
    total = await BackfillQueue(state, job_id).initialize(slice_ids)
    return BackfillJob(job_id=job_id, total=total)


async def run_backfill(
    start: datetime, end: datetime, *,
    state: GDELTState, neo4j_writer, qdrant_writer,
    parquet_base: Path, job_id: str, parallel: int = 4,
) -> None:
    await state.journal_phase(ready_only=True)
    if await state.memory_status() >= 0.85:
        raise RuntimeError("Journal memory is critical. New backfill jobs are deferred.")
    job = await initialize_backfill(state, job_id=job_id, start=start, end=end)
    log.info("gdelt_backfill_start", job_id=job_id, total=job.total)
    await process_backfill(
        job_id, state=state, neo4j_writer=neo4j_writer, qdrant_writer=qdrant_writer,
        parquet_base=parquet_base, parallel=parallel,
    )


async def process_backfill(
    job_id: str, *, state: GDELTState, neo4j_writer, qdrant_writer,
    parquet_base: Path, parallel: int, limit: int | None = None,
) -> str:
    if parallel < 1:
        raise ValueError("backfill parallelism must be positive")
    queue = BackfillQueue(state, job_id)
    timeout = get_settings().backfill_slice_timeout_seconds
    slots = count() if limit is None else iter(range(limit))

    async def worker():
        for _ in slots:
            claim = await queue.claim(timeout + 60)
            if claim is None:
                return
            sid, token = claim
            error = ""
            try:
                async with asyncio.timeout(timeout):
                    if not await state.is_slice_fully_done(sid):
                        with tempfile.TemporaryDirectory() as tmp:
                            await run_forward_slice(
                                _entries_from_base(sid), state=state, parquet_base=parquet_base,
                                neo4j_writer=neo4j_writer, qdrant_writer=qdrant_writer,
                                tmp_dir=Path(tmp), verify_md5=False, advance=False,
                            )
                    if not await state.is_slice_fully_done(sid):
                        states = {
                            store: await state.get_store_state(sid, store)
                            for store in ("neo4j", "qdrant")
                        }
                        error = f"unconfirmed projections: {states}"
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            if error:
                log.error("gdelt_backfill_slice_failed", job_id=job_id, slice=sid, error=error)
            await queue.finish(sid, token, error=error)

    workers = [asyncio.create_task(worker()) for _ in range(parallel)]
    try:
        await asyncio.gather(*workers)
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
    status = await queue.status()
    log.info("gdelt_backfill_status", job_id=job_id, status=status)
    return status


async def resume_active_backfill(
    state: GDELTState, neo4j_writer, qdrant_writer, parquet_base: Path,
) -> None:
    """Reclaim due work from one already authorized job per scheduler tick."""
    settings = get_settings()
    async for key in state.r.scan_iter(match="gdelt:backfill:*:state", count=100):
        if await state.r.get(key) != "running":
            continue
        job_id = key.removeprefix("gdelt:backfill:").removesuffix(":state")
        queue = BackfillQueue(state, job_id)
        if await queue.has_due():
            await process_backfill(
                job_id, state=state, neo4j_writer=neo4j_writer, qdrant_writer=qdrant_writer,
                parquet_base=parquet_base, parallel=settings.backfill_parallel_slices,
                limit=settings.automatic_backfill_batch_size,
            )
            return
