"""Regression tests for feeds.gdelt_raw_collector.

Focused on the name-shadowing bug introduced in commit e334440: the local
rebind ``settings = get_settings()`` inside ``run_once()`` shadowed the
module-level import of project ``Settings``, causing ``settings.qdrant_collection``
to read from ``GDELTSettings`` (which has no such field) and raise AttributeError
at scheduler-tick time.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def configure_journal_url(monkeypatch):
    monkeypatch.setenv("GDELT_JOURNAL_REDIS_URL", "redis://journal.example/0")


async def test_run_once_uses_project_qdrant_collection():
    """Regression: run_once must pass project-level settings.qdrant_collection
    to QdrantWriter, NOT the GDELTSettings local rebind (which has no such field).

    This test would have failed on the broken form because GDELTSettings raises
    AttributeError on .qdrant_collection.
    """
    captured: dict = {}

    class FakeQdrantWriter:
        def __init__(self, *, client, embed, collection: str, **kwargs):
            captured["collection"] = collection

        async def close(self):
            pass

    fake_redis = AsyncMock()
    fake_state = MagicMock(journal_phase=AsyncMock(return_value="ready"))

    fake_neo4j = MagicMock(ensure_schema=AsyncMock())
    fake_neo4j.close = AsyncMock()

    fake_qdrant_client = MagicMock()

    with (
        patch(
            "gdelt_raw.clients.aioredis.from_url",
            return_value=fake_redis,
        ),
        patch(
            "gdelt_raw.clients.GDELTState",
            return_value=fake_state,
        ),
        patch(
            "gdelt_raw.clients.Neo4jWriter",
            return_value=fake_neo4j,
        ),
        patch(
            "gdelt_raw.clients.AsyncQdrantClient",
            return_value=fake_qdrant_client,
        ),
        patch(
            "gdelt_raw.clients.QdrantWriter",
            FakeQdrantWriter,
        ),
        patch(
            "feeds.gdelt_raw_collector.run_forward",
            new=AsyncMock(),
        ),
    ):
        from config import settings as project_settings
        from feeds.gdelt_raw_collector import run_once

        await run_once()

    assert "collection" in captured, "QdrantWriter was never constructed"
    assert captured["collection"] == project_settings.qdrant_collection, (
        f"run_once passed collection={captured['collection']!r} "
        f"but expected project-level {project_settings.qdrant_collection!r}. "
        "This indicates run_once() is reading qdrant_collection from GDELTSettings "
        "(the shadowed local) instead of the module-level project Settings."
    )


async def test_run_once_passes_gdelt_parquet_path_to_run_forward():
    """run_once must pass the GDELT-specific parquet_path (from GDELTSettings,
    env_prefix GDELT_) to run_forward, not some other settings object."""

    class FakeQdrantWriter:
        def __init__(self, *, client, embed, collection, **kwargs):
            pass

        async def close(self):
            pass

    fake_neo4j = MagicMock(ensure_schema=AsyncMock())
    fake_neo4j.close = AsyncMock()

    mock_run_forward = AsyncMock()

    with (
        patch("gdelt_raw.clients.aioredis.from_url", return_value=AsyncMock()),
        patch("gdelt_raw.clients.GDELTState", return_value=MagicMock(
            journal_phase=AsyncMock(return_value="ready"),
        )),
        patch("gdelt_raw.clients.Neo4jWriter", return_value=fake_neo4j),
        patch("gdelt_raw.clients.AsyncQdrantClient", return_value=MagicMock()),
        patch("gdelt_raw.clients.QdrantWriter", FakeQdrantWriter),
        patch("feeds.gdelt_raw_collector.run_forward", new=mock_run_forward),
    ):
        from feeds.gdelt_raw_collector import run_once
        from gdelt_raw.config import get_settings as get_gdelt_settings

        await run_once()

        gdelt_cfg = get_gdelt_settings()
        _, call_kwargs = mock_run_forward.call_args
        positional_args = mock_run_forward.call_args[0]

        # run_forward(state, neo4j, qdrant, Path(gdelt_cfg.parquet_path))
        # 4th positional argument is the parquet path
        assert len(positional_args) == 4, (
            f"Expected run_forward to be called with 4 positional args, got {len(positional_args)}"
        )
        actual_path = positional_args[3]
        assert actual_path == Path(gdelt_cfg.parquet_path), (
            f"run_forward received parquet_path={actual_path!r} "
            f"but expected GDELTSettings.parquet_path={gdelt_cfg.parquet_path!r}"
        )


async def test_run_once_closes_all_owned_clients_when_forward_fails():
    fake_redis = MagicMock(aclose=AsyncMock())
    fake_neo4j = MagicMock(close=AsyncMock(), ensure_schema=AsyncMock())
    fake_qdrant = MagicMock(close=AsyncMock())

    with (
        patch("gdelt_raw.clients.aioredis.from_url", return_value=fake_redis),
        patch("gdelt_raw.clients.GDELTState", return_value=MagicMock(
            journal_phase=AsyncMock(return_value="ready"),
        )),
        patch("gdelt_raw.clients.Neo4jWriter", return_value=fake_neo4j),
        patch("gdelt_raw.clients.AsyncQdrantClient", return_value=MagicMock()),
        patch("gdelt_raw.clients.QdrantWriter", return_value=fake_qdrant),
        patch(
            "feeds.gdelt_raw_collector.run_forward",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        from feeds.gdelt_raw_collector import run_once

        with pytest.raises(RuntimeError, match="boom"):
            await run_once()

    fake_neo4j.close.assert_awaited_once()
    fake_qdrant.close.assert_awaited_once()
    fake_redis.aclose.assert_awaited_once()


async def test_run_once_passes_active_spatial_index_to_gdelt_writer():
    fake_index = object()
    fake_neo4j = MagicMock(close=AsyncMock(), ensure_schema=AsyncMock())
    neo4j_writer = MagicMock(return_value=fake_neo4j)
    fake_qdrant = MagicMock(close=AsyncMock())
    qdrant_writer = MagicMock(return_value=fake_qdrant)

    with (
        patch(
            "gdelt_raw.clients.aioredis.from_url",
            return_value=MagicMock(aclose=AsyncMock()),
        ),
        patch("gdelt_raw.clients.GDELTState", return_value=MagicMock(
            journal_phase=AsyncMock(return_value="ready"),
        )),
        patch("gdelt_raw.clients.Neo4jWriter", neo4j_writer),
        patch("gdelt_raw.clients.AsyncQdrantClient", return_value=MagicMock()),
        patch("gdelt_raw.clients.QdrantWriter", qdrant_writer),
        patch("feeds.gdelt_raw_collector.run_forward", new=AsyncMock()),
        patch(
            "gdelt_raw.clients.load_active_normalization_index",
            return_value=fake_index,
        ) as load_index,
    ):
        from config import settings as project_settings
        from feeds.gdelt_raw_collector import run_once

        await run_once()

    load_index.assert_called_once_with(
        project_settings.spatial_catalog_path,
        crosswalk_path=project_settings.spatial_country_crosswalk_path,
    )
    assert neo4j_writer.call_args.kwargs["spatial_index"] is fake_index
    assert qdrant_writer.call_args.kwargs["spatial_index"] is fake_index


async def test_run_once_ensures_neo4j_schema_before_forward():
    order: list[str] = []
    fake_neo4j = MagicMock(ensure_schema=AsyncMock())
    fake_neo4j.close = AsyncMock()
    fake_neo4j.ensure_schema = AsyncMock(side_effect=lambda: order.append("schema"))
    fake_qdrant = MagicMock(close=AsyncMock())

    async def fake_forward(*args, **kwargs):
        order.append("forward")

    with (
        patch("gdelt_raw.clients.aioredis.from_url", return_value=AsyncMock()),
        patch("gdelt_raw.clients.GDELTState", return_value=MagicMock(
            journal_phase=AsyncMock(return_value="ready"),
        )),
        patch("gdelt_raw.clients.Neo4jWriter", return_value=fake_neo4j),
        patch("gdelt_raw.clients.AsyncQdrantClient", return_value=MagicMock()),
        patch("gdelt_raw.clients.QdrantWriter", return_value=fake_qdrant),
        patch("feeds.gdelt_raw_collector.run_forward", new=fake_forward),
    ):
        from feeds.gdelt_raw_collector import run_once

        await run_once()

    assert order == ["schema", "forward"]
