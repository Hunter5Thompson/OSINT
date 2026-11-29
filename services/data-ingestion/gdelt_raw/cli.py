"""click-based CLI for GDELT raw ingestion."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import click
import httpx
import redis.asyncio as aioredis

from gdelt_raw.backfill import BackfillQueue
from gdelt_raw.clients import open_clients, open_journal_redis
from gdelt_raw.config import get_settings
from gdelt_raw.inventory import inventory_slice
from gdelt_raw.journal_admin import bootstrap_journal, restore_journal, snapshot_journal
from gdelt_raw.journal_retention import compact_journal
from gdelt_raw.recovery import reconcile_forward_state, replay_pending
from gdelt_raw.run import (
    enumerate_slices_for_range,
    process_backfill,
    run_backfill,
    run_forward,
)
from gdelt_raw.state import PROJECTIONS, GDELTState


def _run(coro):
    return asyncio.run(coro)


def _bool_env(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).lower() in {"1", "true", "yes"}


@click.group()
def main():
    """GDELT raw-files ingestion CLI."""


@main.group()
def journal():
    """Initialize, snapshot or restore the dedicated GDELT Redis journal."""


@journal.command("bootstrap")
@click.option("--last-confirmed", required=True, help="Last confirmed UTC slice ID")
@click.option("--inventory", "inventory_path", type=click.Path(path_type=Path, exists=True))
def bootstrap(last_confirmed: str, inventory_path: Path | None):
    """Set an explicit lower bound for an empty journal."""
    async def _go():
        async with open_journal_redis() as redis:
            await bootstrap_journal(GDELTState(redis), last_confirmed, inventory=inventory_path)
    _run(_go())
    click.echo("Journal in catch-up mode")


@journal.command("snapshot")
@click.argument("output", type=click.Path(path_type=Path, dir_okay=False))
@click.option("--legacy", is_flag=True, help="Read paused GDELT state from REDIS_URL")
def snapshot(output: Path, legacy: bool):
    """Save an offline, paused-state snapshot."""
    async def _go():
        if legacy:
            url = os.environ.get("REDIS_URL")
            if not url:
                raise click.ClickException("Legacy snapshot requires REDIS_URL")
            redis = aioredis.from_url(url, decode_responses=True, socket_connect_timeout=5)
        else:
            redis = open_journal_redis()
        async with redis:
            n = await snapshot_journal(redis, output, legacy=legacy)
        click.echo(f"Snapshotted {n} GDELT keys")
    _run(_go())


@journal.command("restore")
@click.argument("source", type=click.Path(path_type=Path, exists=True, dir_okay=False))
def restore(source: Path):
    """Verify a snapshot and restore it into an empty or interrupted target."""
    async def _go():
        async with open_journal_redis() as redis:
            report = await restore_journal(GDELTState(redis), source)
        click.echo(json.dumps(report, sort_keys=True))
    _run(_go())


@journal.command("reconcile-job")
@click.argument("job_id")
@click.option("--from", "start", type=click.DateTime(), required=True)
@click.option("--to", "end", type=click.DateTime(), required=True)
def reconcile_job(job_id: str, start: datetime, end: datetime):
    """Reconstitute missing membership only from the confirmed original scope."""
    if end < start:
        raise click.ClickException("Backfill end precedes start")

    async def _go():
        async with open_journal_redis() as redis:
            state = GDELTState(redis)
            await state.journal_phase()
            missing = await BackfillQueue(state, job_id).reconcile_scope(
                list(enumerate_slices_for_range(start, end)),
            )
        click.echo(f"Reconciled {missing} missing slice assignments for {job_id}")
    _run(_go())


@journal.command("inventory")
@click.option("--from", "start", type=click.DateTime(), required=True)
@click.option("--to", "end", type=click.DateTime(), required=True)
def inventory(start: datetime, end: datetime):
    """Emit read-only per-slice projection coverage for an explicit UTC window."""
    if end < start:
        raise click.ClickException("Inventory end precedes start")

    async def _go():
        base = Path(get_settings().parquet_path)
        if not base.is_dir():
            raise click.ClickException(f"Parquet dependency unavailable: {base}")
        clients = await open_clients()
        try:
            for sid in enumerate_slices_for_range(start, end):
                info = await inventory_slice(base, sid, neo4j=clients.neo4j, qdrant=clients.qdrant)
                click.echo(json.dumps(info, sort_keys=True))
        finally:
            await clients.aclose()
    _run(_go())


@journal.command("compact")
@click.option("--batch-size", type=click.IntRange(min=1, max=1000), default=100)
def compact(batch_size: int):
    """Compact completed state at least 90 days old in a bounded batch."""
    async def _go():
        async with open_journal_redis() as redis:
            result = await compact_journal(GDELTState(redis), batch_size=batch_size)
        click.echo(json.dumps(result, sort_keys=True))
    _run(_go())


@journal.command("replay")
@click.option("--limit-per-store", type=click.IntRange(min=1), required=True)
@click.option("--seconds", type=click.FloatRange(min=0, min_open=True), required=True)
@click.option("--parallel-per-store", type=click.IntRange(min=1), default=1)
def replay(limit_per_store: int, seconds: float, parallel_per_store: int):
    """Replay a bounded batch through the shared projection journal."""
    async def _go():
        clients = await open_clients()
        try:
            await clients.state.journal_phase(ready_only=True)
            if await clients.state.memory_status() >= 0.85:
                raise click.ClickException("Journal memory is critical. Batch replay is deferred.")
            try:
                async with asyncio.timeout(seconds):
                    await replay_pending(
                        clients.state, parquet_base=Path(get_settings().parquet_path),
                        neo4j_writer=clients.neo4j, qdrant_writer=clients.qdrant,
                        limit=limit_per_store, parallel_per_store=parallel_per_store,
                    )
            except TimeoutError:
                click.echo("Replay budget exhausted. Unconfirmed projections remain queued.")
        finally:
            await clients.aclose()
    _run(_go())


@journal.command("retry")
@click.argument("store", type=click.Choice(PROJECTIONS))
@click.argument("slice_id")
def retry_quarantined(store, slice_id):
    """Make an explicitly selected quarantined projection due again."""
    async def _go():
        async with open_journal_redis() as redis:
            state = GDELTState(redis)
            await state.journal_phase(ready_only=True)
            if not await state.retry_quarantined(store, slice_id):
                raise click.ClickException("Projection is not quarantined")
        click.echo(f"Requeued {store}/{slice_id}")
    _run(_go())


@main.command()
@click.option("--job", "job_id", help="Include open and failed slices for this backfill job")
def status(job_id: str | None):
    """Show last processed slice and pending counts."""
    async def _go():
        clients = await open_clients()
        state = clients.state
        try:
            click.echo(f"Journal phase: {await state.journal_phase()}")
            if job_id is not None:
                queue = BackfillQueue(state, job_id)
                click.echo(f"Job {job_id}: {await queue.status() or 'unknown'}")
                pending = await state.r.zrange(queue.prefix + "pending", 0, -1)
                failed = sorted(await state.r.smembers(queue.prefix + "failed"))
                for sid in pending:
                    click.echo(f"open {sid}")
                for sid in failed:
                    reason = await state.r.get(queue.prefix + f"failed:{sid}:reason")
                    click.echo(f"failed {sid}: {reason}")
            for store in ("parquet", "neo4j", "qdrant"):
                last = await state.get_last_slice(store)
                click.echo(f"last_slice[{store:>7}]: {last}")
            for store in ("neo4j", "qdrant"):
                pending = await state.list_pending(store, limit=100)
                click.echo(f"pending[{store:>6}]: {len(pending)} (up to 100 shown)")
            for store in PROJECTIONS:
                quarantined = await state.r.hgetall(f"gdelt:quarantine:{store}")
                for sid, detail in sorted(quarantined.items()):
                    click.echo(f"quarantine[{store}] {sid}: {detail}")
        finally:
            await clients.aclose()
    _run(_go())


@main.command()
def reconcile():
    """Report stores whose last_slice trails the parquet checkpoint (WP-10)."""
    async def _go():
        clients = await open_clients()
        state = clients.state
        try:
            report = await reconcile_forward_state(state)
            click.echo(f"parquet last_slice: {report['parquet']}")
            for store in ("neo4j", "qdrant"):
                flag = "  LAGS" if store in report["lagging"] else ""
                click.echo(f"{store:>7} last_slice: {report[store]}{flag}")
            if report["lagging"]:
                click.echo(f"\nLagging: {report['lagging']} — run `forward` "
                           f"or `resume <job>` to replay pending slices.")
        finally:
            await clients.aclose()
    _run(_go())


@main.command()
def forward():
    """Run a single forward tick."""
    async def _go():
        settings = get_settings()
        clients = await open_clients()
        state, neo4j, qdrant = clients.state, clients.neo4j, clients.qdrant
        try:
            await run_forward(state, neo4j, qdrant, Path(settings.parquet_path))
        finally:
            await clients.aclose()
    _run(_go())
    click.echo("forward tick complete")


# Minute precision lets a backfill target a gap's exact slices instead of whole days.
_BACKFILL_FORMATS = ["%Y-%m-%d", "%Y-%m-%dT%H:%M"]


@main.command()
@click.option("--from", "from_date", required=True,
              type=click.DateTime(formats=_BACKFILL_FORMATS),
              help="Backfill start (inclusive, UTC), YYYY-MM-DD or YYYY-MM-DDTHH:MM")
@click.option("--to", "to_date", default=None,
              type=click.DateTime(formats=_BACKFILL_FORMATS),
              help="Backfill end (inclusive, UTC), YYYY-MM-DD or YYYY-MM-DDTHH:MM; "
                   "default=yesterday UTC")
@click.option("--parallel", default=4, type=int)
def backfill(from_date: datetime, to_date: datetime | None, parallel: int):
    """Historical backfill."""
    _now = datetime.now(UTC).replace(tzinfo=None)
    to_date = to_date or (_now - timedelta(days=1))
    job_id = f"backfill-{_now.strftime('%Y-%m-%d')}-{uuid.uuid4().hex[:4]}"
    click.echo(f"Job: {job_id}  {from_date:%Y-%m-%d %H:%M} → {to_date:%Y-%m-%d %H:%M}")

    async def _go():
        settings = get_settings()
        clients = await open_clients()
        state, neo4j, qdrant = clients.state, clients.neo4j, clients.qdrant
        try:
            await run_backfill(
                from_date, to_date,
                state=state, neo4j_writer=neo4j, qdrant_writer=qdrant,
                parquet_base=Path(settings.parquet_path),
                job_id=job_id, parallel=parallel,
            )
        finally:
            await clients.aclose()
    _run(_go())


@main.command()
@click.argument("job_id")
def resume(job_id: str):
    """Resume open, failed or expired slices under the existing backfill job ID."""
    async def _go():
        settings = get_settings()
        clients = await open_clients()
        state, neo4j, qdrant = clients.state, clients.neo4j, clients.qdrant
        try:
            await state.journal_phase(ready_only=True)
            n = await BackfillQueue(state, job_id).requeue_failed()
            click.echo(f"Re-enqueued {n} failed slice(s) for job {job_id}")
            status = await process_backfill(
                job_id, state=state, parquet_base=Path(settings.parquet_path),
                neo4j_writer=neo4j, qdrant_writer=qdrant,
                parallel=settings.backfill_parallel_slices,
            )
            click.echo(f"Job {job_id}: {status}")
        finally:
            await clients.aclose()
    _run(_go())


@main.command()
def doctor():
    """Health-check all dependencies."""
    async def _check():
        settings = get_settings()
        errors = []
        state = neo4j = qdrant = None

        # GDELT CDN
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
                r = await c.get(f"{settings.base_url}/lastupdate.txt")
                r.raise_for_status()
            click.echo("GDELT CDN:       ✓")
        except Exception as e:
            click.echo(f"GDELT CDN:       ✗ {e}")
            errors.append("gdelt")

        # Parquet volume
        path = Path(settings.parquet_path)
        if path.exists() and os.access(path, os.W_OK):
            click.echo(f"Parquet volume:  ✓ {path} (writable)")
        else:
            click.echo(f"Parquet volume:  ✗ {path} missing/not-writable")
            errors.append("parquet")

        # Redis
        try:
            clients = await open_clients()
            state, neo4j, qdrant = clients.state, clients.neo4j, clients.qdrant
            phase = await state.journal_phase()
            click.echo(f"GDELT journal:   ✓ version=1 phase={phase}")
        except Exception as e:
            click.echo(f"GDELT journal:   ✗ {e}")
            errors.append("redis")

        # Neo4j
        try:
            async with neo4j._driver.session() as s:
                await s.run("RETURN 1")
            click.echo("Neo4j:           ✓")
        except Exception as e:
            click.echo(f"Neo4j:           ✗ {e}")
            errors.append("neo4j")

        # Qdrant — real call, not just assume
        try:
            cols = await qdrant._client.get_collections()
            names = [c.name for c in cols.collections]
            click.echo(f"Qdrant:          ✓ collections={names}")
        except Exception as e:
            click.echo(f"Qdrant:          ✗ {e}")
            errors.append("qdrant")

        # TEI — send a tiny embedding to confirm the dim
        try:
            tei_url = os.getenv("TEI_EMBED_URL", "http://localhost:8001")
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(f"{tei_url}/embed", json={"inputs": "health"})
                r.raise_for_status()
                data = r.json()
                vec = data[0] if isinstance(data[0], list) else data
                click.echo(f"TEI:             ✓ dim={len(vec)}")
        except Exception as e:
            click.echo(f"TEI:             ✗ {e}")
            errors.append("tei")

        if state is not None and neo4j is not None and qdrant is not None:
            with contextlib.suppress(Exception):
                await clients.aclose()

        # Filter config summary (quick sanity check)
        click.echo(f"Filter mode:     {settings.filter_mode}")
        click.echo(f"CAMEO roots:     {settings.cameo_root_allowlist}")
        click.echo(f"Themes: α={len(settings.theme_allowlist)} "
                   f"nuclear={len(settings.nuclear_override_themes)}")

        if errors:
            raise SystemExit(1)

    _run(_check())


@main.command()
def config():
    """Dump current settings."""
    settings = get_settings()
    click.echo(json.dumps(settings.model_dump(), indent=2, default=str))


if __name__ == "__main__":
    main()
