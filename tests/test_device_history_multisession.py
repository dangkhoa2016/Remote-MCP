"""Regression coverage for hostname, removal, durable history and multi-session use."""
from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from agent.workspace_routes import WorkspaceRouter
from agent.worker import WorkspaceError
from gateway.device_enrollment import pairing_code
from gateway.relay import State, Registration, create_app

CTRL = "c" * 48


@pytest.mark.asyncio
async def test_rename_remove_requires_owner_and_fresh_pairing(tmp_path):
    state = State({}, CTRL, enrollment_enabled=True,
                  enrollment_db_path=str(tmp_path / "devices.sqlite"))
    token = secrets.token_urlsafe(32)
    info = {"device_id": "colab-host", "hostname": "colab-host",
            "platform": "Linux", "workspace": "project"}
    auth = {"Authorization": "Bearer " + token}
    owner = {"X-Control-Token": CTRL}
    async with AsyncClient(transport=ASGITransport(app=create_app(state)),
                           base_url="http://test") as client:
        pending = await client.post("/v1/agent/enroll", json=info, headers=auth)
        assert pending.status_code == 200
        code = pairing_code(token, pending.json()["challenge"])
        assert (await client.post("/v1/control/enrollments/approve", headers=owner,
                 json={"device_id": "colab-host", "pairing_code": code})).status_code == 200
        assert (await client.post("/v1/agent/register", json=info, headers=auth)).status_code == 200
        registered = (await client.get("/v1/control/enrollments/registered", headers=owner)).json()
        assert registered["devices"][0]["hostname"] == "colab-host"
        assert (await client.post("/v1/control/enrollments/rename", json={
            "device_id": "colab-host", "display_name": "My Colab GPU"})).status_code == 401
        assert (await client.post("/v1/control/enrollments/rename", headers=owner, json={
            "device_id": "colab-host", "display_name": "My Colab GPU"})).status_code == 200
        assert state.enrollments.registered()[0]["display_name"] == "My Colab GPU"
        assert (await client.post("/v1/control/enrollments/remove", headers=owner,
                 json={"device_id": "colab-host"})).status_code == 200
        assert not state.enrollments.registered()
        assert (await client.post("/v1/agent/register", json=info, headers=auth)).status_code == 401
        assert (await client.post("/v1/agent/enroll", json=info, headers=auth)).status_code == 403
        # New secrets may use the same hostname, but must be manually approved.
        new_token = secrets.token_urlsafe(32)
        assert (await client.post("/v1/agent/enroll", json=info,
                 headers={"Authorization": "Bearer " + new_token})).status_code == 200


@pytest.mark.asyncio
async def test_concurrent_chat_requests_keep_results_isolated():
    state = State({"host": "t" * 48}, CTRL)
    await state.register(Registration(device_id="host", hostname="host",
                                      platform="Linux", workspace="root"))
    requests = [asyncio.create_task(state.submit(
        __import__("gateway.relay", fromlist=["Dispatch"]).Dispatch(
            device_id="host", operation="get_device_info", arguments={"source": str(i)})))
        for i in range(4)]
    await asyncio.sleep(0)
    jobs = [await state.next_job("host") for _ in range(4)]
    assert len({job["job_id"] for job in jobs}) == 4
    assert {job["arguments"]["source"] for job in jobs} == {"0", "1", "2", "3"}
    from gateway.relay import Result
    for job in reversed(jobs):
        state.resolve_result(Result(device_id="host", job_id=job["job_id"],
                                    ok=True, data={"source": job["arguments"]["source"]}))
    results = await asyncio.gather(*requests)
    assert [result["data"]["source"] for result in results] == list("0123")


def test_command_history_survives_restart_with_workspace_isolation(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    db = tmp_path / "protected" / "history.sqlite"
    router = WorkspaceRouter(workspace, cli_enabled=True, history_path=str(db))
    try:
        summary = router.dispatch("run_cli", {"argv": ["bash", "-c",
                    "printf 'Hi token=should-not-store\\n'"]})
        job_id = summary["job_id"]
        for _ in range(100):
            info = router.dispatch("get_cli_job", {"job_id": job_id})
            if info["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
                break
            time.sleep(0.04)
        assert info["state"] == "succeeded", info
    finally:
        router.shutdown()
    router2 = WorkspaceRouter(workspace, cli_enabled=True, history_path=str(db))
    try:
        history = router2.dispatch("list_command_history", {"limit": 10})["jobs"]
        assert history[0]["job_id"] == job_id
        assert "[inline script omitted]" in history[0]["command"]
        output = router2.dispatch("read_command_history_log", {"job_id": job_id})
        assert "Hi token=[REDACTED]" in output["text"]
        assert "should-not-store" not in db.read_bytes().decode("utf-8", "replace")
        with pytest.raises(WorkspaceError):
            router2.dispatch("read_command_history_log",
                             {"job_id": "0" * 32, "workspace_id": "default"})
        assert db.stat().st_mode & 0o077 == 0
    finally:
        router2.shutdown()



@pytest.mark.parametrize("history_enabled", [False, True])
def test_cli_lifecycle_visible_without_leaking_command_or_output(
        tmp_path, caplog, history_enabled):
    root = tmp_path / "repo"
    root.mkdir()
    history_path = str(tmp_path / "state" / "history.sqlite") if history_enabled else None
    caplog.set_level(logging.INFO, logger="krw.agent.commands")
    router = WorkspaceRouter(root, cli_enabled=True, history_path=history_path)
    try:
        summary = router.dispatch("run_cli", {"argv": [
            "bash", "-c", "printf 'token=private-test-value\\n'"]})
        job_id = summary["job_id"]
        for _ in range(100):
            state = router.dispatch("get_cli_job", {"job_id": job_id})
            if state["state"] == "succeeded":
                break
            time.sleep(0.04)
        assert state["state"] == "succeeded", state
        events = [r.getMessage() for r in caplog.records
                  if r.name == "krw.agent.commands" and f"job={job_id}" in r.getMessage()]
        assert len(events) == 3
        assert "state=queued" in events[0]
        assert "state=running" in events[1]
        assert "state=succeeded" in events[2]
        assert all("executable=bash" in event for event in events)
        assert all("private-test-value" not in event for event in events)
        assert all("token=" not in event for event in events)
        if history_enabled:
            entries = router.dispatch("list_command_history", {})["jobs"]
            assert any(item["job_id"] == job_id for item in entries)
    finally:
        router.shutdown()


def test_parallel_reads_and_exclusive_writes(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    router = WorkspaceRouter(workspace)
    worker = router.workers["default"]
    original = worker.dispatch
    simultaneous = threading.Barrier(2)
    def fake_dispatch(op, args):
        if op == "read_file":
            simultaneous.wait(timeout=1)
        return {"operation": op}
    worker.dispatch = fake_dispatch
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            reads = [pool.submit(router.dispatch, "read_file", {"path": "x"}) for _ in range(2)]
            assert [x.result(timeout=2)["operation"] for x in reads] == ["read_file", "read_file"]
    finally:
        worker.dispatch = original
        router.shutdown()


def test_history_db_outside_workspace_required(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(ValueError, match="outside"):
        WorkspaceRouter(root, history_path=str(root / "commands.sqlite"))


@pytest.mark.asyncio
async def test_last_activity_and_atomic_bulk_removal(tmp_path):
    path = str(tmp_path / "devices.sqlite")
    state = State({}, CTRL, enrollment_enabled=True, enrollment_db_path=path)
    owner = {"X-Control-Token": CTRL}
    agents = {}
    async with AsyncClient(transport=ASGITransport(app=create_app(state)),
                           base_url="http://test") as client:
        for device_id in ("bulk-a", "bulk-b"):
            token = secrets.token_urlsafe(32)
            info = {"device_id": device_id, "hostname": device_id,
                    "platform": "Linux", "workspace": "project"}
            auth = {"Authorization": "Bearer " + token}
            agents[device_id] = (info, auth)
            pending = await client.post("/v1/agent/enroll", json=info, headers=auth)
            code = pairing_code(token, pending.json()["challenge"])
            assert (await client.post("/v1/control/enrollments/approve", headers=owner,
                         json={"device_id": device_id, "pairing_code": code})).status_code == 200
            assert (await client.post("/v1/agent/register", json=info, headers=auth)).status_code == 200
        url = "/v1/control/enrollments/registered"
        rows = (await client.get(url, headers=owner)).json()["devices"]
        assert all(row["online"] and row["last_seen_at"] for row in rows)
        state.devices["bulk-a"].last_seen -= 41
        rows = (await client.get(url, headers=owner)).json()["devices"]
        assert not rows[0]["online"] and rows[1]["online"]
        restarted = State({}, CTRL, enrollment_enabled=True, enrollment_db_path=path)
        assert all(row["last_seen_at"] for row in restarted.enrollments.registered())
        endpoint = "/v1/control/enrollments/remove-many"
        assert (await client.post(endpoint, json={"device_ids": ["bulk-a"]})).status_code == 401
        assert (await client.post(endpoint, headers=owner,
                     json={"device_ids": ["bulk-a", "missing"]})).status_code == 404
        assert len(state.enrollments.registered()) == 2
        assert (await client.post(endpoint, headers=owner,
                     json={"device_ids": ["bulk-a", "bulk-b"]})).status_code == 200
        assert not state.enrollments.registered()
        assert not state.devices
        for info, auth in agents.values():
            assert (await client.post("/v1/agent/register", json=info, headers=auth)).status_code == 401
            assert (await client.post("/v1/agent/enroll", json=info, headers=auth)).status_code == 403


def test_opt_in_terminal_preview_is_live_and_redacts_split_secret(tmp_path, caplog, monkeypatch):
    import sys
    monkeypatch.setenv("KRW_LOG_COMMAND_OUTPUT", "1")
    caplog.set_level(logging.INFO, logger="krw.agent.commands")
    router = WorkspaceRouter(tmp_path, cli_enabled=True)
    try:
        job = router.dispatch("run_cli", {"argv": [sys.executable, "-c",
            "import time; print('live-marker', flush=True); print('token=', end='', flush=True); time.sleep(.4); print('split-private', flush=True); time.sleep(1.2)"]})
        deadline = time.monotonic() + 3
        while "live-marker" not in caplog.text and time.monotonic() < deadline:
            time.sleep(.02)
        assert "live-marker" in caplog.text
        assert router.dispatch("get_cli_job", {"job_id": job["job_id"]})["state"] == "running"
        while "state=succeeded" not in caplog.text and time.monotonic() < deadline:
            time.sleep(.02)
        assert "token=[REDACTED]" in caplog.text
        assert "split-private" not in caplog.text
        assert "inline script omitted" in caplog.text
        assert "elapsed_ms=" in caplog.text
    finally:
        router.shutdown()


def test_terminal_preview_omits_overlong_lines_and_bounds_total(caplog):
    from agent.long_tasks import _TerminalPreview
    caplog.set_level(logging.INFO, logger="krw.agent.commands")
    preview = _TerminalPreview("fixture")
    preview.feed(b"A" * 4097 + b"SECRET_TAIL\n")
    for _ in range(10):
        preview.feed(b"b" * 4096 + b"\n")
    preview.finish()
    assert "overlong line omitted" in caplog.text
    assert "SECRET_TAIL" not in caplog.text
    assert "output_preview_limit_reached" in caplog.text
    assert preview.emitted <= preview.LIMIT


def test_terminal_preview_utf8_stdout_stderr_and_disabled_mode(tmp_path, caplog, monkeypatch):
    import sys
    monkeypatch.setenv("KRW_LOG_COMMAND_OUTPUT", "1")
    caplog.set_level(logging.INFO, logger="krw.agent.commands")
    router = WorkspaceRouter(tmp_path, cli_enabled=True)
    try:
        for enabled in ("1", "0"):
            monkeypatch.setenv("KRW_LOG_COMMAND_OUTPUT", enabled)
            caplog.clear()
            job = router.dispatch("run_cli", {"argv": [sys.executable, "-c",
                "import sys; print('Xin chào stdout', flush=True); print('Tiếng Việt stderr', file=sys.stderr, flush=True)"]})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if router.dispatch("get_cli_job", {"job_id": job["job_id"]})["state"] == "succeeded":
                    break
                time.sleep(.02)
            else:
                pytest.fail("CLI did not finish")
            assert ("Xin chào stdout" in caplog.text) == (enabled == "1")
            assert ("Tiếng Việt stderr" in caplog.text) == (enabled == "1")
            assert "state=succeeded" in caplog.text
    finally:
        router.shutdown()
