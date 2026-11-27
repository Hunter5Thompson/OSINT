"""Measure a bounded replay batch with real Neo4j, Qdrant and TEI."""

import asyncio
import os
from datetime import datetime, timedelta
from statistics import median
from time import perf_counter
from types import SimpleNamespace

import httpx
import polars as pl
import pytest
from neo4j import AsyncGraphDatabase
from qdrant_client import AsyncQdrantClient
from redis.asyncio import Redis

from gdelt_raw.journal_admin import bootstrap_journal
from gdelt_raw.recovery import replay_pending
from gdelt_raw.run import _entries_from_base, run_forward_slice
from gdelt_raw.state import JOURNAL_META, PROJECTIONS, GDELTState
from gdelt_raw.writers.neo4j_writer import Neo4jWriter
from gdelt_raw.writers.qdrant_writer import (
    QdrantWriter,
    default_tei_embed,
    default_tei_embed_batch,
)
from integration_tests.gdelt_fixtures import publish_slice

pytestmark = [pytest.mark.integration, pytest.mark.live, pytest.mark.slow]

BATCH = 8
DOCS = 200
COLLECTION = "odin_gdelt_replay_fixture"


def publish_workload(base):
    start = datetime(2026, 10, 11)
    for i in range(BATCH + 3):
        clock = start + timedelta(minutes=15 * i)
        sid = clock.strftime("%Y%m%d%H%M%S")
        docs = pl.DataFrame([
            {
                "doc_id": f"gdelt:gkg:replay-fixture-{sid}-{j}",
                "url": f"https://example.org/bulletin/{sid}/{j}",
                "gdelt_date": clock,
                "source_name": "example.org",
                "themes": ["WATER_MONITORING", "LOCAL_COMMUNITY"],
            }
            for j in range(DOCS)
        ])
        publish_slice(base, sid, docs)
        yield sid


@pytest.fixture
def tei_url():
    url = os.environ.get("ODIN_TEST_TEI_URL", "").strip().rstrip("/")
    if not url:
        pytest.fail("Set ODIN_TEST_TEI_URL to a running TEI embedding endpoint")
    return url


async def test_replay_drains_batch_with_concurrent_forward(
    tei_url, journal_container, neo4j_endpoint, qdrant_url, tmp_path, record_property,
):
    base = tmp_path / "parquet"
    warmup, baseline, *backlog, current = publish_workload(base)
    uri, password = neo4j_endpoint
    graph = Neo4jWriter(uri=uri, user="neo4j", password=password)
    qdrant = AsyncQdrantClient(qdrant_url)
    calls: list[float] = []

    async with (
        Redis.from_url(journal_container.redis_url, decode_responses=True) as redis,
        httpx.AsyncClient(timeout=60) as http,
    ):
        state = GDELTState(redis)
        await bootstrap_journal(state, "20261010234500")
        await redis.hset(JOURNAL_META, "phase", "ready")

        async def embed(text):
            return await default_tei_embed(text, tei_url=tei_url)

        async def embed_batch(texts):
            started = perf_counter()
            vectors = await default_tei_embed_batch(texts, tei_url=tei_url, client=http)
            calls.append(perf_counter() - started)
            return vectors

        vector = QdrantWriter(
            client=qdrant, embed=embed, embed_batch=embed_batch, collection=COLLECTION,
        )
        entered_replay = asyncio.Event()
        entered_forward = asyncio.Event()

        async def project(base, sid, date):
            if sid in backlog:
                entered_replay.set()
                await entered_forward.wait()
            elif sid == current:
                entered_forward.set()
            return await vector.upsert_from_parquet(base, sid, date)

        writer = SimpleNamespace(upsert_from_parquet=project)

        async def forward(sid):
            started = perf_counter()
            await run_forward_slice(
                _entries_from_base(sid), state=state, parquet_base=base,
                neo4j_writer=graph, qdrant_writer=writer, tmp_dir=tmp_path / "downloads",
            )
            assert await state.is_slice_fully_done(sid)
            return perf_counter() - started

        try:
            await graph.ensure_schema()
            await forward(warmup)
            calls.clear()
            forward_alone = await forward(baseline)
            tei_alone = median(calls)
            calls.clear()

            queued_at = perf_counter()
            for sid in backlog:
                await state.commit_slice(sid, advance=False, recovered=True)

            started = perf_counter()
            async with asyncio.timeout(90), asyncio.TaskGroup() as tasks:
                tasks.create_task(replay_pending(
                    state, parquet_base=base, neo4j_writer=graph, qdrant_writer=writer,
                    limit=BATCH, parallel_per_store=2,
                ))
                await asyncio.wait_for(entered_replay.wait(), 15)
                forward_loaded = await forward(current)
            elapsed = perf_counter() - started
            for sid in backlog:
                assert await state.is_slice_fully_done(sid), sid
            for store in PROJECTIONS:
                assert await state.list_pending(store) == []
            assert await state.get_last_slice("parquet") == current

            expected_docs = (BATCH + 3) * DOCS
            assert (await qdrant.count(COLLECTION, exact=True)).count == expected_docs
            async with AsyncGraphDatabase.driver(uri, auth=("neo4j", password)) as driver:
                records, _, _ = await driver.execute_query(
                    "MATCH (d:GDELTDocument) RETURN count(d) AS documents",
                )
                assert records[0]["documents"] == expected_docs
            record_property("confirmed_projections", 2 * BATCH)
            record_property("replay_and_forward_seconds", elapsed)
            record_property("projected_confirmations_per_hour", 2 * BATCH * 3600 / elapsed)
            record_property("oldest_queue_age_seconds", started - queued_at)
            record_property("forward_alone_seconds", forward_alone)
            record_property("forward_under_replay_seconds", forward_loaded)
            record_property("tei_median_alone_ms", 1000 * tei_alone)
            record_property("tei_median_under_replay_ms", 1000 * median(calls))
        finally:
            await graph.close()
            await vector.close()
