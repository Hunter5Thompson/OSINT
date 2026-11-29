"""Exercise the scheduler collector and six GDELT CLI entry points."""

import asyncio
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import time

import pytest
from click.testing import CliRunner
from redis.asyncio import Redis

from feeds.gdelt_raw_collector import run_once
from gdelt_raw import backfill
from gdelt_raw.backfill import BackfillQueue
from gdelt_raw.cli import main
from gdelt_raw.config import get_settings
from gdelt_raw.journal_admin import bootstrap_journal
from gdelt_raw.run import initialize_backfill
from gdelt_raw.state import GDELTState
from integration_tests.gdelt_fixtures import publish_slice

pytestmark = [pytest.mark.integration, pytest.mark.live]

INITIAL = "20261009234500"
SCHEDULED = "20261010000000"
FORWARD = "20261010001500"
BACKFILL = "20261010003000"
RESUME = "20261010004500"
JOB = "resume-fixture"


@pytest.fixture
def dependency_server():
    class Handler(BaseHTTPRequestHandler):
        def respond(self, payload: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path != "/lastupdate.txt":
                self.send_error(404)
                return
            self.respond("\n".join(
                f"1 unused {self.server.url}/{self.server.sid}.{suffix}"
                for suffix in ("export.CSV.zip", "mentions.CSV.zip", "gkg.csv.zip")
            ).encode())

        def do_POST(self):
            if self.path != "/embed":
                self.send_error(404)
                return
            self.rfile.read(int(self.headers["Content-Length"]))
            self.respond(b"[[1.0]]")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.url = f"http://127.0.0.1:{server.server_port}"
        server.sid = SCHEDULED
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


async def test_gdelt_entry_points_use_journal_and_leave_cache_untouched(
    journal_container, cache_url, neo4j_endpoint, qdrant_url, dependency_server,
    tmp_path, monkeypatch,
):
    url, password = neo4j_endpoint
    for key, value in {
        "GDELT_JOURNAL_REDIS_URL": journal_container.redis_url,
        "REDIS_URL": cache_url,
        "NEO4J_URL": url,
        "NEO4J_USER": "neo4j",
        "NEO4J_PASSWORD": password,
        "QDRANT_URL": qdrant_url,
        "TEI_EMBED_URL": dependency_server.url,
        "GDELT_BASE_URL": dependency_server.url,
        "GDELT_PARQUET_PATH": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        await exercise_entry_points(
            journal_container.redis_url, cache_url, dependency_server, tmp_path, monkeypatch,
        )
    finally:
        get_settings.cache_clear()


async def exercise_entry_points(journal_url, cache_url, upstream, parquet_base, monkeypatch):
    runner = CliRunner()

    async def invoke(*args: str) -> str:
        result = await asyncio.to_thread(runner.invoke, main, args, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return result.output

    async with (
        Redis.from_url(journal_url, decode_responses=True) as journal,
        Redis.from_url(cache_url, decode_responses=True) as cache,
    ):
        state = GDELTState(journal)
        await cache.set("test:cache:sentinel", "untouched")
        await bootstrap_journal(state, INITIAL)

        publish_slice(parquet_base, SCHEDULED)
        await run_once()
        assert await state.is_slice_fully_done(SCHEDULED)
        assert await state.get_last_slice("parquet") == SCHEDULED

        publish_slice(parquet_base, FORWARD)
        upstream.sid = FORWARD
        await invoke("forward")
        assert await state.is_slice_fully_done(FORWARD)
        assert await state.get_last_slice("parquet") == FORWARD

        publish_slice(parquet_base, BACKFILL)
        clock = "2026-10-10T00:30"
        await invoke("backfill", "--from", clock, "--to", clock)
        assert await state.is_slice_fully_done(BACKFILL)

        publish_slice(parquet_base, RESUME)
        start = datetime(2026, 10, 10, 0, 45)
        await initialize_backfill(state, job_id=JOB, start=start, end=start)
        queue = BackfillQueue(state, JOB)
        claimed = await queue.claim(60)
        assert claimed and claimed[0] == RESUME
        assert not await state.is_slice_fully_done(RESUME)
        after_expiry = time() + 61
        monkeypatch.setattr(backfill, "time", lambda: after_expiry)

        status = await invoke("status", "--job", JOB)
        assert f"open {RESUME}" in status
        await invoke("resume", JOB)
        assert await queue.status() == "done"
        assert await state.is_slice_fully_done(RESUME)
        assert await state.get_last_slice("parquet") == FORWARD

        reconciliation = await invoke("reconcile")
        assert f"parquet last_slice: {FORWARD}" in reconciliation
        assert "Lagging:" not in reconciliation
        doctor = await invoke("doctor")
        assert "GDELT journal:   ✓ version=1 phase=ready" in doctor
        assert await cache.keys("*") == ["test:cache:sentinel"]
        assert await cache.get("test:cache:sentinel") == "untouched"
