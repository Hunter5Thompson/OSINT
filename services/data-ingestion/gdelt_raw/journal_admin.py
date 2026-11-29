"""Snapshot and restore a paused GDELT journal without touching shared cache data."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from redis.exceptions import WatchError

from gdelt_raw.state import JOURNAL_META, JOURNAL_VERSION, PROJECTIONS, GDELTState

CURSOR = "gdelt:forward:last_slice:parquet"
IMPORT = "gdelt:journal:import"
LEGACY_PREFIXES = ("gdelt:slice:", "gdelt:forward:", "gdelt:pending:", "gdelt:backfill:")


def check_slice_id(value: str) -> str:
    parsed = datetime.strptime(value, "%Y%m%d%H%M%S")
    if parsed.strftime("%Y%m%d%H%M%S") != value or parsed.second or parsed.minute % 15:
        raise ValueError("Expected a UTC quarter-hour slice ID (YYYYMMDDHHMMSS)")
    return value


async def _read_value(redis, key: str) -> list:
    kind = await redis.type(key)
    if kind == "string":
        return [kind, await redis.get(key)]
    if kind == "zset":
        return [kind, [list(item) for item in await redis.zrange(key, 0, -1, withscores=True)]]
    if kind == "set":
        return [kind, sorted(await redis.smembers(key))]
    if kind == "hash":
        return [kind, await redis.hgetall(key)]
    raise RuntimeError(f"Unsupported or disappearing journal key {key} ({kind})")


async def snapshot_journal(redis, output: Path, *, legacy: bool) -> int:
    if not legacy:
        await GDELTState(redis).journal_phase()
    elif await redis.exists(JOURNAL_META):
        raise RuntimeError("The legacy source already contains a versioned journal")
    keys = {
        key async for key in redis.scan_iter(match="gdelt:*", count=500)
        if key != IMPORT and (not legacy or key.startswith(LEGACY_PREFIXES))
    }
    snapshot = {key: await _read_value(redis, key) for key in sorted(keys)}
    # Finish and sync a sibling file first. Link without replacing a prior snapshot.
    with NamedTemporaryFile(mode="w", dir=output.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump({"legacy": legacy, "keys": snapshot}, file, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
            os.link(temporary, output)
            directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)
    return len(snapshot)


def _normalize_legacy(keys: dict[str, list]) -> None:
    for store in PROJECTIONS:
        pending = f"gdelt:pending:{store}"
        if pending in keys:
            for entry in keys[pending][1]:
                check_slice_id(entry[0])
                entry[1] = 0.0
    states = [key for key in keys if key.startswith("gdelt:backfill:") and key.endswith(":total")]
    job_refs: dict[str, list[str]] = {}
    for key in states:
        prefix = key.removesuffix("total")
        pending = keys.get(prefix + "pending", ["zset", []])[1]
        failed = keys.get(prefix + "failed", ["set", []])[1]
        done = keys.get(prefix + "done", ["set", []])[1]
        # The legacy implementation could acknowledge a job before the stores.
        # Preserve its identity and requeue known unconfirmed members.
        if done:
            unconfirmed = [sid for sid in done if any(
                keys.get(f"gdelt:slice:{sid}:{store}") != ["string", "done"]
                for store in PROJECTIONS
            )]
            done[:] = sorted(set(done) - set(unconfirmed))
            pending.extend([sid, 0.0] for sid in unconfirmed)
            if not done:
                del keys[prefix + "done"]
        pending_ids = set(item[0] for item in pending) - set(failed) - set(done)
        if pending_ids:
            keys[prefix + "pending"] = ["zset", [[sid, 0.0] for sid in sorted(pending_ids)]]
        else:
            keys.pop(prefix + "pending", None)
        job_id = prefix.removeprefix("gdelt:backfill:").removesuffix(":")
        for sid in set(failed) | pending_ids:
            job_refs.setdefault(sid, []).append(job_id)
        complete = len(set(done) | set(failed) | pending_ids) == int(keys[key][1])
        status = "running" if pending_ids else "partial" if failed else "done"
        keys[prefix + "state"] = ["string", status if complete else "needs_reconciliation"]
    keys.update({f"gdelt:job_refs:{sid}": ["set", sorted(jobs)] for sid, jobs in job_refs.items()})


def _queue_value(pipe, key: str, entry: list) -> None:
    kind, value = entry
    pipe.delete(key)
    if kind == "string":
        pipe.set(key, value)
    elif kind == "zset":
        pipe.zadd(key, dict(value))
    elif kind == "set":
        pipe.sadd(key, *value)
    elif kind == "hash":
        pipe.hset(key, mapping=value)
    else:
        raise ValueError(f"Unsupported journal key type {kind}")


def _inventory_projection_states(path: Path, after: str) -> dict[str, dict[str, bool]]:
    projections = {}
    seen = set()
    with path.open() as lines:
        for line in lines:
            report = json.loads(line)
            sid = check_slice_id(report["slice"])
            if sid <= after or sid in seen:
                raise ValueError("Inventory needs unique slices after the confirmed lower bound")
            seen.add(sid)
            classification = report["state"]
            if classification == "incomplete_parquet":
                continue
            if classification not in ("complete", "missing_projections"):
                raise ValueError(f"Unverified slice in inventory: {sid}")
            missing = report["missing"]
            if set(missing) != set(PROJECTIONS):
                raise ValueError(f"Missing store coverage in inventory for {sid}")
            verified = {}
            for store in PROJECTIONS:
                counts = missing[store]
                fields = {"events", "documents", "mentions"} if store == "neo4j" else {"points"}
                valid_counts = all(type(value) is int and value >= 0 for value in counts.values())
                if set(counts) != fields or not valid_counts:
                    raise ValueError(f"Invalid projected counts for {sid}/{store}")
                verified[store] = not any(counts.values())
            if all(verified.values()) != (classification == "complete"):
                raise ValueError(f"Inconsistent classification for {sid}")
            projections[sid] = verified
    return projections


async def bootstrap_journal(
    state: GDELTState, last_confirmed: str, *, inventory: Path | None = None,
) -> None:
    check_slice_id(last_confirmed)
    projections = _inventory_projection_states(inventory, last_confirmed) if inventory else {}
    redis = state.r
    try:
        async with redis.pipeline(transaction=True) as pipe:
            await pipe.watch(JOURNAL_META, IMPORT, CURSOR)
            if [key async for key in redis.scan_iter(match="gdelt:*")]:
                raise RuntimeError("Bootstrap requires an empty journal. Use a verified restore.")
            pipe.multi()
            for sid, confirmed in projections.items():
                for stream in ("events", "gkg", "mentions"):
                    pipe.set(f"gdelt:slice:{sid}:{stream}:parquet", "done")
                for store, exists in confirmed.items():
                    if exists:
                        pipe.set(f"gdelt:slice:{sid}:{store}", "done")
                    else:
                        pipe.zadd(f"gdelt:pending:{store}", {sid: 0})
            pipe.set(CURSOR, last_confirmed)
            pipe.hset(JOURNAL_META, mapping={"version": JOURNAL_VERSION, "phase": "catchup"})
            await pipe.execute()
    except WatchError as exc:
        raise RuntimeError("Concurrent journal initialization") from exc


async def restore_journal(state: GDELTState, source: Path) -> dict[str, int]:
    content = source.read_bytes()
    checksum = hashlib.sha256(content).hexdigest()
    snapshot = json.loads(content)
    keys = snapshot["keys"]
    legacy = snapshot["legacy"]
    if not keys or any(not key.startswith("gdelt:") or key == IMPORT for key in keys):
        raise ValueError("Invalid snapshot source keys")
    cursor_kind, cursor = keys[CURSOR]
    if cursor_kind != "string":
        raise ValueError("Invalid snapshot cursor")
    check_slice_id(cursor)
    if legacy:
        if any(not key.startswith(LEGACY_PREFIXES) for key in keys):
            raise ValueError("Invalid legacy journal namespace")
        _normalize_legacy(keys)
        metadata = {"version": JOURNAL_VERSION, "phase": "catchup"}
    else:
        kind, metadata = keys.pop(JOURNAL_META)
        if kind != "hash" or metadata.get("version") != JOURNAL_VERSION:
            raise ValueError("Invalid snapshot journal version")
        if metadata.get("phase") not in ("ready", "catchup"):
            raise ValueError("Invalid snapshot journal phase")
    metadata["snapshot_sha256"] = checksum
    redis = state.r
    try:
        async with redis.pipeline(transaction=True) as pipe:
            await pipe.watch(JOURNAL_META, IMPORT, CURSOR)
            if await pipe.hget(JOURNAL_META, "snapshot_sha256") == checksum:
                return {"keys": len(keys), "restored": 0}
            marker = await pipe.get(IMPORT)
            if marker != checksum:
                occupied = [key async for key in redis.scan_iter(match="gdelt:*")]
                if occupied:
                    raise RuntimeError(
                        "Restore requires an empty target or the same interrupted import",
                    )
                pipe.multi()
                pipe.set(IMPORT, checksum)
                await pipe.execute()

        restored = 0
        for key, entry in keys.items():
            async with redis.pipeline(transaction=True) as pipe:
                await pipe.watch(JOURNAL_META, IMPORT, key)
                if await pipe.exists(JOURNAL_META) or await pipe.get(IMPORT) != checksum:
                    raise RuntimeError("Journal changed during import")
                if await pipe.exists(key) and await _read_value(pipe, key) == entry:
                    continue
                pipe.multi()
                _queue_value(pipe, key, entry)
                await pipe.execute()
                restored += 1
        for key, entry in keys.items():
            if await _read_value(redis, key) != entry:
                raise RuntimeError(f"Imported key does not match: {key}")
        async with redis.pipeline(transaction=True) as pipe:
            await pipe.watch(JOURNAL_META, IMPORT)
            if await pipe.exists(JOURNAL_META) or await pipe.get(IMPORT) != checksum:
                raise RuntimeError("Journal changed during verification")
            pipe.multi()
            pipe.hset(JOURNAL_META, mapping=metadata)
            pipe.delete(IMPORT)
            await pipe.execute()
        return {"keys": len(keys), "restored": restored}
    except WatchError as exc:
        raise RuntimeError("Concurrent journal change. Retry the same snapshot.") from exc
