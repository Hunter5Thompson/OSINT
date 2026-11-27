"""Shared status-SSE orchestration for the intelligence /query call.

NOTE: this is status-SSE — one honest processing status then one JSON result — not
token streaming. Used by routers/intel.py and routers/almanac.py (briefing).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Literal
from uuid import uuid4

import httpx
import structlog

from app.config import settings
from app.models.intel import IntelAnalysis, RetrievalSpatialRelation
from app.models.report import ReportMessageCreate, ReportUpdateRequest
from app.models.spatial import SpatialScopeTokenV1
from app.services import report_store
from app.services.briefing import truncate_message

log = structlog.get_logger(__name__)
_TIMEOUT_MESSAGE = "Analysis exceeded its time limit. Please try again."


async def stream_intel_query(
    *,
    query: str,
    region: str | None = None,
    spatial_scope: SpatialScopeTokenV1 | None = None,
    spatial_relation: RetrievalSpatialRelation = RetrievalSpatialRelation.EITHER,
    image_url: str | None = None,
    use_legacy: bool = False,
    research_mode: Literal["current", "historical"] = "current",
    grounding_context: str | None = None,
    grounding_evidence: list[dict[str, Any]] | None = None,
    report_id: str | None = None,
    report_message: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Run the intelligence /query call, yielding status → result/error SSE events.

    Shared by /intel/query (interactive) and the country-briefing endpoint. When
    `report_id` is supplied the user message and the munin synthesis (or an error
    notice) are persisted to the report-scoped chat log.
    """
    run_id = uuid4().hex
    request_started = monotonic()
    outcome = "failed"
    try:
        if report_id:
            report = await report_store.get_report(report_id)
            if report is None:
                yield {
                    "event": "error",
                    "data": json.dumps(
                        {
                            "error": f"report not found: {report_id}",
                            "code": "REPORT_NOT_FOUND",
                        }
                    ),
                }
                yield {"event": "done", "data": ""}
                return

            user_text = (report_message or query).strip()
            if user_text:
                await report_store.append_report_message(
                    report_id,
                    ReportMessageCreate(role="user", text=user_text),
                )

        # The downstream API returns one JSON result; it does not expose agent
        # progress. Do not invent completed retrieval or synthesis stages.
        yield {
            "event": "status",
            "data": json.dumps({"agent": "intelligence", "status": "processing"}),
        }

        payload: dict[str, Any] = {
            "query": query,
            "region": region,
            "spatial_scope": (
                {
                    "scope_key": spatial_scope.scope_key,
                    "catalog_revision": spatial_scope.catalog_revision,
                }
                if spatial_scope is not None
                else None
            ),
            "spatial_relation": spatial_relation.value,
            "image_url": image_url,
            "use_legacy": use_legacy,
            "research_mode": research_mode,
        }
        if grounding_context is not None:
            payload["grounding_context"] = grounding_context
        if grounding_evidence is not None:
            payload["grounding_evidence"] = grounding_evidence

        # httpx timeouts apply per I/O operation; the outer deadline also bounds
        # a peer that keeps the connection alive with very slow response chunks.
        headers = {"X-ODIN-Query-Run-ID": run_id}
        async with asyncio.timeout(settings.model_timeout_s):
            if client is None:
                async with httpx.AsyncClient(timeout=settings.model_timeout_s) as owned_client:
                    resp = await owned_client.post(
                        f"{settings.intelligence_url}/query", json=payload, headers=headers,
                    )
            else:
                resp = await client.post(
                    f"{settings.intelligence_url}/query",
                    json=payload,
                    headers=headers,
                    timeout=settings.model_timeout_s,
                )
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") == "failed" or data.get("error") or data.get("mode") == "error":
            raise ValueError("Intelligence service reported a failed run")

        analysis = IntelAnalysis(
            query=query,
            status=data.get("status"),
            answerability=data.get("answerability"),
            tool_events=data.get("tool_events", []),
            agent_chain=data.get("agent_chain", []),
            sources_used=data.get("sources_used", []),
            analysis=data.get("analysis", ""),
            confidence=data.get("confidence"),
            threat_assessment=data.get("threat_assessment"),
            assessment_status=data.get("assessment_status"),
            verification_status=data.get("verification_status"),
            evidence_summary=data.get("evidence_summary"),
            research_coverage=data.get("research_coverage"),
            tool_trace=data.get("tool_trace", []),
            mode=data.get("mode", "react"),
            timestamp=datetime.fromisoformat(data["timestamp"])
            if "timestamp" in data
            else datetime.now(UTC),
            spatial_application=data.get("spatial_application"),
        )

        if report_id:
            persistence_started = monotonic()
            persistence_outcome = "failed"
            updated_report = await report_store.update_report(
                report_id,
                ReportUpdateRequest(
                    spatial_application=analysis.spatial_application,
                ),
            )
            if updated_report is None:
                raise RuntimeError("report disappeared during application persistence")
            persisted_text = analysis.analysis.strip() or (
                "no synthesis produced · agent returned empty content"
            )
            try:
                saved = await report_store.append_report_message(
                    report_id,
                    ReportMessageCreate(
                        role="munin",
                        text=truncate_message(persisted_text),
                        ts=analysis.timestamp,
                        refs=analysis.sources_used[:6],
                        analysis_status=analysis.status,
                        answerability=analysis.answerability,
                        assessment_status=analysis.assessment_status,
                        verification_status=analysis.verification_status,
                        evidence_summary=analysis.evidence_summary,
                        research_coverage=analysis.research_coverage,
                    ),
                )
                if saved is not None:
                    persistence_outcome = "completed"
            except Exception as persist_exc:  # noqa: BLE001
                log.warning(
                    "report_message_persist_failed",
                    report_id=report_id,
                    error=str(persist_exc),
                )
            finally:
                log.info(
                    "query_timing_phase", run_id=run_id, phase="dossier_persistence",
                    outcome=persistence_outcome,
                    duration_ms=(monotonic() - persistence_started) * 1000,
                )

        outcome = analysis.status or "completed"
        yield {"event": "result", "data": analysis.model_dump_json()}
        yield {"event": "done", "data": ""}

    except (TimeoutError, httpx.TimeoutException):
        outcome = "timeout"
        yield {
            "event": "error",
            "data": json.dumps({
                "status": "failed",
                "error": _TIMEOUT_MESSAGE,
                "code": "MODEL_TIMEOUT",
            }),
        }
    except httpx.HTTPError as exc:
        log.warning("intelligence_service_error", error=str(exc))
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        if status == 504:
            outcome = "timeout"
            message, code = _TIMEOUT_MESSAGE, "MODEL_TIMEOUT"
        elif status == 429:
            message, code = "Analysis capacity is busy. Try again shortly.", "MODEL_BUSY"
        else:
            message = "Analysis service is unavailable. Please try again."
            code = "INTEL_SERVICE_ERROR"
        error = {
            "status": "failed",
            "error": message,
            "code": code,
        }
        if isinstance(exc, httpx.HTTPStatusError) and status == 502:
            try:
                upstream = exc.response.json()
                if upstream.get("code") == "INTEL_PIPELINE_FAILED":
                    error.update(
                        code="INTEL_PIPELINE_FAILED",
                        error="Recherche oder Synthese technisch fehlgeschlagen.",
                    )
            except (ValueError, AttributeError):
                pass
        if report_id:
            try:
                await report_store.append_report_message(
                    report_id,
                    ReportMessageCreate(
                        role="munin",
                        text=error["error"],
                    ),
                )
            except Exception as persist_exc:  # noqa: BLE001
                log.warning(
                    "report_error_message_persist_failed",
                    report_id=report_id,
                    error=str(persist_exc),
                )
        yield {"event": "error", "data": json.dumps(error)}
        yield {"event": "done", "data": ""}
    except Exception:  # noqa: BLE001
        log.exception("intel_query_failed")
        yield {
            "event": "error",
            "data": json.dumps(
                {
                    "status": "failed",
                    "error": "Intelligence-Anfrage fehlgeschlagen.",
                    "code": "INTEL_ERROR",
                }
            ),
        }
    except (asyncio.CancelledError, GeneratorExit):
        outcome = "cancelled"
        raise
    finally:
        log.info(
            "query_timing_sse_finished", run_id=run_id, outcome=outcome,
            deadline_s=settings.model_timeout_s, duration_ms=(monotonic() - request_started) * 1000,
        )
