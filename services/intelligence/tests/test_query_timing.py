"""Local inference adapter pilot for the query timing contract."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from structlog.testing import capture_logs

import main
from query_timing import timed_phase


@pytest.mark.parametrize("outcome", ["completed", "partial", "timeout"])
async def test_correlated_phase_and_terminal_timing(monkeypatch, outcome):
    model = SimpleNamespace(
        model_name="fixture-inference", openai_api_base="http://fixture-model:18000/v1",
        request_timeout=0.05,
    )

    async def fixture(req):
        async with timed_phase("model_draft", deadline_s=0.03, model=model):
            if outcome == "timeout":
                await asyncio.Event().wait()
        return {"status": outcome, "analysis": "fixture"}

    monkeypatch.setattr(main, "query_intelligence", fixture)
    run_id = uuid4().hex
    with capture_logs() as logs:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://fixture-service",
        ) as client:
            response = await client.post(
                "/query", headers={"x-odin-query-run-id": run_id},
                json={"query": "fixture", "spatial_relation": "either"},
            )
    assert response.headers["x-odin-query-run-id"] == run_id
    assert response.status_code == (504 if outcome == "timeout" else 200)
    finished = [row for row in logs if row.get("event") == "query_timing_finished"]
    stage = [row for row in logs if row.get("phase") == "model_draft"]
    assert len(finished) == len(stage) == 1
    assert finished[0]["run_id"] == stage[0]["run_id"] == run_id
    assert finished[0]["outcome"] == outcome and finished[0]["body_completed"] is True
    assert stage[0]["model"] == "fixture-inference"
    assert stage[0]["model_endpoint"] == "http://fixture-model:18000/v1"
    assert stage[0]["model_timeout_s"] == 0.05
    assert stage[0]["deadline_s"] == 0.03
    assert stage[0]["outcome"] == ("timeout" if outcome == "timeout" else "completed")
    assert 0 <= stage[0]["duration_ms"] <= finished[0]["duration_ms"]
