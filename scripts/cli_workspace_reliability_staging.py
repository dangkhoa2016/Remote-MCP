"""Loopback-only Gateway -> Relay -> Agent reliability acceptance.

Uses synthetic enrollment and OAuth credentials; no production Agent mutation.
Prints only bounded markers, never CLI account names or credentials.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time

import httpx
import uvicorn
from gateway.relay import State, create_app

ROOT = pathlib.Path(__file__).resolve().parents[1]


def wait_for(fn, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("fixture deadline exceeded")


def main():
    with tempfile.TemporaryDirectory(prefix="krw-reliability-e2e-") as tmp:
        root = pathlib.Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "test_secret_hardening.py").write_text("# reviewed fixture\n")
        (workspace / "other_token.py").write_text("# not approved\n")
        (workspace / ".env").write_text("synthetic-only\n")
        (workspace / "alias.py").symlink_to("test_secret_hardening.py")
        token, control = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        os.environ.update(
            KRW_MCP_PUBLIC_URL="https://staging.invalid/mcp",
            KRW_LOGIN_USERNAME="staging-user",
            KRW_LOGIN_SALT=secrets.token_hex(16),
            KRW_LOGIN_PASSWORD_HASH=secrets.token_hex(32),
            KRW_OAUTH_CLIENT_ID="staging-only",
            KRW_OAUTH_CLIENT_SECRET=secrets.token_urlsafe(48),
            KRW_OAUTH_SIGNING_KEY=secrets.token_urlsafe(48),
            KRW_OAUTH_REDIRECT_URI="https://chatgpt.com/connector_platform/oauth/callback",
            KRW_AUTH_DB_PATH=str(root / "oauth.sqlite"),
            KRW_OAUTH_ENABLED="1", KRW_MCP_TOOLS_ENABLED="1",
            KRW_CONTROL_TOKEN=control, KRW_CLI_ENABLED="1",
            KRW_MAX_SHELL_SCRIPT_BYTES="65536",
        )
        state = State({"reliability-fixture": token}, control, cli_enabled=True)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        os.environ["KRW_RELAY_URL"] = base
        from gateway import server

        uv = uvicorn.Server(uvicorn.Config(create_app(state), log_level="error", access_log=False))
        thread = threading.Thread(target=lambda: uv.run(sockets=[sock]), daemon=True)
        thread.start()
        proc = None
        try:
            wait_for(lambda: uv.started)
            env = {k: v for k, v in os.environ.items() if not k.startswith("KRW_")}
            env.update(KRW_DEVICE_ID="reliability-fixture", KRW_AGENT_TOKEN=token,
                       KRW_RELAY_URL=base, KRW_WORKSPACE_ROOT=str(workspace),
                       KRW_ALLOW_CLI="1", KRW_ALLOW_FILE_WRITES="0",
                       KRW_CLI_HOME_MODE="host", KRW_MAX_SHELL_SCRIPT_BYTES="65536",
                       KRW_APPROVED_SOURCE_PATHS_JSON=json.dumps({str(workspace): ["test_secret_hardening.py"]}),
                       KRW_COMMAND_HISTORY_ENABLED="0", KRW_LOG_COMMAND_OUTPUT="0")
            with (root / "agent.log").open("w") as log:
                proc = subprocess.Popen([sys.executable, "-m", "agent.agent"], cwd=ROOT,
                                        env=env, stdout=log, stderr=subprocess.STDOUT)
                with httpx.Client(base_url=base, headers={"X-Control-Token": control},
                                  trust_env=False, timeout=27) as client:
                    wait_for(lambda: any(x["device_id"] == "reliability-fixture" and x["online"]
                        for x in client.get("/v1/control/devices").json()["devices"]))
                    device = "reliability-fixture"
                    def call(op, **args):
                        r = server.dispatch(device, op, args)
                        assert r.get("ok"), (op, r.get("error"))
                        return r["data"]
                    def job(script):
                        reply = server.run_shell(device, script, timeout_seconds=60)
                        assert reply.get("ok"), reply.get("error")
                        jid = reply["data"]["job_id"]
                        def complete():
                            s = call("get_cli_job", job_id=jid)
                            return s if s["state"] not in ("queued", "running") else None
                        status = wait_for(complete, 70)
                        assert status["exit_code"] == 0, status
                        return call("read_cli_log", job_id=jid)["text"]
                    info = call("get_device_info")
                    assert info["cli_home_mode"] == "host" and info["max_shell_script_bytes"] == 65536
                    print("STAGING_DEVICE_POLICY_PASS", flush=True)
                    for size in (4096, 4097, 65536):
                        prefix = "printf 'shell-e2e-ok\\n'\n#"
                        script = prefix + "é" * ((size - len(prefix)) // 2)
                        script += "x" * (size - len(script.encode("utf-8")))
                        assert len(script.encode("utf-8")) == size
                        assert job(script) == "shell-e2e-ok\n"
                        print(f"GATEWAY_RELAY_AGENT_SHELL_{size}_PASS", flush=True)
                    assert "ShellScriptTooLarge" in server.run_shell(device, "#" * 65537)["error"]
                    assert "NUL" in server.run_shell(device, "true\x00")["error"]
                    assert "nonempty" in server.run_shell(device, "   ")["error"]
                    response = client.post("/v1/control/dispatch", json={
                        "device_id": device, "operation": "run_cli",
                        "arguments": {"argv": ["bash", "-c", "#" * 65537]}})
                    assert response.status_code == 400
                    print("SHELL_NEGATIVE_BOUNDARIES_PASS", flush=True)
                    assert call("read_file", path="test_secret_hardening.py")["content"] == "# reviewed fixture\n"
                    for name, reason in (("other_token.py", "exact owner approval"),
                                         (".env", "protected name"), ("alias.py", "Symlink"),
                                         ("../x.py", "parent traversal")):
                        result = server.dispatch(device, "read_file", {"path": name})
                        assert not result.get("ok") and reason in result["error"], (name, result.get("error"))
                    print("PATH_APPROVAL_AND_DENIAL_PASS", flush=True)
                    script = '''set -eu
test "$HOME" = "$(getent passwd "$(id -u)" | cut -d: -f6)"
test -z "${KRW_AGENT_TOKEN+x}"
test -z "${GH_TOKEN+x}"
printf 'HOST_HOME_AND_ENV_PASS\\n'
if command -v gh >/dev/null 2>&1; then
  if gh auth status --hostname github.com >/dev/null 2>&1; then echo GH_AUTH_PASS; else echo GH_AUTH_UNAVAILABLE; fi
else echo GH_CLI_MISSING; fi
if command -v hf >/dev/null 2>&1; then
  if hf auth whoami >/dev/null 2>&1; then echo HF_AUTH_PASS; else echo HF_AUTH_UNAVAILABLE; fi
else echo HF_CLI_MISSING; fi
if command -v modal >/dev/null 2>&1; then
  if modal profile list >/dev/null 2>&1; then echo MODAL_PROFILE_LIST_PASS; else echo MODAL_PROFILE_UNAVAILABLE; fi
else echo MODAL_CLI_MISSING; fi
'''
                    result = job(script)
                    assert "HOST_HOME_AND_ENV_PASS" in result
                    print(result, end="", flush=True)
                    print("STAGING_E2E_PASS", flush=True)
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            uv.should_exit = True
            thread.join(timeout=10)
            sock.close()


if __name__ == "__main__":
    main()
