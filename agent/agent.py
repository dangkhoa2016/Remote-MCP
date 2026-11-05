"""Outbound-only Agent: uses HTTPS polls; no inbound SSH or listener."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import threading
import os
import platform
import re
import subprocess
import signal
import time
from pathlib import Path

import httpx

from agent.worker import WorkspaceError
from agent.command_history import scrub
from agent.workspace_routes import WorkspaceRouter
import base64
import hmac

LOG = logging.getLogger("krw.agent")
STOP = False

# Registration while awaiting owner approval is a short, low-frequency check,
# not the regular 8-second job long-poll.
PAIRING_CHECK_SECONDS = 20
PAIRING_REFRESH_SECONDS = 120
ERROR_RETRY_MAX_SECONDS = 60
RATE_LIMIT_MAX_SECONDS = 300
SLOT_WAIT_SECONDS = 4

# Only fixed labels are allowed in diagnostics; no exception messages, URLs,
# response bodies, or arbitrary detail strings are emitted.
_ENROLLMENT_REASONS = {
    (403, "Removed credentials cannot re-enroll"): "removed_credentials",
    (403, "Device enrollment disabled"): "enrollment_disabled",
    (409, "Device identity already assigned"): "identity_conflict",
    (409, "Device enrollment already pending"): "pending_conflict",
    (429, "Too many pending enrollments"): "pending_capacity",
}
_AGENT_PATHS = {"/v1/agent/" + name for name in ("register", "enroll", "poll", "result")}


def relay_error(exc: Exception, path: str) -> tuple[int | None, str]:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if path == "/v1/agent/enroll":
            try:
                payload = exc.response.json()
                detail = payload.get("detail") if isinstance(payload, dict) else None
                if isinstance(detail, str):
                    reason = _ENROLLMENT_REASONS.get((status, detail))
                    if reason:
                        return status, reason
            except (ValueError, UnicodeError):
                pass
        reason = {400: "bad_request", 401: "unauthorized", 403: "forbidden",
                  409: "conflict", 429: "rate_limited"}.get(status)
        return status, reason or ("relay_unavailable" if 500 <= status < 600 else "http_error")
    if isinstance(exc, httpx.TimeoutException):
        return None, "timeout"
    if isinstance(exc, httpx.NetworkError):
        return None, "network_error"
    if isinstance(exc, httpx.ProtocolError):
        return None, "protocol_error"
    return None, "transport_error" if isinstance(exc, httpx.HTTPError) else "invalid_payload"


def retry_delay(exc: Exception, attempts: int) -> int:
    delay = min(ERROR_RETRY_MAX_SECONDS, 5 * (2 ** min(attempts - 1, 4)))
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        value = exc.response.headers.get("Retry-After", "")
        # Retry-After may be delta-seconds or an HTTP date. Never trust an
        # unbounded value or let an invalid header abort the Agent.
        if re.fullmatch(r"[0-9]{1,9}", value):
            delay = max(delay, min(RATE_LIMIT_MAX_SECONDS, int(value)))
        elif len(value) <= 128:
            try:
                when = parsedate_to_datetime(value)
                if when.tzinfo is not None:
                    remaining = int((when - datetime.now(timezone.utc)).total_seconds()) + 1
                    delay = max(delay, min(RATE_LIMIT_MAX_SECONDS, remaining))
            except (ValueError, TypeError, OverflowError):
                pass
    return delay


def log_relay_error(exc: Exception, path: str, delay: int | None) -> None:
    status, reason = relay_error(exc, path)
    LOG.warning("relay error: method=POST path=%s status=%s reason=%s retry_in=%s",
                path if path in _AGENT_PATHS else "unknown",
                status if status is not None else "none", reason,
                f"{delay}s" if delay is not None else "none")


class PairingRetry:
    """Reuse the same pending enrollment until its periodic refresh deadline."""

    def __init__(self) -> None:
        self.next_enroll_at = 0.0
        self.last_code = ""
        self.blocked = False

    def needs_enrollment(self, now: float) -> bool:
        return not self.blocked and now >= self.next_enroll_at

    def failed(self, now: float, status: int | None, reason: str, delay: int) -> None:
        if reason == "removed_credentials":
            self.blocked = True
        # Keep checking registration (approval may race with enroll), but
        # don't submit another enrollment on each registration probe.
        interval = PAIRING_REFRESH_SECONDS if status in (403, 409) else PAIRING_CHECK_SECONDS
        self.next_enroll_at = now + max(delay, interval)

    def received(self, token: str, response: dict, now: float) -> tuple[str, bool]:
        if not isinstance(response, dict):
            raise ValueError("Invalid enrollment payload")
        challenge = response.get("challenge")
        if not isinstance(challenge, str) or not challenge or not challenge.isascii():
            raise ValueError("Invalid enrollment challenge")
        code = verification_code(token, challenge)
        expires_in = response.get("expires_in")
        if type(expires_in) is not int or expires_in < 0:
            raise ValueError("Invalid enrollment expiry")
        # Re-enrollment is not necessary on every registration probe.
        # A periodic refresh still recovers from expired/restarted Gateway state.
        self.next_enroll_at = now + max(1, min(PAIRING_REFRESH_SECONDS, expires_in))
        changed = code != self.last_code
        self.last_code = code
        return code, changed


def wait_for_retry(seconds: float) -> None:
    """Allow Ctrl+C / SIGTERM to stop promptly while in a long backoff."""
    until = time.monotonic() + seconds
    while not STOP:
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1, remaining))


def verification_code(token: str, challenge: str) -> str:
    raw = hmac.digest(token.encode("utf-8"), challenge.encode("ascii"), "sha256")
    return base64.b32encode(raw[:8]).decode("ascii").rstrip("=")[:12]


def stop(*_):
    global STOP
    STOP = True


def validate_poll_job(payload: object) -> dict | None:
    if not isinstance(payload, dict) or "job" not in payload:
        raise ValueError("Invalid poll payload")
    job = payload["job"]
    if job is None:
        return None
    if (not isinstance(job, dict) or not isinstance(job.get("job_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", job["job_id"])
            or not isinstance(job.get("operation"), str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", job["operation"])
            or not isinstance(job.get("arguments", {}), dict)):
        raise ValueError("Invalid poll job")
    return job


def execute_job(worker: WorkspaceRouter, job: dict, device_id: str) -> dict:
    """Each request carries an opaque job ID, regardless of ChatGPT session."""
    operation = job["operation"]
    LOG.info("request job=%s operation=%s", job["job_id"], operation)
    try:
        data = worker.dispatch(operation, job.get("arguments", {}))
        if os.getenv("KRW_LOG_COMMAND_OUTPUT", "0") == "1" and operation in {"execute_command", "run_task", "git_fetch", "git_pull", "git_push", "git_status"}:
            for key in ("stdout", "stderr", "output"):
                if isinstance(data.get(key), str):
                    LOG.info("terminal job=%s operation=%s %s=%r", job["job_id"], operation, key, scrub(data[key])[:16384])
        LOG.info("request job=%s operation=%s completed", job["job_id"], operation)
        return {"device_id": device_id, "job_id": job["job_id"], "ok": True, "data": data}
    except (OSError, ValueError, WorkspaceError, subprocess.SubprocessError) as exc:
        return {"device_id": device_id, "job_id": job["job_id"], "ok": False,
                "data": {}, "error": type(exc).__name__ + ": " + str(exc)[:256]}


def complete_job(client: httpx.Client, worker: WorkspaceRouter, job: dict,
                 device_id: str, slots: threading.BoundedSemaphore) -> None:
    try:
        result = execute_job(worker, job, device_id)
        response = client.post("/v1/agent/result", json=result)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        # Do not retry side-effecting operations on transport errors.
        log_relay_error(exc, "/v1/agent/result", None)
    finally:
        slots.release()


def run() -> None:
    device_id = os.getenv("KRW_DEVICE_ID", "")
    token = os.getenv("KRW_AGENT_TOKEN", "")
    url = os.getenv("KRW_RELAY_URL", "http://127.0.0.1:8766").rstrip("/")
    root = os.getenv("KRW_WORKSPACE_ROOT", "")
    auto_enroll = os.getenv("KRW_AUTO_ENROLL", "0") == "1"
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", device_id):
        raise SystemExit("Set a valid KRW_DEVICE_ID")
    if len(token) < 32 or not root:
        raise SystemExit("Set KRW_AGENT_TOKEN (>=32 chars) and KRW_WORKSPACE_ROOT")
    if not (url.startswith("https://") or url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:")):
        raise SystemExit("Remote KRW_RELAY_URL requires HTTPS")
    worker = WorkspaceRouter.from_env(Path(root))
    try:
        concurrency = int(os.getenv("KRW_AGENT_CONCURRENCY", "1"))
    except ValueError as exc:
        raise SystemExit("KRW_AGENT_CONCURRENCY must be 1-4") from exc
    if not 1 <= concurrency <= 4:
        raise SystemExit("KRW_AGENT_CONCURRENCY must be 1-4")
    slots = threading.BoundedSemaphore(concurrency)
    headers = {"Authorization": f"Bearer {token}"}
    info = {"device_id": device_id, "hostname": platform.node()[:128] or "unknown",
            "platform": platform.system()[:128], "workspace": worker.workers["default"].root.name[:128]}
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx logs every healthy long-poll/401 probe at INFO; only show warnings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        with httpx.Client(base_url=url, headers=headers, timeout=15, follow_redirects=False, trust_env=False) as client, \
                ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="krw-requests") as executor:
            registered = False
            pairing = PairingRetry()
            error_retries = 0
            while not STOP:
                path = "/v1/agent/register"
                try:
                    if not registered:
                        response = client.post(path, json=info)
                        if response.status_code == 401 and auto_enroll:
                            if pairing.needs_enrollment(time.monotonic()):
                                path = "/v1/agent/enroll"
                                enrollment = client.post(path, json=info)
                                enrollment.raise_for_status()
                                code, changed = pairing.received(
                                    token, enrollment.json(), time.monotonic())
                                if changed:
                                    LOG.warning("PENDING PAIRING: device=%s verification_code=%s "
                                                "(verify directly on the device console)", device_id, code)
                                error_retries = 0
                            wait_for_retry(ERROR_RETRY_MAX_SECONDS if pairing.blocked else PAIRING_CHECK_SECONDS)
                            continue
                        response.raise_for_status()
                        registered = True
                        pairing = PairingRetry()
                        LOG.info("registered device=%s", device_id)
                    path = "/v1/agent/poll"
                    acquired = False
                    try:
                        # Even concurrency=1 must keep polling while its sole
                        # execution slot is busy. A separate executor preserves
                        # sequential execution without blocking heartbeat.
                        acquired = slots.acquire(timeout=SLOT_WAIT_SECONDS)
                        if not acquired:
                            heartbeat = client.post("/v1/agent/poll", json={
                                "device_id": device_id, "accept_job": False})
                            heartbeat.raise_for_status()
                            if validate_poll_job(heartbeat.json()) is not None:
                                raise ValueError("Unexpected heartbeat job")
                            error_retries = 0
                            continue
                        response = client.post("/v1/agent/poll", json={"device_id": device_id})
                        response.raise_for_status()
                        job = validate_poll_job(response.json())
                        error_retries = 0
                        if job is None:
                            continue
                        executor.submit(complete_job, client, worker, job, device_id, slots)
                        acquired = False  # Worker releases the slot, even on error.
                    finally:
                        if acquired:
                            slots.release()
                except (httpx.HTTPError, ValueError) as exc:
                    registered = False
                    error_retries += 1
                    delay = retry_delay(exc, error_retries)
                    if path == "/v1/agent/enroll":
                        status, reason = relay_error(exc, path)
                        if status == 403:
                            delay = max(delay, ERROR_RETRY_MAX_SECONDS)
                        pairing.failed(time.monotonic(), status, reason, delay)
                        if pairing.blocked:
                            LOG.warning("Automatic enrollment blocked for removed credentials; contact the owner.")
                    log_relay_error(exc, path, delay)
                    wait_for_retry(delay)

    finally:
        worker.shutdown()


if __name__ == "__main__":
    run()
