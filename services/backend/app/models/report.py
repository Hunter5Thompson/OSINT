"""Pydantic models for Briefing reports and report-scoped chat messages."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import partial
from typing import Literal

from pydantic import BaseModel, Field

from app.models.intel import AssessmentStatus, EvidenceSummary, SpatialRunApplicationV1
from app.models.research import ResearchCoverage

_utc_now = partial(datetime.now, UTC)

ReportStatus = Literal["Draft", "Published", "Archived"]
MessageRole = Literal["user", "munin", "system"]
AccentTone = Literal["sentinel", "amber", "sage"]




class DossierMetric(BaseModel):
    label: str
    value: str
    sub: str
    tone: AccentTone = "sentinel"


class MarginEntry(BaseModel):
    label: str
    value: str


class ReportRecord(BaseModel):
    id: str
    paragraph_num: int
    stamp: str
    title: str
    scope_key: str | None = None
    status: ReportStatus = "Draft"
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    assessment_status: AssessmentStatus | None = None
    verification_status: Literal["unverified"] | None = None
    evidence_summary: list[EvidenceSummary] | None = None
    research_coverage: ResearchCoverage | None = None
    location: str = "unspecified theatre"
    coords: str = "--"
    findings: list[str] = Field(default_factory=list)
    metrics: list[DossierMetric] = Field(default_factory=list)
    context: str = ""
    body_title: str = ""
    body_paragraphs: list[str] = Field(default_factory=list)
    margin: list[MarginEntry] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    spatial_application: SpatialRunApplicationV1 | None = None
    created_at: datetime = Field(default_factory=_utc_now)
    updated_at: datetime = Field(default_factory=_utc_now)


class ReportCreateRequest(BaseModel):
    title: str = "Untitled Dossier"
    scope_key: str | None = None
    status: ReportStatus = "Draft"
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    assessment_status: AssessmentStatus | None = None
    verification_status: Literal["unverified"] | None = None
    evidence_summary: list[EvidenceSummary] | None = None
    research_coverage: ResearchCoverage | None = None
    location: str = "unspecified theatre"
    coords: str = "--"
    findings: list[str] = Field(default_factory=list)
    metrics: list[DossierMetric] = Field(default_factory=list)
    context: str = ""
    body_title: str = ""
    body_paragraphs: list[str] = Field(default_factory=list)
    margin: list[MarginEntry] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    spatial_application: SpatialRunApplicationV1 | None = None


class ReportUpdateRequest(BaseModel):
    title: str | None = None
    status: ReportStatus | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    assessment_status: AssessmentStatus | None = None
    verification_status: Literal["unverified"] | None = None
    evidence_summary: list[EvidenceSummary] | None = None
    research_coverage: ResearchCoverage | None = None
    location: str | None = None
    coords: str | None = None
    findings: list[str] | None = None
    metrics: list[DossierMetric] | None = None
    context: str | None = None
    body_title: str | None = None
    body_paragraphs: list[str] | None = None
    margin: list[MarginEntry] | None = None
    sources: list[str] | None = None
    spatial_application: SpatialRunApplicationV1 | None = None


class ReportMessage(BaseModel):
    id: str
    role: MessageRole
    text: str
    ts: datetime = Field(default_factory=_utc_now)
    refs: list[str] = Field(default_factory=list)
    analysis_status: Literal["completed", "partial"] | None = None
    answerability: Literal["insufficient_evidence", "undetermined"] | None = None
    assessment_status: AssessmentStatus | None = None
    verification_status: Literal["unverified"] | None = None
    evidence_summary: list[EvidenceSummary] | None = None
    research_coverage: ResearchCoverage | None = None


class ReportMessageCreate(BaseModel):
    role: MessageRole
    text: str = Field(..., min_length=1, max_length=8000)
    ts: datetime | None = None
    refs: list[str] = Field(default_factory=list)
    analysis_status: Literal["completed", "partial"] | None = None
    answerability: Literal["insufficient_evidence", "undetermined"] | None = None
    assessment_status: AssessmentStatus | None = None
    verification_status: Literal["unverified"] | None = None
    evidence_summary: list[EvidenceSummary] | None = None
    research_coverage: ResearchCoverage | None = None
