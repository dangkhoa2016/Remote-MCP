"""Opt-in, metadata-only tracing for the existing Gateway request path.

Trace IDs are correlation labels, never authentication or authorization.
The public frontend always replaces client-supplied IDs. Internal listeners
remain loopback-only and retain their existing independent access checks.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import time
from contextvars import ContextVar

HEADER = "X-KRW-Request-ID"
_HEADER_BYTES = HEADER.lower().encode("ascii")
_REQUEST_ID = re.compile(r"[0-9a-f]{24}\Z")
_BUILD_ID = re.compile(r"[0-9a-f]{40}\Z")
_STAGES = frozenset({
    "frontend_received", "frontend_completed", "backend_forward_started",
    "backend_received", "backend_completed", "tool_dispatch_started",
    "tool_dispatch_completed", "relay_received", "relay_completed",
    "agent_job_acknowledged",
})
TRACE_ID: ContextVar[str | None] = ContextVar("krw_trace_id", default=None)
LOG = logging.getLogger("krw.mcp.trace")


def build_commit() -> str:
    """Report only a validated provider-supplied commit, not arbitrary env text."""
    value = os.getenv("RENDER_GIT_COMMIT", "")
    return value if _BUILD_ID.fullmatch(value) else "unknown"


def enabled() -> bool:
    return os.getenv("KRW_MCP_LOG_REQUESTS", "0") == "1"


def new_id() -> str:
    return secrets.token_hex(12)


def current_id() -> str | None:
    return TRACE_ID.get()


def trace(stage: str, *, status: int | None = None,
          started: float | None = None) -> None:
    request_id = current_id()
    if not enabled() or stage not in _STAGES or not request_id:
        return
    elapsed = max(0, round((time.monotonic() - started) * 1000)) if started is not None else None
    # Never include paths, query strings, methods, tool names, arguments,
    # tokens, device names, exceptions, response bodies or raw headers.
    LOG.warning("stage=%s request_id=%s status=%s elapsed_ms=%s",
                stage, request_id, status, elapsed)


class RequestTraceMiddleware:
    """ASGI wrapper; does not consume request bodies or change access decisions."""

    def __init__(self, app, *, layer: str, path: str):
        if layer not in {"frontend", "backend", "relay"}:
            raise ValueError("Invalid trace layer")
        self.app, self.layer, self.path = app, layer, path

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") != self.path:
            return await self.app(scope, receive, send)
        incoming = [
            value.decode("ascii", errors="replace")
            for key, value in scope.get("headers", ())
            if key.lower() == _HEADER_BYTES
        ]
        request_id = (
            incoming[0] if self.layer != "frontend" and len(incoming) == 1
            and _REQUEST_ID.fullmatch(incoming[0]) else new_id()
        )
        token = TRACE_ID.set(request_id)
        started = time.monotonic()
        status = None

        async def traced_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                if self.layer == "frontend":
                    headers = [(k, v) for k, v in message.get("headers", ())
                               if k.lower() != _HEADER_BYTES]
                    message = {**message, "headers": headers + [
                        (_HEADER_BYTES, request_id.encode("ascii"))]}
            await send(message)

        try:
            trace(self.layer + "_received")
            await self.app(scope, receive, traced_send)
        finally:
            try:
                trace(self.layer + "_completed", status=status, started=started)
            finally:
                TRACE_ID.reset(token)
