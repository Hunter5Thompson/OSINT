"""Atomic Parquet writer — .tmp + fsync + rename."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import polars as pl
import structlog

log = structlog.get_logger(__name__)


def sync_partition(partition: Path, base_path: Path) -> None:
    """Persist the file rename and any newly created partition ancestors."""
    directory = partition
    while True:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if directory == base_path.parent:
            return
        directory = directory.parent


def write_stream_parquet(
    df: pl.DataFrame,
    *,
    base_path: Path,
    stream: str,          # "events" | "mentions" | "gkg"
    date: str,            # "2026-04-25"
    slice_id: str,        # "20260425120000"
) -> Path:
    base_path = base_path.resolve()
    partition = base_path / stream / f"date={date}"
    partition.mkdir(parents=True, exist_ok=True)
    final = partition / f"{slice_id}.parquet"
    tmp = partition / f".{slice_id}.{uuid4().hex}.parquet.tmp"

    try:
        df.write_parquet(tmp, compression="snappy")
        with tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        tmp.replace(final)
        sync_partition(partition, base_path)
    finally:
        tmp.unlink(missing_ok=True)
    log.info("parquet_written",
             stream=stream, slice=slice_id, rows=df.height, path=str(final))
    return final


def slice_files(base_path: Path, slice_id: str) -> dict[str, Path]:
    date = f"{slice_id[:4]}-{slice_id[4:6]}-{slice_id[6:8]}"
    return {
        stream: base_path / stream / f"date={date}" / f"{slice_id}.parquet"
        for stream in ("events", "mentions", "gkg")
    }


def confirm_published_slice(base_path: Path, slice_id: str) -> bool:
    """Check archived footers and sync directory entries after an interrupted publish."""
    base_path = base_path.resolve()
    files = slice_files(base_path, slice_id)
    if not all(path.is_file() for path in files.values()):
        return False
    for path in files.values():
        pl.read_parquet_schema(path)
        sync_partition(path.parent, base_path)
    return True
