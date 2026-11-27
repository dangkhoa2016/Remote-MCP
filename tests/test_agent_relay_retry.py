"""Regression coverage for enrollment failures, recovery and safe diagnostics."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import logging
from pathlib import Path
from types import SimpleNamespace
import threading

import httpx
import pytest

import agent.agent as agent


def error(status, detail=None, headers=None):
    req = httpx.Request("POST", "https://example.test/v1/agent/enroll?secret=QUERY_SECRET")
    response = httpx.Response(status, json={"detail": detail}, headers=headers, request=req)
    return httpx.HTTPStatusError("EXCEPTION_SECRET", request=req, response=response)


@pytest.mark.parametrize("status,detail,reason", [
    (403, "Removed credentials cannot re-enroll", "removed_credentials"),
    (403, "Device enrollment disabled", "enrollment_disabled"),
    (403, "BODY_SECRET", "forbidden"),
    (409, "Device identity already assigned", "identity_conflict"),
    (409, "Device enrollment already pending", "pending_conflict"),
    (429, "Too many pending enrollments", "pending_capacity"),
    (503, "BODY_SECRET", "relay_unavailable"),
])
def test_safe_diagnostics(status, detail, reason, caplog):
    with caplog.at_level(logging.WARNING):
        agent.log_relay_error(error(status, detail), "/v1/agent/enroll", 20)
    assert f"method=POST path=/v1/agent/enroll status={status} reason={reason} retry_in=20s" in caplog.text
    for secret in ("BODY_SECRET", "EXCEPTION_SECRET", "QUERY_SECRET", "https://"):
        assert secret not in caplog.text


def test_html_response_is_not_logged(caplog):
    req = httpx.Request("POST", "https://example.test/v1/agent/poll")
    exc = httpx.HTTPStatusError("SECRET", request=req, response=httpx.Response(502, text="SECRET_HTML"))
    agent.log_relay_error(exc, "/v1/agent/poll", 5)
    assert "status=502 reason=relay_unavailable" in caplog.text
    assert "SECRET" not in caplog.text


@pytest.mark.parametrize("header,expected", [("90",90), ("999999999",300), ("nonsense",10), ("0",10), ("-1",10)])
def test_retry_after(header, expected):
    assert agent.retry_delay(error(429, headers={"Retry-After": header}), 2) == expected


def test_retry_after_http_date():
    when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90), usegmt=True)
    assert 88 <= agent.retry_delay(error(429, headers={"Retry-After": when}), 1) <= 91


@pytest.mark.parametrize("payload", [None, [], {}, {"challenge": ""}, {"challenge": 12}, {"challenge": "é"}, {"challenge": "x", "expires_in": True}])
def test_malformed_pairing_payload(payload):
    with pytest.raises(ValueError):
        agent.PairingRetry().received("a" * 48, payload, now=0)


def run_fixture(monkeypatch, tmp_path, handler, *, stop_after=20):
    now = [0.0]
    calls = []
    waits = []
    router = SimpleNamespace(workers={"default": SimpleNamespace(root=Path(tmp_path))},
                             shutdown=lambda: None, dispatch=lambda *args: {"ok": True})
    monkeypatch.setattr(agent.WorkspaceRouter, "from_env", lambda root: router)
    monkeypatch.setattr(agent, "STOP", False)
    for key,value in {"KRW_DEVICE_ID": "fixture-device", "KRW_AGENT_TOKEN": "a"*48,
                      "KRW_WORKSPACE_ROOT": str(tmp_path), "KRW_RELAY_URL": "https://gateway.example.test",
                      "KRW_AUTO_ENROLL": "1", "KRW_AGENT_CONCURRENCY": "1"}.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(agent.signal, "signal", lambda *args: None)
    monkeypatch.setattr(agent, "time", SimpleNamespace(monotonic=lambda: now[0]))
    def wait(seconds):
        waits.append(seconds)
        now[0] += seconds
        if len(waits) >= stop_after:
            agent.STOP = True
    monkeypatch.setattr(agent,"wait_for_retry",wait)
    def transport(request):
        path = request.url.path
        calls.append((now[0],path))
        assert len(calls) < 100
        return handler(path, calls, router)
    original = httpx.Client
    monkeypatch.setattr(agent.httpx,"Client",lambda **kw: original(**kw,transport=httpx.MockTransport(transport)))
    agent.run()
    return calls,waits


def count(calls,path):
    return sum(p == path for _,p in calls)


@pytest.mark.parametrize("status,detail", [(409,"Device identity already assigned"),(403,"Removed credentials cannot re-enroll"),(403,"Device enrollment disabled"),(503,"arbitrary private response"),(429,"Too many pending enrollments")])
def test_refresh_failure_and_registration_recheck(monkeypatch,tmp_path,caplog,status,detail):
    def handler(path,calls,router):
        enrolls = count(calls,"/v1/agent/enroll")
        if path.endswith("register"):
            # Simulate the owner approving between register and enroll on 409.
            return httpx.Response(200 if status == 409 and enrolls >= 2 else 401)
        if path.endswith("enroll"):
            if enrolls == 1:
                return httpx.Response(200,json={"challenge":"initial","expires_in":600})
            return httpx.Response(status,json={"detail":detail},headers={"Retry-After":"90"} if status==429 else {})
        assert path.endswith("poll")
        agent.STOP=True
        return httpx.Response(200,json={"job":None})
    calls,waits=run_fixture(monkeypatch,tmp_path,handler,stop_after=16)
    enroll_times=[t for t,p in calls if p.endswith("enroll")]
    assert enroll_times[:2] == [0,120]
    assert f"path=/v1/agent/enroll status={status}" in caplog.text
    if status == 409:
        assert enroll_times == [0,120]
        assert (125,"/v1/agent/poll") in calls
    elif status == 403 and detail.startswith("Removed"):
        assert enroll_times == [0,120]
        assert "Automatic enrollment blocked" in caplog.text
    elif status == 403:
        assert len(enroll_times) > 2 and enroll_times[2] >= 240
    elif status == 429:
        assert len(enroll_times) > 2 and enroll_times[2] >= 210
    else:
        assert len(enroll_times) > 2 and enroll_times[2] >= 140
    assert "arbitrary private response" not in caplog.text


def test_transient_timeout_then_recovery(monkeypatch,tmp_path,caplog):
    def handler(path,calls,router):
        if path.endswith("register"):
            return httpx.Response(200 if count(calls,"/v1/agent/enroll") >= 2 else 401)
        if path.endswith("enroll"):
            if count(calls,path)==1:
                raise httpx.ReadTimeout("PRIVATE_EXCEPTION")
            return httpx.Response(200,json={"challenge":"pending","expires_in":600})
        agent.STOP=True
        return httpx.Response(200,json={"job":None})
    calls,waits=run_fixture(monkeypatch,tmp_path,handler)
    assert count(calls,"/v1/agent/enroll")==2
    assert count(calls,"/v1/agent/poll")==1
    assert "reason=timeout" in caplog.text
    assert "PRIVATE_EXCEPTION" not in caplog.text


def test_result_delivery_is_not_reexecuted(caplog):
    dispatched=[]
    delivered=[]
    worker=SimpleNamespace(dispatch=lambda *args: dispatched.append(args) or {"ok":True})
    def transport(request):
        delivered.append(request.url.path)
        return httpx.Response(503,text="PRIVATE_BODY")
    slots=threading.BoundedSemaphore(1)
    assert slots.acquire()
    with httpx.Client(base_url="https://example.test",transport=httpx.MockTransport(transport)) as client:
        agent.complete_job(client,worker,{"job_id":"fixture","operation":"git_status"},"fixture-device",slots)
    assert len(dispatched)==len(delivered)==1
    assert slots.acquire(blocking=False)
    assert "path=/v1/agent/result status=503" in caplog.text
    assert "retry_in=none" in caplog.text
    assert "PRIVATE_BODY" not in caplog.text


def test_pending_normal_register_cadence(monkeypatch,tmp_path,caplog):
    def handler(path,calls,router):
        if path.endswith("register"):
            return httpx.Response(200 if count(calls,path)==8 else 401)
        if path.endswith("enroll"):
            return httpx.Response(200,json={"challenge":"same-challenge","expires_in":600})
        agent.STOP=True
        return httpx.Response(200,json={"job":None})
    calls,waits=run_fixture(monkeypatch,tmp_path,handler)
    assert [t for t,p in calls if p.endswith("register")] == list(range(0,141,20))
    assert [t for t,p in calls if p.endswith("enroll")] == [0,120]
    assert caplog.text.count("PENDING PAIRING:")==1
    assert "relay error" not in caplog.text


def test_persistent_conflict_enrollment_is_bounded(monkeypatch,tmp_path,caplog):
    def handler(path,calls,router):
        if path.endswith("register"):
            return httpx.Response(401)
        assert path.endswith("enroll")
        return httpx.Response(409,json={"detail":"Device identity already assigned"})
    calls,waits=run_fixture(monkeypatch,tmp_path,handler,stop_after=24)
    enroll_times=[t for t,p in calls if p.endswith("enroll")]
    assert len(enroll_times) >= 3
    assert all(b-a>=120 for a,b in zip(enroll_times,enroll_times[1:]))
    assert count(calls,"/v1/agent/register") > len(enroll_times)


def test_server_error_then_recovery(monkeypatch,tmp_path,caplog):
    def handler(path,calls,router):
        if path.endswith("register"):
            return httpx.Response(200 if count(calls,"/v1/agent/enroll")>=2 else 401)
        if path.endswith("enroll"):
            if count(calls,path)==1:
                return httpx.Response(503,text="PRIVATE_PROXY_BODY")
            return httpx.Response(200,json={"challenge":"pending","expires_in":600})
        agent.STOP=True
        return httpx.Response(200,json={"job":None})
    calls,waits=run_fixture(monkeypatch,tmp_path,handler)
    assert count(calls,"/v1/agent/enroll")==2
    assert count(calls,"/v1/agent/poll")==1
    assert "status=503 reason=relay_unavailable" in caplog.text
    assert "PRIVATE_PROXY_BODY" not in caplog.text


@pytest.mark.parametrize("payload", [None, {}, {"job": False}, {"job": []},
    {"job": {}}, {"job": {"job_id": "secret\n", "operation": "git_status"}},
    {"job": {"job_id": "a"*32, "operation": "git_status", "arguments": []}},
    {"job": {"job_id": "a"*32, "operation": "unsafe\noperation"}}])
def test_invalid_nested_poll_payload(payload):
    with pytest.raises(ValueError):
        agent.validate_poll_job(payload)


@pytest.mark.parametrize("concurrency", [1, 4])
def test_saturated_slots_keep_heartbeat(monkeypatch, tmp_path, concurrency):
    import json
    import time
    release = threading.Event()
    heartbeat_count = []
    executions = []
    delivered = []
    lock = threading.Lock()
    jobs = [{"job_id": f"{i:032x}", "operation": "git_status", "arguments": {}}
            for i in range(concurrency)]
    expected_ids = {job["job_id"] for job in jobs}
    def dispatch(*args):
        with lock:
            executions.append(args)
        assert release.wait(5), "No busy heartbeat arrived"
        return {"ok": True}
    router = SimpleNamespace(workers={"default": SimpleNamespace(root=tmp_path)},
                             shutdown=lambda: None, dispatch=dispatch)
    monkeypatch.setattr(agent.WorkspaceRouter, "from_env", lambda root: router)
    monkeypatch.setattr(agent, "STOP", False)
    monkeypatch.setattr(agent, "SLOT_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(agent.signal, "signal", lambda *args: None)
    for key, value in {"KRW_DEVICE_ID": "fixture-device", "KRW_AGENT_TOKEN": "a"*48,
                       "KRW_WORKSPACE_ROOT": str(tmp_path), "KRW_RELAY_URL": "https://gateway.example.test",
                       "KRW_AUTO_ENROLL": "0", "KRW_AGENT_CONCURRENCY": str(concurrency)}.items():
        monkeypatch.setenv(key, value)
    def transport(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/register"):
            return httpx.Response(200)
        if request.url.path.endswith("/result"):
            with lock:
                delivered.append(body["job_id"])
                if set(delivered) == expected_ids:
                    agent.STOP = True
            return httpx.Response(200)
        if body.get("accept_job") is False:
            heartbeat_count.append(1)
            release.set()
            return httpx.Response(200, json={"job": None})
        if jobs:
            return httpx.Response(200, json={"job": jobs.pop(0)})
        time.sleep(0.01)
        return httpx.Response(200, json={"job": None})
    original = httpx.Client
    monkeypatch.setattr(agent.httpx, "Client", lambda **kw: original(**kw, transport=httpx.MockTransport(transport)))
    watchdog = threading.Timer(6, lambda: setattr(agent, "STOP", True))
    watchdog.start()
    try:
        agent.run()
    finally:
        release.set()
        watchdog.cancel()
    assert heartbeat_count
    assert len(executions) == concurrency
    assert len(delivered) == concurrency and set(delivered) == expected_ids
