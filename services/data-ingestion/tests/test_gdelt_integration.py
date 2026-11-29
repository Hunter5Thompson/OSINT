"""Opt-in full forward fixture against explicitly marked disposable stores.

No application defaults or production store discovery. Missing isolation
configuration/markers is a failure, before any fixture write. The TEI input
is explicit and inference-only; it is not a data store mutation.
"""

from __future__ import annotations

import os
from pathlib import Path

import polars as pl
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.live]

FIXTURES = Path(__file__).parent / "fixtures" / "gdelt"


@pytest.mark.asyncio
async def test_full_forward_tick_against_real_stores(tmp_path):
    """Run every existing assertion against disposable Neo4j/Qdrant/Redis."""
    from integration_tests.disposable_stores import (
        require_disposable_config,
        verify_disposable_markers,
    )

    inputs = require_disposable_config(os.environ)
    import redis.asyncio as aioredis
    from qdrant_client import AsyncQdrantClient

    from gdelt_raw.inventory import inventory_slice
    from gdelt_raw.journal_admin import bootstrap_journal
    from gdelt_raw.parser import parse_events, parse_gkg, parse_mentions
    from gdelt_raw.recovery import replay_pending
    from gdelt_raw.run import ParsedSlice, _entries_from_base, run_forward_slice
    from gdelt_raw.state import GDELTState
    from gdelt_raw.writers.neo4j_writer import Neo4jWriter
    from gdelt_raw.writers.qdrant_writer import QdrantWriter, default_tei_embed

    slice_id = "99990425120000"  # test-sentinel slice_id, safe to clean up
    date = "9999-04-25"

    r = aioredis.from_url(
        inputs["HN_TEST_REDIS_URL"],
        decode_responses=True,
    )
    state = GDELTState(r)

    neo4j = Neo4jWriter(
        uri=inputs["HN_TEST_NEO4J_URI"],
        user="neo4j",
        password=inputs["HN_TEST_NEO4J_PASSWORD"],
    )
    qclient = AsyncQdrantClient(url=inputs["HN_TEST_QDRANT_URL"])

    async def embed(text: str):
        return await default_tei_embed(
            text, tei_url=inputs["HN_TEST_TEI_EMBED_URL"]
        )

    qdrant = QdrantWriter(
        client=qclient,
        embed=embed,
        collection=inputs["HN_TEST_QDRANT_COLLECTION"],
    )

    await verify_disposable_markers(neo4j, r, qclient)

    # 1. Parse
    ev_res = parse_events(
        FIXTURES / "slice_20260425_full.export.CSV", quarantine_dir=tmp_path / "q"
    )
    me_res = parse_mentions(
        FIXTURES / "slice_20260425_full.mentions.CSV", quarantine_dir=tmp_path / "q"
    )
    gk_res = parse_gkg(
        FIXTURES / "slice_20260425_full.gkg.csv", quarantine_dir=tmp_path / "q"
    )

    parsed = ParsedSlice(
        events_df=ev_res.df,
        mentions_df=me_res.df,
        gkg_df=gk_res.df,
        stream_states={"events": "done", "mentions": "done", "gkg": "done"},
    )

    parquet_base = tmp_path / "gdelt"
    parquet_base.mkdir(parents=True)

    from gdelt_raw.config import get_settings
    from gdelt_raw.filter import apply_filters
    from gdelt_raw.transform import (
        canonicalize_events,
        canonicalize_gkg,
        canonicalize_mentions,
    )
    from gdelt_raw.writers.parquet_writer import write_stream_parquet

    settings = get_settings()
    fr = apply_filters(
        parsed.events_df,
        parsed.mentions_df,
        parsed.gkg_df,
        cameo_roots=settings.cameo_root_allowlist,
        theme_alpha=settings.theme_allowlist,
        theme_nuclear_override=settings.nuclear_override_themes,
    )

    # Force deterministic event_id/doc_id for cleanup.
    # GDELTEventWrite.event_id pattern is ``^gdelt:event:\d+$`` so the sentinel
    # has to stay digit-pure — we reuse the slice_id (``99999425120000``) as a
    # numeric prefix that no real GDELT event will ever have.
    # GDELTDocumentWrite.doc_id pattern is ``^gdelt:gkg:\S+$`` so we can use a
    # readable string sentinel there.
    sentinel_ev_numeric_prefix = slice_id  # all-digits, unmistakably synthetic
    sentinel_prefix_ev = f"gdelt:event:{sentinel_ev_numeric_prefix}"
    sentinel_prefix_doc = f"gdelt:gkg:itest-{slice_id}-"
    ev_canon = canonicalize_events(fr.events).with_columns(
        (
            pl.lit(sentinel_prefix_ev)
            + pl.col("event_id").str.split(":").list.get(-1)
        ).alias("event_id")
    )
    gkg_canon = canonicalize_gkg(fr.gkg).with_columns(
        (
            pl.lit(sentinel_prefix_doc)
            + pl.col("doc_id").str.split(":").list.get(-1)
        ).alias("doc_id")
    )
    mentions_canon = canonicalize_mentions(fr.mentions).with_columns(
        (pl.lit(sentinel_prefix_ev) + pl.col("event_id").str.split(":").list.get(-1))
        .alias("event_id"),
    )

    write_stream_parquet(
        ev_canon,
        base_path=parquet_base,
        stream="events",
        date=date,
        slice_id=slice_id,
    )
    write_stream_parquet(
        gkg_canon,
        base_path=parquet_base,
        stream="gkg",
        date=date,
        slice_id=slice_id,
    )
    write_stream_parquet(
        mentions_canon,
        base_path=parquet_base,
        stream="mentions",
        date=date,
        slice_id=slice_id,
    )

    await bootstrap_journal(state, "99990425114500")
    before = await inventory_slice(parquet_base, slice_id, neo4j=neo4j, qdrant=qdrant)
    assert before["state"] == "missing_projections", before

    # Simulate a graph transaction committed before its Redis acknowledgement.
    await state.commit_slice(slice_id, advance=True, recovered=True)
    await neo4j.write_from_parquet(parquet_base, slice_id, date)
    assert await state.list_pending("neo4j") == [slice_id]
    assert await state.list_pending("qdrant") == [slice_id]
    await replay_pending(state, parquet_base=parquet_base, neo4j_writer=neo4j, qdrant_writer=qdrant)

    await run_forward_slice(
        _entries_from_base(slice_id), state=state, parquet_base=parquet_base,
        neo4j_writer=neo4j, qdrant_writer=qdrant, tmp_dir=tmp_path,
    )
    assert await state.get_last_slice("parquet") == slice_id
    assert await state.is_slice_fully_done(slice_id)
    assert await state.list_pending("neo4j") == []
    assert await state.list_pending("qdrant") == []
    restored = await inventory_slice(parquet_base, slice_id, neo4j=neo4j, qdrant=qdrant)
    assert restored["state"] == "complete", restored
    assert ev_canon.height > 0 and gkg_canon.height > 0
    async with neo4j._driver.session() as session:
        result = await session.run(
            "MATCH (e:GDELTEvent) WHERE e.event_id STARTS WITH $p "
            "RETURN count(e) AS nodes, count(DISTINCT e.event_id) AS ids",
            p=sentinel_prefix_ev,
        )
        verified = await result.single()
        assert verified["nodes"] == verified["ids"] == ev_canon["event_id"].n_unique()

    # 6. Cleanup
    async with neo4j._driver.session() as s:
        await s.run(
            "MATCH (e:GDELTEvent) WHERE e.event_id STARTS WITH $p DETACH DELETE e",
            {"p": sentinel_prefix_ev},
        )
        await s.run(
            "MATCH (d:GDELTDocument) WHERE d.doc_id STARTS WITH $p DETACH DELETE d",
            {"p": sentinel_prefix_doc},
        )
    await neo4j.close()

    # Qdrant cleanup — filter-by-prefix delete
    from qdrant_client.http.models import FieldCondition, Filter, MatchText

    await qclient.delete(
        collection_name=inputs["HN_TEST_QDRANT_COLLECTION"],
        points_selector=Filter(
            must=[
                FieldCondition(key="doc_id", match=MatchText(text=sentinel_prefix_doc)),
            ]
        ),
    )

    # Keep the isolation marker for repeat runs on this disposable instance.
    await r.delete(*[key async for key in r.scan_iter(match="gdelt:*")])
    await qclient.close()
    await r.aclose()
