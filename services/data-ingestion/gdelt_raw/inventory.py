"""Read-only comparison of archived GDELT data with both store projections."""

from pathlib import Path

import polars as pl
from neo4j import READ_ACCESS

from gdelt_raw.ids import qdrant_point_id_for_doc
from gdelt_raw.schemas import GDELTDocumentWrite, GDELTEventWrite
from gdelt_raw.writers.neo4j_writer import (
    _validate_rows,
    location_params_for,
    raw_location_params_for,
)
from gdelt_raw.writers.parquet_writer import slice_files

EVENT_PROJECTIONS = """
UNWIND $events AS item
OPTIONAL MATCH (e:GDELTEvent {event_id: item.id})
RETURN item.id AS id, e IS NOT NULL AND (item.location IS NULL OR EXISTS {
  MATCH (e)-[:OCCURRED_AT]->(:Location {loc_key: item.location})
}) AS complete
"""
DOCUMENT_PROJECTIONS = """
UNWIND $documents AS item
OPTIONAL MATCH (d:GDELTDocument {doc_id: item.id})
RETURN item.id AS id, d IS NOT NULL AND EXISTS {
  MATCH (d)-[:FROM_SOURCE]->(:Source {name: item.source})
} AND all(theme IN item.themes WHERE EXISTS {
  MATCH (d)-[:ABOUT]->(:Theme {theme_code: theme})
}) AS complete
"""
MENTION_PROJECTIONS = """
UNWIND $mentions AS item
OPTIONAL MATCH (d:Document {url: item.url})
OPTIONAL MATCH (e:GDELTEvent {event_id: item.id})
WITH item, d, e WHERE d IS NOT NULL AND e IS NOT NULL
RETURN item.id AS id, item.url AS url, EXISTS { MATCH (d)-[:MENTIONS]->(e) } AS complete
"""


async def _missing_graph(neo4j, streams: dict) -> dict[str, int]:
    events = _validate_rows(streams["events"], GDELTEventWrite, "events")
    documents = _validate_rows(streams["gkg"], GDELTDocumentWrite, "gkg")
    expected_events = []
    for event in events:
        index = neo4j._spatial_index
        location = (
            raw_location_params_for(event) if index is None else location_params_for(event, index)
        )
        expected_events.append({
            "id": event.event_id, "location": location["loc_key"] if location else None,
        })
    expected_documents = [
        {"id": doc.doc_id, "source": doc.source_name, "themes": doc.themes or []}
        for doc in documents
    ]
    mentions = {(row["event_id"], row["mention_url"]) for row in streams["mentions"]}
    async with neo4j._driver.session(default_access_mode=READ_ACCESS) as session:
        missing = {}
        for name, query, elements in (
            ("events", EVENT_PROJECTIONS, expected_events),
            ("documents", DOCUMENT_PROJECTIONS, expected_documents),
            ("mentions", MENTION_PROJECTIONS, [{"id": sid, "url": url} for sid, url in mentions]),
        ):
            result = await session.run(query, {name: elements})
            missing[name] = 0
            async for row in result:
                missing[name] += int(not row["complete"])
    return missing


async def _missing_vector(qdrant, rows: list[dict]) -> int:
    expected = {str(qdrant_point_id_for_doc(row["doc_id"])) for row in rows if row.get("doc_id")}
    if not expected:
        return 0
    if not await qdrant._client.collection_exists(qdrant._collection):
        return len(expected)
    pending = sorted(expected)
    for start in range(0, len(pending), 256):
        found = await qdrant._client.retrieve(
            qdrant._collection, ids=pending[start:start + 256],
            with_payload=False, with_vectors=False,
        )
        expected.difference_update(str(point.id) for point in found)
    return len(expected)


async def inventory_slice(parquet_base: Path, slice_id: str, *, neo4j, qdrant) -> dict:
    files = slice_files(parquet_base, slice_id)
    missing = [stream for stream, path in files.items() if not path.is_file()]
    if missing:
        return {"slice": slice_id, "state": "incomplete_parquet", "missing_streams": missing}
    try:
        streams = {stream: pl.read_parquet(path).to_dicts() for stream, path in files.items()}
    except (OSError, pl.exceptions.PolarsError) as exc:
        return {"slice": slice_id, "state": "unknown", "parquet_error": type(exc).__name__}
    report = {"slice": slice_id, "state": "complete", "missing": {}, "store_errors": {}}
    for store in ("neo4j", "qdrant"):
        try:
            gaps = (await _missing_graph(neo4j, streams) if store == "neo4j"
                    else {"points": await _missing_vector(qdrant, streams["gkg"])})
            report["missing"][store] = gaps
        except Exception as exc:
            report["store_errors"][store] = type(exc).__name__
    if report["store_errors"]:
        report["state"] = "unknown"
    elif any(count for counts in report["missing"].values() for count in counts.values()):
        report["state"] = "missing_projections"
    return report
