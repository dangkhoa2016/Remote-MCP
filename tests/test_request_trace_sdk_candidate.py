"""Real MCP SDK ASGI, real OAuth and Relay, simulated transport and Agent."""
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
import importlib
import io
import logging
import re
import sys
from types import SimpleNamespace
import urllib.error

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.server.transport_security import TransportSecuritySettings
from gateway.request_trace import HEADER, RequestTraceMiddleware
from gateway.relay import State, create_app
from test_local_auth import load_auth, authenticate, token_form

STAGES = (
    "frontend_received", "backend_forward_started", "backend_received",
    "tool_dispatch_started", "relay_received", "agent_job_acknowledged",
    "relay_completed", "tool_dispatch_completed", "backend_completed",
    "frontend_completed",
)


@pytest.fixture
def stack(monkeypatch, tmp_path):
    auth, _, password = load_auth(monkeypatch, tmp_path)
    control = "fixture-control-" + "c" * 40
    agent_token = "fixture-agent-" + "a" * 40
    monkeypatch.setenv("KRW_CONTROL_TOKEN", control)
    monkeypatch.setenv("KRW_OAUTH_ENABLED", "1")
    monkeypatch.setenv("KRW_MCP_TOOLS_ENABLED", "1")
    monkeypatch.setenv("KRW_CLI_ENABLED", "1")
    monkeypatch.setenv("KRW_RELAY_URL", "http://127.0.0.1:8766")
    monkeypatch.setenv("KRW_MCP_LOG_REQUESTS", "1")
    monkeypatch.setenv("KRW_MCP_LOG_PROTOCOL_ERRORS", "1")
    monkeypatch.delitem(sys.modules, "gateway.server", raising=False)
    server = importlib.import_module("gateway.server")
    app = server.mcp.streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*"],
        ),
    )
    state = State({"fixture": agent_token}, control, cli_enabled=True)
    with TestClient(create_app(state), base_url="http://127.0.0.1:8766") as relay, \
         TestClient(RequestTraceMiddleware(app, layer="backend", path="/mcp"),
                    base_url="http://127.0.0.1:8767") as backend, \
         TestClient(auth.app, base_url="https://tunnel.test") as frontend:
        # Only transport seams are replaced; actual ASGI routes, SDK and auth run.
        class FrontendTransport:
            def __init__(self, *args, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            @asynccontextmanager
            async def stream(self, method, url, content, headers):
                assert url == "http://127.0.0.1:8767/mcp"
                response = await anyio.to_thread.run_sync(
                    lambda: backend.request(method, "/mcp", content=content, headers=headers))
                yield response
        monkeypatch.setattr(auth, "httpx", SimpleNamespace(
            AsyncClient=FrontendTransport, TimeoutException=httpx.TimeoutException,
            RequestError=httpx.RequestError))
        def relay_transport(req, timeout):
            assert req.full_url == "http://127.0.0.1:8766/v1/control/dispatch"
            response = relay.request(req.get_method(), "/v1/control/dispatch",
                                     content=req.data, headers=dict(req.header_items()))
            if response.status_code >= 400:
                raise urllib.error.HTTPError(req.full_url, response.status_code,
                    "fixture HTTP error", response.headers, io.BytesIO(response.content))
            return io.BytesIO(response.content)
        monkeypatch.setattr(server.urllib.request, "urlopen", relay_transport)
        verifier, code = authenticate(frontend, auth, password)
        token_response = frontend.post("/token", data=token_form(auth, verifier, code))
        assert token_response.status_code == 200
        access = token_response.json()["access_token"]
        agent_headers = {"Authorization": "Bearer " + agent_token}
        registered = relay.post("/v1/agent/register", headers=agent_headers, json={
            "device_id": "fixture", "hostname": "synthetic", "platform": "test", "workspace": "test"})
        assert registered.status_code == 200
        def agent_ack():
            job = relay.post("/v1/agent/poll", headers=agent_headers,
                             json={"device_id": "fixture"}).json()["job"]
            assert job and job["operation"] == "run_cli"
            assert job["arguments"]["argv"][:2] == ["bash", "-c"]
            # Never execute the submitted script.
            response = relay.post("/v1/agent/result", headers=agent_headers, json={
                "device_id": "fixture", "job_id": job["job_id"], "ok": True,
                "data": {"job_id": "synthetic-agent-ack"}})
            assert response.status_code == 200
        def call(access_token=access, marker="fixture-script", rid="f"*24):
            headers = {"Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call",
                "Mcp-Name": "run_shell", HEADER: rid}
            if access_token is not None:
                headers["Authorization"] = "Bearer " + access_token
            return frontend.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}, "name": "run_shell", "arguments": {
                    "device_id": "fixture", "script": marker}}})
        yield SimpleNamespace(call=call, ack=agent_ack, state=state, relay=relay,
                              access=access, backend=backend)


def trace_messages(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "krw.mcp.trace"]


def assert_chain(response, messages):
    assert response.status_code == 200, response.text
    assert "synthetic-agent-ack" in response.text, response.text
    rid = response.headers[HEADER]
    assert re.fullmatch(r"[a-f0-9]{24}", rid)
    assert rid != "f" * 24
    stages = [m.split()[0].split("=")[1] for m in messages if f"request_id={rid}" in m]
    assert stages == list(STAGES), messages
    return rid


def test_actual_sdk_trace_and_agent_ack(stack, caplog):
    with caplog.at_level(logging.WARNING, logger="krw.mcp.trace"):
        with ThreadPoolExecutor(max_workers=1) as executor:
            ack = executor.submit(stack.ack)
            response = stack.call()
            ack.result(timeout=10)
    messages = trace_messages(caplog)
    assert_chain(response, messages)
    for secret in ("fixture-script", "fixture-control-", "fixture-agent-",
                   stack.access, "synthetic-agent-ack", "f"*24, "run_shell"):
        assert all(secret not in message for message in messages)


def test_actual_sdk_denies_missing_token_and_preserves_relay_403(stack, caplog):
    with caplog.at_level(logging.WARNING, logger="krw.mcp.trace"):
        denied = stack.call(access_token=None)
        assert denied.status_code in (401, 403), denied.text
        rid = denied.headers[HEADER]
        assert not any("tool_dispatch_started" in m and f"request_id={rid}" in m
                       for m in trace_messages(caplog))
        stack.state.cli_enabled = False
        blocked = stack.call()
        assert blocked.status_code == 200, blocked.text
        assert "403" in blocked.text, blocked.text
        rid = blocked.headers[HEADER]
        assert any(f"stage=relay_completed request_id={rid} status=403" in m
                   for m in trace_messages(caplog))
        assert not any("agent_job_acknowledged" in m and f"request_id={rid}" in m
                       for m in trace_messages(caplog))


def test_actual_sdk_concurrent_correlation(stack, caplog):
    with caplog.at_level(logging.WARNING, logger="krw.mcp.trace"):
        with ThreadPoolExecutor(max_workers=4) as executor:
            acks = [executor.submit(stack.ack) for _ in range(2)]
            requests = [executor.submit(stack.call, marker=f"fixture-script-{i}") for i in range(2)]
            responses = [r.result(timeout=25) for r in requests]
            for a in acks: a.result(timeout=10)
    messages = trace_messages(caplog)
    assert len({assert_chain(r, messages) for r in responses}) == 2


def test_actual_sdk_trace_disabled(stack, monkeypatch, caplog):
    monkeypatch.setenv("KRW_MCP_LOG_REQUESTS", "0")
    with caplog.at_level(logging.WARNING, logger="krw.mcp.trace"):
        with ThreadPoolExecutor(max_workers=1) as executor:
            ack = executor.submit(stack.ack)
            response = stack.call()
            ack.result(timeout=10)
    assert response.status_code == 200 and "synthetic-agent-ack" in response.text
    assert re.fullmatch(r"[a-f0-9]{24}", response.headers[HEADER])
    assert not trace_messages(caplog)
