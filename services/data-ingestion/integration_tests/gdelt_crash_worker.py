"""Child process for the three crash boundaries in test_gdelt_journal_live."""

import asyncio
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from redis.asyncio import Redis

from gdelt_raw import run
from gdelt_raw.state import GDELTState
from integration_tests.gdelt_fixtures import publish_slice


def crash() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


async def run_until_crash(url: str, root: Path, sid: str, phase: str) -> None:
    base = root / "parquet"
    async with Redis.from_url(url, decode_responses=True) as redis:
        state = GDELTState(redis)
        original_commit = state.commit_slice
        original_finish = state.finish_projection

        async def publish(_parsed, slice_id, *, state, parquet_base):
            publish_slice(parquet_base, slice_id)
            for stream in ("events", "mentions", "gkg"):
                await state.set_stream_parquet(slice_id, stream, "done")

        async def commit(*args, **kwargs):
            if phase == "parquet":
                crash()
            await original_commit(*args, **kwargs)
            if phase == "journal":
                crash()

        async def finish(store, *args, **kwargs):
            if phase == "store" and store == "neo4j":
                crash()
            return await original_finish(store, *args, **kwargs)

        async def write(_base, slice_id, _date):
            with (root / "writer-receipt").open("a") as receipt:
                receipt.write(f"neo4j/{slice_id}\n")
                receipt.flush()
                os.fsync(receipt.fileno())

        with (
            patch.object(run, "_extract_and_parse", AsyncMock()),
            patch.object(run, "_filter_and_write_parquet", publish),
            patch.object(state, "commit_slice", commit),
            patch.object(state, "finish_projection", finish),
        ):
            await run.run_forward_slice(
                run._entries_from_base(sid), state=state, parquet_base=base,
                neo4j_writer=SimpleNamespace(write_from_parquet=write),
                qdrant_writer=SimpleNamespace(upsert_from_parquet=AsyncMock()),
                tmp_dir=root / "downloads",
            )


if __name__ == "__main__":
    url, root, sid, phase = sys.argv[1:]
    asyncio.run(run_until_crash(url, Path(root), sid, phase))
