"""Actual TCP startup and correlation; run only inside isolated test container."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import httpx
from pytest import MonkeyPatch

sys.path.insert(0, str(Path.cwd() / "tests"))
from test_local_auth import load_auth, authenticate, token_form

HEADER = "X-KRW-Request-ID"
TRACE = re.compile(r"stage=(\w+) request_id=([a-f0-9]{24}) status=(\d+|None) elapsed_ms=(\d+|None)")
STAGES = {"frontend_received", "backend_forward_started", "backend_received",
          "tool_dispatch_started", "relay_received", "agent_job_acknowledged",
          "relay_completed", "tool_dispatch_completed", "backend_completed", "frontend_completed"}


def scenario(tracing, cli_enabled):
    with tempfile.TemporaryDirectory(prefix="rmd-tcp-") as tmp, MonkeyPatch.context() as mp:
        root = Path(tmp)
        auth, _, password = load_auth(mp, root)
        control, agent_token = secrets.token_hex(32), secrets.token_hex(32)
        env = {k: v for k, v in os.environ.items() if not k.startswith("KRW_")}
        for k in ("KRW_MCP_PUBLIC_URL", "KRW_LOGIN_USERNAME", "KRW_LOGIN_SALT",
                  "KRW_LOGIN_PASSWORD_HASH", "KRW_OAUTH_CLIENT_ID", "KRW_OAUTH_CLIENT_SECRET",
                  "KRW_OAUTH_SIGNING_KEY", "KRW_OAUTH_REDIRECT_URI", "KRW_AUTH_DB_PATH"):
            env[k] = os.environ[k]
        env.update(KRW_CONTROL_TOKEN=control, KRW_DEVICE_TOKENS_JSON=json.dumps({"fixture": agent_token}),
                   KRW_OAUTH_ENABLED="1", KRW_MCP_TOOLS_ENABLED="1",
                   KRW_CLI_ENABLED="1" if cli_enabled else "0",
                   KRW_RELAY_URL="http://127.0.0.1:8766",
                   KRW_MCP_LOG_REQUESTS="1" if tracing else "0",
                   KRW_MCP_LOG_PROTOCOL_ERRORS="1", PYTHONUNBUFFERED="1")
        procs, files = [], []
        cmds = [
            ("relay", 8766, [sys.executable, "-m", "uvicorn", "gateway.relay:app", "--host", "127.0.0.1", "--port", "8766", "--no-access-log"]),
            ("backend", 8767, [sys.executable, "-m", "gateway.server"]),
            ("frontend", 8765, [sys.executable, "-m", "uvicorn", "gateway.local_auth:app", "--host", "127.0.0.1", "--port", "8765", "--no-access-log"]),
        ]
        try:
            for name, port, cmd in cmds:
                f = (root / (name + ".log")).open("w")
                files.append(f)
                child_env = env.copy()
                if name == "backend": child_env["KRW_CLI_ENABLED"] = "1"
                p = subprocess.Popen(cmd, env=child_env, stdout=f, stderr=subprocess.STDOUT)
                procs.append(p)
                deadline = time.monotonic() + 15
                while True:
                    assert p.poll() is None, f"{name} exited before readiness"
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.25): break
                    except OSError:
                        assert time.monotonic() < deadline, f"{name} startup timeout"
                        time.sleep(.05)
            def frontend():
                return httpx.Client(base_url="http://127.0.0.1:8765", headers={"Host": "tunnel.test"}, trust_env=False, timeout=35)
            def relay():
                return httpx.Client(base_url="http://127.0.0.1:8766", headers={"Authorization": "Bearer " + agent_token}, trust_env=False, timeout=15)
            with frontend() as f:
                verifier, code = authenticate(f, auth, password)
                resp = f.post("/token", data=token_form(auth, verifier, code))
                assert resp.status_code == 200, "fixture OAuth failed"
                access = resp.json()["access_token"]
            with relay() as r:
                assert r.post("/v1/agent/register", json={"device_id": "fixture", "hostname": "synthetic", "platform": "test", "workspace": "test"}).status_code == 200

            def ack():
                with relay() as r:
                    j = r.post("/v1/agent/poll", json={"device_id": "fixture"}).json()["job"]
                    assert j and j["operation"] == "run_cli"
                    assert j["arguments"]["argv"][:2] == ["bash", "-c"]
                    # Do not execute the fixture script.
                    assert r.post("/v1/agent/result", json={"device_id": "fixture", "job_id": j["job_id"], "ok": True, "data": {"job_id": "synthetic-agent-ack"}}).status_code == 200

            def call(i, token=access):
                headers = [("Accept", "application/json, text/event-stream"),
                           ("MCP-Protocol-Version", "2026-07-28"), ("Mcp-Method", "tools/call"),
                           ("Mcp-Name", "run_shell"), (HEADER, "f"*24), (HEADER, "e"*24)]
                if token is not None: headers.append(("Authorization", "Bearer " + token))
                with frontend() as f:
                    return f.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": i,
                        "method": "tools/call", "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {}}, "name": "run_shell",
                        "arguments": {"device_id": "fixture", "script": "fixture-private-script"}}})

            denied = call(90, None)
            assert denied.status_code == 401, f"unauthenticated status {denied.status_code}"
            if cli_enabled:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    acks = [pool.submit(ack) for _ in range(2)]
                    reqs = [pool.submit(call, i) for i in (1, 2)]
                    responses = [r.result(timeout=40) for r in reqs]
                    for a in acks: a.result(timeout=15)
                assert all(r.status_code == 200 and "synthetic-agent-ack" in r.text for r in responses), "fixture acknowledgment failed"
            else:
                responses = [call(1)]
                assert responses[0].status_code == 200 and "403" in responses[0].text, "Relay denial not preserved"
            ids = [r.headers[HEADER] for r in responses] + [denied.headers[HEADER]]
            assert len(set(ids)) == len(ids)
            assert all(re.fullmatch(r"[a-f0-9]{24}", rid) and rid not in {"f"*24, "e"*24} for rid in ids)
            deadline = time.monotonic() + 3
            while True:
                logs = "\n".join((root / (name + ".log")).read_text() for name, _, _ in cmds)
                events = TRACE.findall(logs)
                if not tracing or all(any(s == "frontend_completed" and x == rid for s, x, _, _ in events) for rid in ids): break
                assert time.monotonic() < deadline, "trace completion timeout"
                time.sleep(.03)
            if tracing:
                for rid in ids[:-1]:
                    rows = [(stage, status) for stage, x, status, _ in events if x == rid]
                    expected = STAGES if cli_enabled else STAGES - {"agent_job_acknowledged"}
                    assert {s for s, _ in rows} == expected and len(rows) == len(expected), f"missing or duplicate stages: {rows}"
                    assert ("relay_completed", "200" if cli_enabled else "403") in rows
                blocked = [s for s, x, _, _ in events if x == ids[-1]]
                assert set(blocked) == {"frontend_received", "backend_forward_started", "backend_received", "backend_completed", "frontend_completed"}
                trace_lines = [line for line in logs.splitlines() if "stage=" in line and "request_id=" in line]
                for value in (access, agent_token, control, "fixture-private-script", "synthetic-agent-ack", "run_shell", "f"*24, "e"*24):
                    assert all(value not in line for line in trace_lines), "trace redaction failed"
            else:
                assert not events, "trace emitted while disabled"
            print(f"TCP tracing={tracing} relay_cli={cli_enabled}: PASS ({len(ids)} requests)", flush=True)
        finally:
            for p in reversed(procs):
                if p.poll() is None: p.terminate()
            for p in procs:
                try: p.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            for f in files: f.close()
        assert all(p.returncode in (0, -15) for p in procs), "unexpected process exit"
        print("OWNED_UVICORN_PROCESSES_STOPPED", flush=True)


if __name__ == "__main__":
    scenario(True, True)
    scenario(True, False)
    scenario(False, True)
    print("TCP_ACCEPTANCE_3_OF_3_PASS", flush=True)
