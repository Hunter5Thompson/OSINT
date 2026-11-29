"""Redis-backed state for GDELT ingestion.

Two layers:
  - Per-slice per-stream/store state (primary truth)
  - Summary last-slice keys (for fast UI/status)
"""

from __future__ import annotations

from time import time
from typing import Literal
from uuid import uuid4

from redis.exceptions import ConnectionError, TimeoutError
from structlog import get_logger

StreamName = Literal["events", "mentions", "gkg"]
StoreName = Literal["parquet", "neo4j", "qdrant"]
Projection = Literal["neo4j", "qdrant"]
STREAMS = ("events", "mentions", "gkg")
PROJECTIONS = ("neo4j", "qdrant")
JOURNAL_META = "gdelt:journal:metadata"
JOURNAL_SKIPPED = "gdelt:journal:skipped"
JOURNAL_VERSION = "1"


log = get_logger(__name__)


class JournalNotReadyError(RuntimeError):
    """The journal must be explicitly bootstrapped or restored before use."""

# Read every typed key before the first mutation. Redis serializes Lua scripts,
# but does not roll back writes if a later command raises a runtime error.
_COMMIT_SLICE = """
local sid = ARGV[1]
local version = redis.call('HGET', KEYS[11], 'version')
local phase = redis.call('HGET', KEYS[11], 'phase')
if version ~= ARGV[4] or (phase ~= 'ready' and phase ~= 'catchup') then
    return redis.error_reply('GDELT journal is not initialized')
end
local cursor = redis.call('GET', KEYS[1])
if redis.call('ZSCORE', 'gdelt:archived_slices', sid) then
    if ARGV[2] == '1' and (not cursor or cursor < sid) then
        redis.call('SET', KEYS[1], sid)
    end
    return 1
end
local graph = redis.call('GET', KEYS[2])
local vector = redis.call('GET', KEYS[3])
redis.call('ZSCORE', KEYS[4], sid)
redis.call('ZSCORE', KEYS[5], sid)
for i = 6, 8 do
    local stream = redis.call('GET', KEYS[i])
    if ARGV[3] ~= '1' and stream ~= 'done' then
        return redis.error_reply('Incomplete Parquet slice')
    end
end
local quarantinedGraph = redis.call('HEXISTS', KEYS[9], sid)
local quarantinedVector = redis.call('HEXISTS', KEYS[10], sid)
if graph ~= 'done' and quarantinedGraph == 0 then
    redis.call('ZADD', KEYS[4], 'NX', 0, sid)
end
if vector ~= 'done' and quarantinedVector == 0 then
    redis.call('ZADD', KEYS[5], 'NX', 0, sid)
end
if ARGV[3] == '1' then
    for i = 6, 8 do redis.call('SET', KEYS[i], 'done') end
end
if ARGV[2] == '1' and (not cursor or cursor < sid) then
    redis.call('SET', KEYS[1], sid)
end
return 1
"""

_ADVANCE_CURSOR = """
local cursor = redis.call('GET', KEYS[1])
if not cursor or cursor < ARGV[1] then
    redis.call('SET', KEYS[1], ARGV[1])
    return 1
end
return 0
"""


_CLAIM_PROJECTION = """
local sid, token, now, expiry = unpack(ARGV)
local due = redis.call('ZSCORE', KEYS[1], sid)
if not due or tonumber(due) > tonumber(now) then return 0 end
if redis.call('GET', KEYS[3]) == 'done' then
    redis.call('ZREM', KEYS[1], sid)
    return 0
end
redis.call('HSET', KEYS[2], sid, token)
redis.call('ZADD', KEYS[1], expiry, sid)
return 1
"""

_FINISH_PROJECTION = """
local sid, token, now, reason, retry, maximum = unpack(ARGV)
if redis.call('HGET', KEYS[2], sid) ~= token then return 0 end
local due = redis.call('ZSCORE', KEYS[1], sid)
if not due or tonumber(due) <= tonumber(now) then return 0 end
local attempts = tonumber(redis.call('HGET', KEYS[3], sid) or '0') + 1
redis.call('HGET', KEYS[4], sid)
redis.call('GET', KEYS[5])
local cursor = redis.call('GET', KEYS[6])
local other = redis.call('GET', KEYS[7])
redis.call('ZSCORE', KEYS[8], sid)
if reason == '' then
    redis.call('SET', KEYS[5], 'done')
    if other == 'done' then redis.call('ZADD', KEYS[8], 'NX', now, sid) end
    if not cursor or cursor < sid then redis.call('SET', KEYS[6], sid) end
    redis.call('ZREM', KEYS[1], sid)
    redis.call('HDEL', KEYS[3], sid)
else
    redis.call('SET', KEYS[5], 'failed:' .. reason)
    redis.call('HSET', KEYS[3], sid, attempts)
    if attempts >= tonumber(maximum) then
        redis.call('HSET', KEYS[4], sid, cjson.encode({reason=reason, attempts=attempts}))
        redis.call('ZREM', KEYS[1], sid)
    else
        local delay = math.min(86400, tonumber(retry) * 2 ^ (attempts - 1))
        redis.call('ZADD', KEYS[1], tonumber(now) + delay, sid)
    end
end
redis.call('HDEL', KEYS[2], sid)
return 1
"""

_RETRY_QUARANTINED = """
if redis.call('HEXISTS', KEYS[3], ARGV[1]) == 0 then return 0 end
redis.call('ZSCORE', KEYS[1], ARGV[1])
redis.call('HGET', KEYS[2], ARGV[1])
redis.call('ZADD', KEYS[1], 0, ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
redis.call('HDEL', KEYS[3], ARGV[1])
return 1
"""


def _stream_key(slice_id: str, stream: StreamName) -> str:
    return f"gdelt:slice:{slice_id}:{stream}:parquet"


def _store_key(slice_id: str, store: Literal["neo4j", "qdrant"]) -> str:
    return f"gdelt:slice:{slice_id}:{store}"


def _pending_key(store: Literal["neo4j", "qdrant"]) -> str:
    return f"gdelt:pending:{store}"


def _last_slice_key(store: StoreName) -> str:
    return f"gdelt:forward:last_slice:{store}"


class GDELTState:
    def __init__(self, redis_client):
        self.r = redis_client

    async def journal_phase(self, *, ready_only: bool = False) -> str:
        version, phase = await self.r.hmget(JOURNAL_META, "version", "phase")
        if version != JOURNAL_VERSION or phase not in ("catchup", "ready"):
            raise JournalNotReadyError("GDELT journal has no supported bootstrap or import marker")
        if ready_only and phase != "ready":
            raise JournalNotReadyError("GDELT journal catch-up must finish before this operation")
        return phase

    async def memory_status(self) -> float:
        memory = await self.r.info("memory")
        limit = memory["maxmemory"]
        counted = memory["used_memory"] - memory.get("mem_not_counted_for_evict", 0)
        ratio = max(0, counted) / limit if limit else 0.0
        if ratio >= 0.85:
            log.error("gdelt_journal_memory_critical", ratio=ratio, limit=limit)
        elif ratio >= 0.70:
            log.warning("gdelt_journal_memory_warning", ratio=ratio, limit=limit)
        return ratio

    async def set_stream_parquet(self, slice_id: str, stream: StreamName, value: str):
        await self.r.set(_stream_key(slice_id, stream), value)

    async def get_stream_parquet(self, slice_id: str, stream: StreamName) -> str | None:
        return await self.r.get(_stream_key(slice_id, stream))

    async def set_store_state(
        self, slice_id: str, store: Literal["neo4j", "qdrant"], value: str
    ):
        await self.r.set(_store_key(slice_id, store), value)

    async def get_store_state(
        self, slice_id: str, store: Literal["neo4j", "qdrant"]
    ) -> str | None:
        return await self.r.get(_store_key(slice_id, store))

    async def add_pending(self, store: Literal["neo4j", "qdrant"], slice_id: str):
        await self.r.zadd(_pending_key(store), {slice_id: 0}, nx=True)

    async def remove_pending(self, store: Literal["neo4j", "qdrant"], slice_id: str):
        await self.r.zrem(_pending_key(store), slice_id)

    async def list_pending(
        self, store: Literal["neo4j", "qdrant"], limit: int = 10
    ) -> list[str]:
        return await self.r.zrange(_pending_key(store), 0, limit - 1)

    async def set_last_slice(self, store: StoreName, slice_id: str):
        await self.r.set(_last_slice_key(store), slice_id)

    async def get_last_slice(self, store: StoreName) -> str | None:
        return await self.r.get(_last_slice_key(store))

    async def advance_last_slice(self, store: StoreName, slice_id: str) -> bool:
        """Atomically advance a timestamp cursor, including across workers."""
        return bool(await self.r.eval(_ADVANCE_CURSOR, 1, _last_slice_key(store), slice_id))

    async def commit_slice(
        self, slice_id: str, *, advance: bool, recovered: bool = False,
    ) -> None:
        """Record both projections and then advance the forward Parquet cursor."""
        keys = [
            _last_slice_key("parquet"),
            *(_store_key(slice_id, store) for store in PROJECTIONS),
            *(_pending_key(store) for store in PROJECTIONS),
            *(_stream_key(slice_id, stream) for stream in STREAMS),
            *(f"gdelt:quarantine:{store}" for store in PROJECTIONS),
            JOURNAL_META,
        ]
        try:
            await self.r.eval(
                _COMMIT_SLICE, len(keys), *keys,
                slice_id, int(advance), int(recovered), JOURNAL_VERSION,
            )
        except (ConnectionError, TimeoutError):
            # A lost response can mean the script committed. Confirm every part
            # of the transaction before letting an external writer proceed.
            async with self.r.pipeline(transaction=True) as pipe:
                pipe.get(keys[0])
                for key in keys[1:3]:
                    pipe.get(key)
                for key in keys[3:5]:
                    pipe.zscore(key, slice_id)
                for key in keys[5:8]:
                    pipe.get(key)
                for key in keys[8:10]:
                    pipe.hexists(key, slice_id)
                pipe.hmget(JOURNAL_META, "version", "phase")
                result = await pipe.execute()
            cursor, graph, vector, graph_due, vector_due = result[:5]
            graph_quarantined, vector_quarantined = result[8:10]
            version, phase = result[10]
            if (version != JOURNAL_VERSION or phase not in ("ready", "catchup")
                    or advance and (cursor is None or cursor < slice_id)
                    or result[5:8] != ["done"] * len(STREAMS)
                    or graph != "done" and graph_due is None and not graph_quarantined
                    or vector != "done" and vector_due is None and not vector_quarantined):
                raise

    async def due_projections(self, store: Projection, limit: int) -> list[str]:
        return await self.r.zrangebyscore(_pending_key(store), "-inf", time(), start=0, num=limit)

    async def claim_projection(self, store: Projection, slice_id: str, lease: float) -> str | None:
        token = uuid4().hex
        now = time()
        claimed = await self.r.eval(
            _CLAIM_PROJECTION, 3, _pending_key(store), f"gdelt:leases:{store}",
            _store_key(slice_id, store), slice_id, token, now, now + lease,
        )
        return token if claimed else None

    async def finish_projection(
        self, store: Projection, slice_id: str, token: str,
        *, error: str = "", retry: float = 300, maximum: int = 5,
    ) -> bool:
        other = "qdrant" if store == "neo4j" else "neo4j"
        return bool(await self.r.eval(
            _FINISH_PROJECTION, 8, _pending_key(store), f"gdelt:leases:{store}",
            f"gdelt:attempts:{store}", f"gdelt:quarantine:{store}", _store_key(slice_id, store),
            _last_slice_key(store), _store_key(slice_id, other), "gdelt:completed_slices",
            slice_id, token, time(), error[:500], retry, maximum,
        ))

    async def retry_quarantined(self, store: Projection, slice_id: str) -> bool:
        return bool(await self.r.eval(
            _RETRY_QUARANTINED, 3, _pending_key(store), f"gdelt:attempts:{store}",
            f"gdelt:quarantine:{store}", slice_id,
        ))

    async def is_slice_fully_done(self, slice_id: str) -> bool:
        if await self.r.zscore("gdelt:archived_slices", slice_id) is not None:
            return True
        for st in ("events", "mentions", "gkg"):
            if await self.get_stream_parquet(slice_id, st) != "done":
                return False
        for store in ("neo4j", "qdrant"):
            if await self.get_store_state(slice_id, store) != "done":
                return False
        return True
