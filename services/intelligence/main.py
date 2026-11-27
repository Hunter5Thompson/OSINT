"""Intelligence service FastAPI app — exposes LangGraph pipeline over HTTP."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import Literal
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from build_revision import BUILD_REVISION
from config import settings
from graph.result import PipelineFailureError
from graph.workflow import run_intelligence_query, shutdown_graph_client
from model_readiness import check_model_readiness
from query_lifecycle import ClientDisconnectedError, run_connected
from query_timing import QueryTimingMiddleware, record_query_outcome, timed_phase
from rag import retriever
from rag.notebooks import notebook_readiness
from spatial import RetrievalSpatialRelation
from spatial_catalog import (
    IntelligenceSpatialCatalog,
    SpatialCatalogResolutionError,
    SpatialScopeRefV1,
)
from tracing import close_reporter

_spatial_catalog = IntelligenceSpatialCatalog(settings.spatial_catalog_path)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    # Global runs remain available if the shared catalog is not mounted; scoped
    # requests still fail closed in the route.
    with suppress(OSError, ValueError, SpatialCatalogResolutionError):
        await asyncio.to_thread(_spatial_catalog.load)
    yield
    try:
        await retriever.close()
    finally:
        try:
            await shutdown_graph_client()
        finally:
            await asyncio.to_thread(close_reporter)


app = FastAPI(title="WorldView Intelligence Service", version="0.2.0", lifespan=lifespan)
app.add_middleware(QueryTimingMiddleware)


@app.exception_handler(PipelineFailureError)
async def pipeline_failure_handler(request: Request, exc: PipelineFailureError) -> JSONResponse:
    return JSONResponse(
        status_code=502,
        content={
            "status": "failed",
            "code": "INTEL_PIPELINE_FAILED",
            "error": "Recherche oder Synthese technisch fehlgeschlagen. Bitte erneut versuchen.",
        },
    )


class GroundingEvidenceItem(BaseModel):
    source_type: Literal["dataset"]
    provider: Literal["odin-country-almanac", "odin-live-signal"]
    doc_id: str = Field(max_length=200)
    title: str = Field(max_length=300)
    content: str = Field(max_length=2000)
    url: str | None = Field(default=None, max_length=500)
    score: float = 0.0
    published_at: str | None = Field(default=None, max_length=64)
    observed_at: str | None = Field(default=None, max_length=64)
    ingested_at: str | None = Field(default=None, max_length=64)


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., max_length=2000)
    region: str | None = None
    spatial_scope: SpatialScopeRefV1 | None = None
    spatial_relation: RetrievalSpatialRelation
    image_url: str | None = None
    use_legacy: bool = False
    research_mode: Literal["current", "historical"] = "current"
    grounding_context: str | None = Field(default=None, max_length=4000)
    grounding_evidence: list[GroundingEvidenceItem] | None = Field(default=None, max_length=6)

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("image_url must be an absolute HTTPS URL without credentials")
        try:
            _port = parsed.port
        except ValueError as exc:
            raise ValueError("image_url has an invalid port") from exc
        return value

    @model_validator(mode="after")
    def reject_legacy_spatial_combinations(self) -> QueryRequest:
        if self.spatial_scope is None:
            return self
        if self.region is not None:
            raise ValueError("region and spatial_scope are mutually exclusive")
        if self.use_legacy:
            raise ValueError("SPATIAL_SCOPE_UNSUPPORTED_LEGACY")
        return self


@app.get("/health")
async def health() -> JSONResponse:
    readiness = await check_model_readiness(
        base_url=settings.llm_base_url,
        base_model=settings.llm_model,
        synthesis_model=settings.synthesis_model,
    )
    content = {
        "revision": BUILD_REVISION,
        "status": "ok" if readiness.ready else "not_ready",
        "reason": readiness.reason.value,
        "required_models": list(readiness.required_models),
        "missing_models": list(readiness.missing_models),
        "current_research": {
            "external_search": "configured"
            if settings.current_search_key.get_secret_value()
            else "not_configured",
            "local_corpus": "configured",
            "provider_connectivity": "not_probed",
            "forecast_details": "not_qualified",
            "lookback_hours": settings.current_research_lookback_hours,
            "expanded_lookback_hours": settings.current_research_expanded_lookback_hours,
        },
    }
    if settings.notebook_catalog_path is not None:
        try:
            content["notebooks"] = await notebook_readiness()
        except Exception:
            content.update(status="not_ready", reason="notebook_catalog_unavailable")
            return JSONResponse(status_code=503, content=content)
    return JSONResponse(status_code=200 if readiness.ready else 503, content=content)


async def query_intelligence(req: QueryRequest) -> dict[str, object] | JSONResponse:
    """Run intelligence pipeline and return full analysis result."""
    try:
        spatial_scope = (
            _spatial_catalog.resolve(req.spatial_scope) if req.spatial_scope is not None else None
        )
    except SpatialCatalogResolutionError:
        return JSONResponse(
            status_code=409,
            content={"detail": "spatial catalog reference is unavailable"},
        )
    return await run_intelligence_query(
        req.query,
        req.region,
        req.image_url,
        req.use_legacy,
        research_mode=req.research_mode,
        spatial_scope=spatial_scope,
        spatial_relation=req.spatial_relation,
        grounding_context=req.grounding_context,
        grounding_evidence=(
            [e.model_dump() for e in req.grounding_evidence] if req.grounding_evidence else None
        ),
    )


@app.post("/query", response_model=None)
async def query_connected(req: QueryRequest, request: Request) -> dict[str, object] | JSONResponse:
    try:
        # run_connected owns cancellation and joins the downstream work before
        # returning. The outer timer records that entire interval.
        async with timed_phase("request_work", deadline_s=None):
            result = await run_connected(
                query_intelligence(req),
                request.is_disconnected,
                timeout_s=settings.query_timeout_s,
            )
        outcome = result.get("status", "completed") if isinstance(result, dict) else "rejected"
        record_query_outcome(str(outcome))
        return result
    except ClientDisconnectedError:
        record_query_outcome("cancelled")
        return JSONResponse(status_code=499, content={"detail": "Query cancelled by caller"})
    except TimeoutError:
        record_query_outcome("timeout")
        return JSONResponse(status_code=504, content={"detail": "Query time limit exceeded"})
