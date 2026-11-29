"""Monotonic query and stage durations correlated by one request ID."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import structlog
from langchain_core.runnables import RunnableBinding
from openai import APITimeoutError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = structlog.get_logger(__name__)
HEADER = b"x-odin-query-run-id"


@dataclass
class QueryTiming:
    run_id: str
    outcome: str | None = None


_timing: ContextVar[QueryTiming | None] = ContextVar("query_timing", default=None)


def _run_id(scope: Scope) -> str:
    for key, value in scope.get("headers", ()):
        if key == HEADER:
            try:
                return UUID(value.decode("ascii")).hex
            except (UnicodeError, ValueError):
                break
    return uuid4().hex


def record_query_outcome(outcome: str) -> None:
    current = _timing.get()
    if current is not None:
        current.outcome = outcome


class QueryTimingMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != "/query" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        timing = QueryTiming(_run_id(scope))
        token = _timing.set(timing)
        started = monotonic()
        status = None
        body_completed = False
        log.info("query_timing_started", run_id=timing.run_id)

        async def timed_send(message: Message) -> None:
            nonlocal status, body_completed
            if message["type"] == "http.response.start":
                status = message["status"]
                message.setdefault("headers", []).append((HEADER, timing.run_id.encode("ascii")))
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                body_completed = True

        try:
            await self.app(scope, receive, timed_send)
        except asyncio.CancelledError:
            timing.outcome = "cancelled"
            raise
        except Exception:
            timing.outcome = "failed"
            raise
        finally:
            log.info(
                "query_timing_finished", run_id=timing.run_id, http_status=status,
                outcome=timing.outcome or "failed", body_completed=body_completed,
                duration_ms=(monotonic() - started) * 1000,
            )
            _timing.reset(token)


def _model_fields(model: object) -> dict:
    if isinstance(model, RunnableBinding):
        model = model.bound
    fields = {}
    name = getattr(model, "model_name", None)
    if isinstance(name, str):
        fields["model"] = name
    base = getattr(model, "openai_api_base", None)
    if isinstance(base, str) and base:
        try:
            url = urlsplit(base)
            address = url.hostname or ""
            if ":" in address:
                address = f"[{address}]"
            if url.port is not None:
                address += f":{url.port}"
            fields["model_endpoint"] = f"{url.scheme}://{address}{url.path}"
        except ValueError:
            fields["model_endpoint"] = "invalid"
    timeout = getattr(model, "request_timeout", None)
    if isinstance(timeout, (float, int)):
        fields["model_timeout_s"] = timeout
    elif isinstance(timeout, httpx.Timeout):
        fields["model_timeout_s"] = timeout.read
    return fields


@asynccontextmanager
async def timed_phase(name: str, *, deadline_s: float | None = None, model: object = None):
    timing = _timing.get()
    started = monotonic()
    outcome = "completed"
    error = None
    try:
        async with asyncio.timeout(deadline_s):
            yield
    except (TimeoutError, httpx.TimeoutException, APITimeoutError) as exc:
        outcome, error = "timeout", type(exc).__name__
        raise
    except asyncio.CancelledError as exc:
        outcome, error = "cancelled", type(exc).__name__
        raise
    except Exception as exc:
        outcome, error = "failed", type(exc).__name__
        raise
    finally:
        if timing is not None:
            log.info(
                "query_timing_phase", run_id=timing.run_id, phase=name, outcome=outcome,
                error=error, deadline_s=deadline_s, duration_ms=(monotonic() - started) * 1000,
                **_model_fields(model),
            )
