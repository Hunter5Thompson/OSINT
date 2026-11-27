"""Compact verified old state while retaining completed slice and job identities."""

from time import time

from gdelt_raw.state import GDELTState

_COMPACT_SLICE = """
local sid, cutoff = ARGV[1], tonumber(ARGV[2])
local done = tonumber(redis.call('ZSCORE', 'gdelt:completed_slices', sid))
if not done or done > cutoff then return 0 end
if redis.call('SCARD', 'gdelt:job_refs:' .. sid) > 0 then return 0 end
local prefix = 'gdelt:slice:' .. sid .. ':'
local fields = {'events:parquet', 'mentions:parquet', 'gkg:parquet', 'neo4j', 'qdrant'}
for _, field in ipairs(fields) do
    if redis.call('GET', prefix .. field) ~= 'done' then return 0 end
end
for _, store in ipairs({'neo4j', 'qdrant'}) do
    if redis.call('ZSCORE', 'gdelt:pending:' .. store, sid) then return 0 end
    if redis.call('HEXISTS', 'gdelt:quarantine:' .. store, sid) == 1 then return 0 end
end
redis.call('ZADD', 'gdelt:archived_slices', 'NX', done, sid)
for _, field in ipairs(fields) do redis.call('DEL', prefix .. field) end
redis.call('ZREM', 'gdelt:completed_slices', sid)
return 1
"""

_ARCHIVE_JOB = """
local job, cutoff = ARGV[1], tonumber(ARGV[2])
local finished = tonumber(redis.call('ZSCORE', 'gdelt:completed_jobs', job))
if not finished or finished > cutoff then return 0 end
local prefix = 'gdelt:backfill:' .. job .. ':'
local state = redis.call('GET', prefix .. 'state')
local total = tonumber(redis.call('GET', prefix .. 'total'))
local scope = redis.call('GET', prefix .. 'scope')
if state ~= 'done' or total ~= redis.call('SCARD', prefix .. 'done') then return 0 end
if redis.call('ZCARD', prefix .. 'pending') > 0 or redis.call('SCARD', prefix .. 'failed') > 0 then
    return 0
end
redis.call('HSET', 'gdelt:archived_jobs', job, cjson.encode({
    status=state, total=total, scope=scope, completed_at=finished,
}))
redis.call('DEL', prefix .. 'state', prefix .. 'total', prefix .. 'scope', prefix .. 'done')
redis.call('ZREM', 'gdelt:completed_jobs', job)
return 1
"""


async def compact_journal(state: GDELTState, *, batch_size: int) -> dict[str, int]:
    await state.journal_phase(ready_only=True)
    cutoff = time() - 90 * 24 * 60 * 60
    result = {}
    for kind, script in (("slices", _COMPACT_SLICE), ("jobs", _ARCHIVE_JOB)):
        # Scan with a rotating cursor so old records referenced by a live job
        # cannot get in the way of eligible records in every maintenance batch.
        cursor_key = f"gdelt:journal:compact:{kind}"
        cursor = int(await state.r.get(cursor_key) or 0)
        cursor, candidates = await state.r.zscan(
            f"gdelt:completed_{kind}", cursor=cursor, count=batch_size,
        )
        # Redis may return more than COUNT from a compact listpack, so only
        # commit a bounded number of operations per command invocation.
        compacted = 0
        for member, deadline in candidates:
            if deadline <= cutoff:
                compacted += await state.r.eval(script, 0, member, cutoff)
                if compacted >= batch_size:
                    break
        await state.r.set(cursor_key, cursor)
        result[kind] = compacted
    return result
