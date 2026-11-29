"""Drain a blocking I/O call before the async owner can lease the feed again."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import structlog

log = structlog.get_logger(__name__)


async def run_blocking[T](
    operation: Callable[..., T], *args: object,
    on_cancel: Callable[[T], Awaitable[None]] | None = None, **kwargs: object,
) -> T:
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A running thread cannot be cancelled. Keep the APScheduler instance
        # occupied through the HTTP client's deadline and any owned cleanup.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            try:
                result = task.result()
                if on_cancel is not None:
                    await on_cancel(result)
            except Exception:
                log.exception("feed_thread_drain_failed")
        raise
