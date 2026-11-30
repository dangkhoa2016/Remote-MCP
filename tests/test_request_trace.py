"""Metadata-only request tracing; all HTTP and Agent results are synthetic."""
from contextlib import asynccontextmanager
import logging
import re

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.request_trace import (
    HEADER, RequestTraceMiddleware, build_commit, current_id, trace,
)
from test_local_auth import load_auth


def test_trace_frontend_backend_403_redaction(monkeypatch, tmp_path, caplog):
    auth, _, _ = load_auth(monkeypatch, tmp_path)
    monkeypatch.setenv("KRW_MCP_LOG_REQUESTS", "1")
    monkeypatch.setenv("KRW_MCP_LOG_PROTOCOL_ERRORS", "1")
    seen = []
    class Backend:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        @asynccontextmanager
        async def stream(self, method, url, content, headers):
            seen.append(headers[HEADER.lower()])
            yield httpx.Response(403, json={"error": {"message": "private-error"}})
    monkeypatch.setattr(auth.httpx, "AsyncClient", Backend)
    with caplog.at_level(logging.WARNING, logger="krw.mcp"):
        with TestClient(auth.app, base_url="https://tunnel.test") as client:
            res = client.post("/mcp", json={"method": "tools/call", "params": {
                "name": "run_shell", "arguments": {"script": "private-script"}}},
                headers={"Authorization": "Bearer private-token", HEADER: "a" * 24})
    rid = res.headers[HEADER]
    assert res.status_code == 403 and re.fullmatch(r"[0-9a-f]{24}", rid)
    assert seen == [rid] and rid != "a" * 24
    for stage in ("frontend_received", "backend_forward_started", "frontend_completed"):
        assert f"stage={stage} request_id={rid}" in caplog.text
    assert f"stage=frontend_completed request_id={rid} status=403" in caplog.text
    for secret in ("private-error", "private-script", "private-token", "run_shell", "a" * 24):
        assert secret not in caplog.text


def test_trace_before_host_validation(monkeypatch, tmp_path, caplog):
    auth, _, _ = load_auth(monkeypatch, tmp_path)
    monkeypatch.setenv("KRW_MCP_LOG_REQUESTS", "1")
    with caplog.at_level(logging.WARNING, logger="krw.mcp.trace"):
        with TestClient(auth.app, base_url="https://untrusted.test") as client:
            res = client.post("/mcp", json={"method": "tools/list"})
    rid = res.headers[HEADER]
    assert res.status_code == 400
    assert f"stage=frontend_received request_id={rid}" in caplog.text
    assert f"stage=frontend_completed request_id={rid} status=400" in caplog.text
    assert "backend_forward_started" not in caplog.text


def test_internal_trace_preserves_status_and_context(monkeypatch, caplog):
    monkeypatch.setenv("KRW_MCP_LOG_REQUESTS", "1")
    app = FastAPI()
    @app.post("/mcp")
    def backend():
        trace("tool_dispatch_started")
        return {"trace": current_id()}
    app.add_middleware(RequestTraceMiddleware, layer="backend", path="/mcp")
    rid = "0123456789abcdef01234567"
    with caplog.at_level(logging.WARNING, logger="krw.mcp.trace"):
        with TestClient(app) as client:
            res = client.post("/mcp", headers={HEADER: rid})
            invalid = client.post("/mcp", headers={HEADER: "untrusted value"})
    assert res.json()["trace"] == rid
    assert re.fullmatch(r"[0-9a-f]{24}", invalid.json()["trace"])
    assert invalid.json()["trace"] != rid
    for stage in ("backend_received", "tool_dispatch_started", "backend_completed"):
        assert f"stage={stage} request_id={rid}" in caplog.text
    assert "untrusted value" not in caplog.text
    assert current_id() is None


def test_tracing_opt_in_and_build_metadata(monkeypatch, caplog):
    monkeypatch.setenv("KRW_MCP_LOG_REQUESTS", "0")
    monkeypatch.setenv("RENDER_GIT_COMMIT", "invalid-private-value")
    assert build_commit() == "unknown"
    monkeypatch.setenv("RENDER_GIT_COMMIT", "b" * 40)
    assert build_commit() == "b" * 40
    app = FastAPI()
    @app.get("/mcp")
    def endpoint():
        return {"ok": True}
    app.add_middleware(RequestTraceMiddleware, layer="frontend", path="/mcp")
    with caplog.at_level(logging.WARNING, logger="krw.mcp.trace"):
        with TestClient(app) as client:
            res = client.get("/mcp")
    assert res.status_code == 200 and re.fullmatch(r"[0-9a-f]{24}", res.headers[HEADER])
    assert not [r for r in caplog.records if r.name == "krw.mcp.trace"]
