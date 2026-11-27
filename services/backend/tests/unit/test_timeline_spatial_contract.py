"""Use the same event and accounting fixture at both HTTP entry points."""

from unittest.mock import AsyncMock

import pytest

from app.models.spatial import CatalogProblemCode, SpatialCatalogProblem
from app.routers import timeline
from tests.unit.test_timeline_router import _catalog_filter, _exact_activation, client, spatial_loader

REVISION = "spatial-v1-0123456789ab"
WINDOW = {"t_start": "2026-05-01T00:00:00Z", "t_end": "2026-05-02T00:00:00Z"}
EVENTS = [
    {"id": "ukr-confirmed", "lat": 50.0, "lon": 30.0},
    {"id": "ukr-conflict", "lat": 50.0, "lon": 31.0},
    {"id": "ukr-stale", "lat": 50.0, "lon": 32.0},
    {"id": "dateline-east", "lat": 0.0, "lon": 179.0},
    {"id": "dateline-west", "lat": 0.0, "lon": -179.0},
    {"id": "unlocated", "lat": None, "lon": None},
]


def events_for_parameters(params):
    if params["bbox_off"]:
        return EVENTS
    west, east = params["west"], params["east"]

    def contained(event):
        lat, lon = event["lat"], event["lon"]
        if lat is None or lon is None or not params["south"] <= lat <= params["north"]:
            return False
        return west <= lon <= east if west <= east else lon >= west or lon <= east

    return list(filter(contained, EVENTS))


def histogram(events):
    return [{
        "bucket": 0, "count": len(events),
        "groups": [{"codebook_type": None, "severity": None, "count": len(events)}],
    }] if events else []


def samples(events):
    return [{**event, "time": "2026-05-01T00:10:00Z", "time_basis": "indexed"} for event in events]


@pytest.mark.parametrize(
    ("scenario", "status", "mode", "count", "exclusions"),
    [
        ("global", 200, "global", 6, (0, 0)),
        ("bbox", 200, "bbox_approximate", 3, (0, 0)),
        ("antimeridian", 200, "bbox_approximate", 2, (0, 0)),
        ("exact", 200, "semantic_key", 1, (1, 1)),
        ("stale", 200, "bbox_approximate", 3, (0, 0)),
        ("coverage", 200, "bbox_approximate", 3, (0, 0)),
        ("rejected_revision", 409, None, None, (0, 0)),
        ("exact_failure", 503, None, None, (0, 0)),
    ],
)
def test_event_window_and_histogram_share_spatial_contract(
    client, spatial_loader, monkeypatch, scenario, status, mode, count, exclusions,
):
    params = dict(WINDOW)
    scoped = scenario not in {"global", "bbox", "antimeridian"}
    if scoped:
        params.update(scope_key="country:UKR", catalog_revision=REVISION)
    if scenario == "bbox":
        params["bbox"] = "20,40,41,53"
    if scenario == "antimeridian":
        params["bbox"] = "170,-10,-170,10"
    if scenario == "rejected_revision":
        params["catalog_revision"] = "spatial-v1-ffffffffffff"

    async def resolve(_loader, scope_key, revision):
        assert scope_key == "country:UKR"
        if revision != REVISION:
            return SpatialCatalogProblem(
                code=CatalogProblemCode.CATALOG_REVISION_UNAVAILABLE,
                message="Requested revision is unavailable",
                recoverable=True,
            )
        return _catalog_filter()

    monkeypatch.setattr(timeline, "resolve_catalog_filter", resolve)
    overrides = {}
    if scenario == "stale":
        overrides["stale_revision_ratio"] = 0.5
    if scenario == "coverage":
        overrides["coverage_complete"] = False
    monkeypatch.setattr(timeline.settings, "chronik_exact_max_stale_revision_ratio", 0.01)
    monkeypatch.setattr(timeline.settings, "chronik_exact_spatial_activations", [
        _exact_activation(**overrides),
    ])

    async def read_approximate(query, parameters):
        events = events_for_parameters(parameters)
        if query == timeline._EVENTS_QUERY:
            return samples(events)
        if query == timeline._EVENTS_COUNT_QUERY:
            return [{"total": len(events), "excluded_unlocated_count": 0}]
        if query == timeline._HISTOGRAM_QUERY:
            return histogram(events)
        return []

    async def read_exact(specs):
        if scenario == "exact_failure":
            raise RuntimeError("fixture exact read failed")
        assert scenario == "exact"
        assert all(parameters["scope_key"] == "country:UKR" for _, parameters in specs)
        included = [event for event in EVENTS if event["id"] == "ukr-confirmed"]
        accounting = [{
            "candidate_count": 3, "included_count": len(included),
            "excluded_conflict_count": 1, "excluded_stale_revision_count": 1,
            "excluded_unsupported_count": 0,
        }]
        if len(specs) == 2:
            return [samples(included), accounting]
        assert len(specs) == 5
        return [histogram(included), [], [], [], accounting]

    approximate = AsyncMock(side_effect=read_approximate)
    exact = AsyncMock(side_effect=read_exact)
    monkeypatch.setattr(timeline, "read_query", approximate)
    monkeypatch.setattr(timeline, "read_queries", exact)

    window, chart = (
        client.get(f"/api/timeline/{endpoint}", params=params)
        for endpoint in ("window", "histogram")
    )
    assert window.status_code == chart.status_code == status
    w, h = window.json(), chart.json()
    if status != 200:
        assert w == h
        approximate.assert_not_awaited()
        assert exact.await_count == (2 if scenario == "exact_failure" else 0)
        return

    assert w["total_count"] == h["total_count"] == sum(b["count"] for b in h["buckets"]) == count
    assert w["spatial_application"] == h["spatial_application"]
    application = w["spatial_application"]
    assert application["mode"] == mode
    assert application["catalog_revision"] == (REVISION if scoped else None)
    assert application["completeness"] == ("complete" if mode == "global" else "partial")
    assert (application["excluded_conflict_count"], application["excluded_stale_revision_count"]) == exclusions
