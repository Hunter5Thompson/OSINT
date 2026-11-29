"""Fixtures shared by the timeline HTTP contract tests."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.spatial import ScopeKind, SpatialScopeTokenV1
from app.models.timeline import ChronikExactSpatialActivationV1
from app.services.spatial_catalog import SpatialCatalogLoader
from app.services.spatial_filters import (
    GeoExtent,
    LongitudeSpan,
    ResolvedSpatialConstraint,
    compile_extent_filter,
)


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def catalog_filter():
    def _catalog_filter(
        *,
        scope_key: str = "country:UKR",
        catalog_revision: str = "spatial-v1-0123456789ab",
        derivation_revision: str = "spatial-derive-v1-0123456789ab",
        kind: ScopeKind = ScopeKind.COUNTRY,
        extent: GeoExtent | None = None,
    ):
        token = SpatialScopeTokenV1(
            scope_key=scope_key,
            kind=kind,
            catalog_revision=catalog_revision,
            derivation_revision=derivation_revision,
            boundary_policy="odin-reference-v1",
            compatible_derivation_revisions=(derivation_revision,),
        )
        selected_extent = extent or GeoExtent(
            kind="segments",
            south=40,
            north=53,
            longitude=(LongitudeSpan(20, 41),),
        )
        constraint = ResolvedSpatialConstraint(
            token=token,
            extent=selected_extent,
            country_scope_key=scope_key if kind is ScopeKind.COUNTRY else None,
            admin1_scope_key=None,
            admin2_scope_key=None,
        )
        return compile_extent_filter(selected_extent, constraint=constraint)

    return _catalog_filter


@pytest.fixture
def exact_activation():
    def _exact_activation(**overrides: object) -> ChronikExactSpatialActivationV1:
        return ChronikExactSpatialActivationV1.model_validate({
            "lane": "event_occurrence",
            "scope_kind": "country",
            "catalog_revision": "spatial-v1-0123456789ab",
            "derivation_revision": "spatial-derive-v1-0123456789ab",
            "coverage_revision": "coverage-fixture-a",
            "enabled": True,
            "coverage_complete": True,
            "index_plan_verified": True,
            "stale_revision_ratio": 0.0,
            **overrides,
        })

    return _exact_activation


@pytest.fixture
def spatial_loader(monkeypatch):
    loader = SpatialCatalogLoader(Path("/catalog-not-read-by-this-router-test"))
    monkeypatch.setattr(app.state, "spatial_catalog", loader, raising=False)
    return loader
