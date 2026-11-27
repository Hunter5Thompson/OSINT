"""Durable backfill job membership and fenced slice claims."""

from __future__ import annotations

from time import time
from uuid import uuid4

from redis.exceptions import WatchError

from gdelt_raw.state import GDELTState

_INIT_JOB = """
local existing = redis.call('GET', KEYS[1])
local total = redis.call('GET', KEYS[2])
redis.call('GET', KEYS[3])
if total then
    if existing ~= ARGV[1] then return redis.error_reply('Backfill scope differs') end
    return tonumber(total)
end
if redis.call('HEXISTS', 'gdelt:archived_jobs', ARGV[2]) == 1 then
    return redis.error_reply('Backfill job is archived')
end
if existing or redis.call('ZCARD', KEYS[4]) > 0 then
    return redis.error_reply('Backfill job is incomplete')
end
for i = 3, #ARGV do redis.call('SCARD', 'gdelt:job_refs:' .. ARGV[i]) end
for i = 3, #ARGV do
    redis.call('ZADD', KEYS[4], 0, ARGV[i])
    redis.call('SADD', 'gdelt:job_refs:' .. ARGV[i], ARGV[2])
end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('SET', KEYS[2], #ARGV - 2)
redis.call('SET', KEYS[3], 'running')
return #ARGV - 2
"""

_CLAIM_JOB_SLICE = """
local sid = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 1)[1]
if not sid then return false end
redis.call('HSET', KEYS[2], sid, ARGV[3])
redis.call('ZADD', KEYS[1], ARGV[2], sid)
return sid
"""

_FINISH_JOB_SLICE = """
local sid, token, now, reason, job = unpack(ARGV)
if redis.call('HGET', KEYS[2], sid) ~= token then return 0 end
local expiry = redis.call('ZSCORE', KEYS[1], sid)
if not expiry or tonumber(expiry) <= tonumber(now) then return 0 end
redis.call('ZSCORE', KEYS[1], sid)
redis.call('SISMEMBER', KEYS[3], sid)
redis.call('SISMEMBER', KEYS[4], sid)
redis.call('GET', KEYS[5])
local total = tonumber(redis.call('GET', KEYS[6]))
redis.call('GET', KEYS[7])
if not total then return redis.error_reply('Missing backfill total') end
local refs = 'gdelt:job_refs:' .. sid
redis.call('SCARD', refs)
redis.call('ZSCORE', 'gdelt:completed_jobs', job)
if reason == '' then
    redis.call('SADD', KEYS[3], sid)
    redis.call('SREM', KEYS[4], sid)
    redis.call('DEL', KEYS[7])
    redis.call('SREM', refs, job)
else
    redis.call('SADD', KEYS[4], sid)
    redis.call('SREM', KEYS[3], sid)
    redis.call('SET', KEYS[7], reason)
end
redis.call('ZREM', KEYS[1], sid)
redis.call('HDEL', KEYS[2], sid)
local failed = redis.call('SCARD', KEYS[4])
local pending = redis.call('ZCARD', KEYS[1])
local done = redis.call('SCARD', KEYS[3])
local status = 'running'
if done + failed + pending ~= total then
    status = 'needs_reconciliation'
elseif pending == 0 then
    status = (failed == 0) and 'done' or 'partial'
end
if status == 'done' then redis.call('ZADD', 'gdelt:completed_jobs', 'NX', now, job) end
redis.call('SET', KEYS[5], status)
return 1
"""

_REQUEUE_FAILED = """
if not redis.call('GET', KEYS[3]) then
    if redis.call('HEXISTS', 'gdelt:archived_jobs', ARGV[1]) == 1 then return 0 end
    return redis.error_reply('Unknown backfill job')
end
redis.call('ZCARD', KEYS[1])
local failed = redis.call('SMEMBERS', KEYS[2])
for _, sid in ipairs(failed) do redis.call('ZADD', KEYS[1], 'NX', 0, sid) end
if #failed > 0 then
    redis.call('DEL', KEYS[2])
    redis.call('SET', KEYS[4], 'running')
end
return #failed
"""


class BackfillQueue:
    def __init__(self, state: GDELTState, job_id: str):
        self.redis = state.r
        self.job_id = job_id
        self.prefix = f"gdelt:backfill:{job_id}:"

    async def initialize(self, slices: list[str]) -> int:
        keys = [self.prefix + key for key in ("scope", "total", "state", "pending")]
        scope = f"{slices[0]}:{slices[-1]}"
        return await self.redis.eval(_INIT_JOB, len(keys), *keys, scope, self.job_id, *slices)

    async def claim(self, lease_seconds: float) -> tuple[str, str] | None:
        now = time()
        token = uuid4().hex
        sid = await self.redis.eval(
            _CLAIM_JOB_SLICE, 2, self.prefix + "pending", self.prefix + "leases",
            now, now + lease_seconds, token,
        )
        return (sid, token) if sid else None

    async def finish(self, sid: str, token: str, *, error: str = "") -> bool:
        keys = [self.prefix + key for key in (
            "pending", "leases", "done", "failed", "state", "total", f"failed:{sid}:reason",
        )]
        return bool(await self.redis.eval(
            _FINISH_JOB_SLICE, len(keys), *keys, sid, token, time(), error[:500], self.job_id,
        ))

    async def requeue_failed(self) -> int:
        keys = [self.prefix + key for key in ("pending", "failed", "total", "state")]
        return await self.redis.eval(_REQUEUE_FAILED, len(keys), *keys, self.job_id)

    async def reconcile_scope(self, slices: list[str]) -> int:
        keys = [self.prefix + suffix for suffix in (
            "scope", "total", "state", "pending", "done", "failed",
        )]
        scope_key, total_key, status_key, pending_key, done_key, failed_key = keys
        scope = f"{slices[0]}:{slices[-1]}"
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                await pipe.watch(*keys)
                if await pipe.get(scope_key) == scope:
                    return 0
                if await pipe.get(status_key) != "needs_reconciliation":
                    raise ValueError("Backfill job has no unresolved original scope")
                if int(await pipe.get(total_key)) != len(slices):
                    raise ValueError("Original scope does not match the recorded slice count")
                pending = set(await pipe.zrange(pending_key, 0, -1))
                done = await pipe.smembers(done_key)
                failed = await pipe.smembers(failed_key)
                expected = set(slices)
                known = pending | done | failed
                if known - expected or len(known) != len(pending) + len(done) + len(failed):
                    raise ValueError("Backfill membership conflicts with the supplied scope")
                missing = expected - known
                pipe.multi()
                if missing:
                    pipe.zadd(pending_key, dict.fromkeys(missing, 0))
                    for sid in missing:
                        pipe.sadd(f"gdelt:job_refs:{sid}", self.job_id)
                pipe.set(scope_key, scope)
                status = "running" if pending or missing else ("partial" if failed else "done")
                pipe.set(status_key, status)
                await pipe.execute()
                return len(missing)
        except WatchError as exc:
            raise RuntimeError("Job changed during scope reconciliation. Retry.") from exc

    async def has_due(self) -> bool:
        return bool(await self.redis.zcount(self.prefix + "pending", "-inf", time()))

    async def status(self) -> str:
        status = await self.redis.get(self.prefix + "state")
        if status is None and await self.redis.hexists("gdelt:archived_jobs", self.job_id):
            return "done"
        return status
