"""Pending-replay: re-hydrate Neo4j and Qdrant from Parquet.

Neo4j and Qdrant replay independently — Qdrant never blocks on Neo4j.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import structlog

from gdelt_raw.config import get_settings
from gdelt_raw.state import GDELTState, Projection

log = structlog.get_logger(__name__)


def _slice_date(slice_id: str) -> str:
    # 20260425120000 → 2026-04-25
    return f"{slice_id[0:4]}-{slice_id[4:6]}-{slice_id[6:8]}"


def _parquet_exists(parquet_base: Path, stream: str, slice_id: str) -> bool:
    p = parquet_base / stream / f"date={_slice_date(slice_id)}" / f"{slice_id}.parquet"
    return p.exists()


async def apply_projection(
    state: GDELTState, store: Projection, slice_id: str, *, parquet_base: Path,
    write, verify_files: bool = True,
) -> None:
    settings = get_settings()
    timeout = settings.projection_timeout_seconds
    lease = await state.claim_projection(store, slice_id, timeout + 60)
    if lease is None:
        return
    try:
        streams = ("events", "gkg", "mentions") if store == "neo4j" else ("gkg",)
        if verify_files and not all(_parquet_exists(parquet_base, s, slice_id) for s in streams):
            raise FileNotFoundError(f"missing Parquet for {store}/{slice_id}")
        async with asyncio.timeout(timeout):
            await write(parquet_base, slice_id, _slice_date(slice_id))
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        log.error("gdelt_projection_failed", store=store, slice=slice_id, error=reason)
        await state.finish_projection(
            store, slice_id, lease, error=reason,
            retry=settings.projection_retry_seconds, maximum=settings.projection_max_attempts,
        )
    else:
        if not await state.finish_projection(store, slice_id, lease):
            log.warning("gdelt_projection_lease_expired", store=store, slice=slice_id)


async def replay_pending(
    state: GDELTState, *, parquet_base: Path, neo4j_writer, qdrant_writer,
    limit: int = 10, parallel_per_store: int = 1,
) -> None:
    # A missing mount must not consume attempts across the entire queue.
    if not parquet_base.is_dir():
        raise RuntimeError(f"GDELT Parquet dependency unavailable: {parquet_base}")

    async def replay_store(store: Projection, writer):
        due = iter(await state.due_projections(store, limit))

        async def worker():
            for slice_id in due:
                await apply_projection(
                    state, store, slice_id, parquet_base=parquet_base, write=writer,
                )

        async with asyncio.TaskGroup() as workers:
            for _ in range(parallel_per_store):
                workers.create_task(worker())

    async with asyncio.TaskGroup() as stores:
        stores.create_task(replay_store("neo4j", neo4j_writer.write_from_parquet))
        stores.create_task(replay_store("qdrant", qdrant_writer.upsert_from_parquet))


async def reconcile_forward_state(state: GDELTState) -> dict:
    """Flag stores whose last_slice trails the parquet checkpoint.

    The parquet pointer is the store-independent download gate and advances
    first; a store pointer that lags it indicates a slice whose parquet exists
    but whose store write did not confirm (WP-10 — e.g. a hard crash mid-write).
    Such slices should be in the pending set for replay_pending; this is the
    detection half. Returns the three pointers plus the list of lagging stores."""
    parquet = await state.get_last_slice("parquet")
    report: dict = {"parquet": parquet, "lagging": []}
    for store in ("neo4j", "qdrant"):
        ptr = await state.get_last_slice(store)
        report[store] = ptr
        # slice_ids are zero-padded YYYYMMDDHHMMSS → lexicographic == chronological
        if parquet is not None and (ptr is None or ptr < parquet):
            report["lagging"].append(store)
    if report["lagging"]:
        log.warning(
            "gdelt_forward_state_lag",
            parquet=parquet,
            lagging=report["lagging"],
            neo4j=report.get("neo4j"),
            qdrant=report.get("qdrant"),
        )
    return report
