"""Current research metadata must survive the public report lifecycle."""

import json
from pathlib import Path

import httpx

from app.models.intel import IntelAnalysis
from app.models.report import ReportRecord
from app.services import intel_stream, report_store

FIXTURE = json.loads(
    (Path(__file__).parents[4] / "tests/fixtures/current-research.json").read_text()
)


def test_current_evidence_hydrates_and_persists_without_certifying_truth():
    analysis = IntelAnalysis(query="Iran", analysis="Attributed claims", **FIXTURE)
    patch = report_store.build_hydration_patch(analysis, country_name="Synthetic")
    record = ReportRecord(id="fixture", title="Fixture", paragraph_num=1, stamp="06·XI",
                          **patch.model_dump(exclude_none=True))
    params = report_store._report_params(record.id, 1, record.stamp, record)
    restored = report_store._row_to_report(
        {**params, "id": record.id, "created_at": "2026-11-06T14:35:00Z"}
    )
    result = restored.model_dump(mode="json")
    assert result["research_coverage"] == FIXTURE["research_coverage"]
    assert result["evidence_summary"] == FIXTURE["evidence_summary"]


async def test_research_mode_and_coverage_cross_the_backend_stream():
    def upstream(request):
        assert json.loads(request.content)["research_mode"] == "historical"
        return httpx.Response(200, json={"query":"Iran", "analysis":"Fixture", **FIXTURE})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        events = [event async for event in intel_stream.stream_intel_query(
            query="Iran", research_mode="historical", client=client)]
    result = json.loads(next(e["data"] for e in events if e["event"] == "result"))
    assert result["research_coverage"] == FIXTURE["research_coverage"]
    assert result["evidence_summary"] == FIXTURE["evidence_summary"]


async def test_partial_empty_answer_survives_stream_and_dossier_reload(monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import UUID

    coverage = {
        **FIXTURE["research_coverage"],
        "status": "partial", "situation": "insufficient_evidence",
        "current_evidence_ids": [], "gaps": ["supplemental_tool_failed"],
    }
    stored = []
    monkeypatch.setattr(report_store, "get_report", AsyncMock(return_value=object()))
    monkeypatch.setattr(report_store, "update_report", AsyncMock(return_value=object()))

    async def write(query, params):
        assert "m.analysis_status = $analysis_status" in query
        assert "m.answerability = $answerability" in query
        row = {**params, "id": params["message_id"]}
        stored.append(row)
        return [row]

    async def read(query, params):
        assert "m.analysis_status AS analysis_status" in query
        return stored

    monkeypatch.setattr(report_store, "write_query", write)
    monkeypatch.setattr(report_store, "read_query", read)

    def upstream(request):
        UUID(request.headers["x-odin-query-run-id"])
        return httpx.Response(200, json={
            "analysis": "Keine Belege", "status": "partial",
            "answerability": "insufficient_evidence", "sources_used": [],
            "evidence_summary": [], "research_coverage": coverage,
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        frames = [frame async for frame in intel_stream.stream_intel_query(
            query="Fixture", report_id="dossier-fixture", client=client,
        )]
    result = json.loads(next(frame["data"] for frame in frames if frame["event"] == "result"))
    assert result["status"] == "partial" and result["answerability"] == "insufficient_evidence"
    restored = (await report_store.list_report_messages("dossier-fixture"))[-1]
    assert restored.analysis_status == result["status"]
    assert restored.answerability == result["answerability"]
    assert restored.refs == result["sources_used"] == []
    assert restored.research_coverage.model_dump(mode="json") == result["research_coverage"]
