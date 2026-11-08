"""Enrollment cadence: low request volume while awaiting owner approval."""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import agent.agent as agent


def test_pairing_reuses_pending_enrollment_and_refreshes_periodically():
    pairing = agent.PairingRetry()
    token = "z" * 48
    assert pairing.needs_enrollment(0)
    response = {"challenge": "challenge-one", "expires_in": 600}
    code, changed = pairing.received(token, response, now=0)
    assert changed
    assert len(code) == 12
    assert not pairing.needs_enrollment(119)
    assert pairing.needs_enrollment(120)
    same, changed = pairing.received(token, response, now=120)
    assert same == code
    assert not changed
    assert not pairing.needs_enrollment(239)
    assert pairing.needs_enrollment(240)
    new_code, changed = pairing.received(
        token, {"challenge": "challenge-two", "expires_in": 13}, now=240)
    assert changed and new_code != code
    assert not pairing.needs_enrollment(252)
    assert pairing.needs_enrollment(253)


@pytest.mark.parametrize("expiry", [None, -1, 1.5, True, "120"])
def test_pairing_refuses_malformed_expiry(expiry):
    pairing = agent.PairingRetry()
    with pytest.raises(ValueError, match="expiry"):
        pairing.received("z" * 48, {"challenge": "x", "expires_in": expiry}, now=1)


def test_pending_pairing_only_enrolls_once_before_approval(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(agent, "STOP", False)
    monkeypatch.setenv("KRW_DEVICE_ID", "test-device")
    monkeypatch.setenv("KRW_AGENT_TOKEN", "a" * 48)
    monkeypatch.setenv("KRW_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("KRW_RELAY_URL", "https://gateway.example.test")
    monkeypatch.setenv("KRW_AUTO_ENROLL", "1")
    monkeypatch.setenv("KRW_AGENT_CONCURRENCY", "1")
    monkeypatch.setattr(agent.signal, "signal", lambda *args: None)

    class FakeRouter:
        def __init__(self):
            self.workers = {"default": SimpleNamespace(root=Path(tmp_path))}
            self.closed = False
        def shutdown(self):
            self.closed = True

    router = FakeRouter()
    monkeypatch.setattr(agent.WorkspaceRouter, "from_env", lambda root: router)
    calls = []
    wait_calls = []
    class FakeResponse:
        def __init__(self, status, data=None):
            self.status_code = status
            self.data = data or {}
        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("failed", request=httpx.Request("POST", "https://gateway.example.test"),
                                            response=httpx.Response(self.status_code))
        def json(self):
            return self.data

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def post(self, path, json=None):
            calls.append(path)
            if path == "/v1/agent/register":
                # Approval happens after the fourth scheduled check.
                return FakeResponse(401 if calls.count(path) <= 4 else 200)
            if path == "/v1/agent/enroll":
                return FakeResponse(200, {"challenge": "pending-secret", "expires_in": 600})
            if path == "/v1/agent/poll":
                agent.STOP = True
                return FakeResponse(200, {"job": None})
            pytest.fail("unexpected request: " + path)

    monkeypatch.setattr(agent.httpx, "Client", FakeClient)
    monkeypatch.setattr(logging.getLogger("httpx"), "level",
                        logging.getLogger("httpx").level)
    monkeypatch.setattr(agent, "wait_for_retry", lambda seconds: wait_calls.append(seconds))
    with caplog.at_level(logging.WARNING, logger="krw.agent"):
        agent.run()
    assert calls.count("/v1/agent/register") == 5
    assert calls.count("/v1/agent/enroll") == 1
    assert calls.count("/v1/agent/poll") == 1
    assert wait_calls == [agent.PAIRING_CHECK_SECONDS] * 4
    assert caplog.text.count("PENDING PAIRING:") == 1
    assert router.closed
    assert logging.getLogger("httpx").level == logging.WARNING
