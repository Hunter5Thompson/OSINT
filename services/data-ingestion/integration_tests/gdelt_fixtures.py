"""Synthetic Parquet slices for the live GDELT fixtures."""

from pathlib import Path

import polars as pl

from gdelt_raw.recovery import _slice_date
from gdelt_raw.writers.parquet_writer import write_stream_parquet


def publish_slice(base: Path, sid: str, docs: pl.DataFrame | None = None) -> None:
    empty = pl.DataFrame({"fixture": []})
    for stream in ("events", "mentions", "gkg"):
        write_stream_parquet(
            docs if stream == "gkg" and docs is not None else empty,
            base_path=base, stream=stream, date=_slice_date(sid), slice_id=sid,
        )
