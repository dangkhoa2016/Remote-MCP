"""Protected, bounded Agent-local command and output history.

Only jobs executed through Remote-MCP are recorded. History is not accessible
as a workspace file and never contains Agent credentials supplied in the env.
"""
from __future__ import annotations

import codecs
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import threading
import time

MAX_ENTRIES = 200
RETAIN_SECONDS = 30 * 86400
MAX_OUTPUT = 262_144
JOB_ID = re.compile(r"[0-9a-f]{32}\Z")
SENSITIVE = re.compile(
    r"(?i)(\b(?:access[_-]?token|token|api[_-]?key|password|secret|authorization|bearer)\b"
    r"\s*[:=]\s*)([^\s'\";,]+)"
)
BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}")


def decode_log_page(raw: bytes | bytearray, offset: int, max_bytes: int, *, complete: bool = True) -> tuple[str, int]:
    """Decode a bounded byte page without splitting a valid UTF-8 character.

    Callers advance using the returned byte offset. A partial live suffix is
    retained for the next poll; genuine malformed terminal bytes are replaced.
    """
    end = min(len(raw), offset + max_bytes)
    chunk = bytes(raw[offset:end])
    text, consumed = codecs.utf_8_decode(chunk, "replace", complete and end == len(raw))
    if chunk and not consumed and end < len(raw):
        raise ValueError("max_bytes too small for next UTF-8 character")
    return text, offset + consumed


def scrub(text: str) -> str:
    return BEARER.sub("Bearer [REDACTED]", SENSITIVE.sub(r"\1[REDACTED]", text))


def safe_argv(argv: list[str]) -> str:
    output = []
    conceal = False
    for index, arg in enumerate(argv):
        if conceal:
            output.append("[REDACTED]")
            conceal = False
        elif index and argv[index - 1] in ("-c", "--command", "-e"):
            # Arbitrary code can embed credentials with no predictable syntax.
            output.append("[inline script omitted]")
        elif arg.lower() in ("--token", "--password", "--secret", "--api-key",
                              "--access-token", "--authorization"):
            output.append(arg)
            conceal = True
        elif any(arg.lower().startswith(k + "=") for k in
                 ("--token", "--password", "--secret", "--api-key", "--access-token")):
            output.append(arg.split("=", 1)[0] + "=[REDACTED]")
        else:
            output.append(scrub(arg))
    return scrub(shlex.join(output))[:2048]


class CommandHistory:
    def __init__(self, path: str | Path):
        supplied = Path(path).expanduser()
        if supplied.is_symlink():
            raise ValueError("Command history database cannot be a symlink")
        self.path = supplied.resolve(strict=False)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.parent.chmod(0o700)
        if self.path.exists() and (self.path.is_symlink() or not self.path.is_file()):
            raise ValueError("Invalid command history database")
        self.lock = threading.RLock()
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS command_history (
                job_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL,
                task_id TEXT NOT NULL, command TEXT NOT NULL,
                state TEXT NOT NULL, created_at REAL NOT NULL,
                started_at REAL, finished_at REAL, exit_code INTEGER,
                output BLOB NOT NULL DEFAULT X'', output_limit_hit INTEGER NOT NULL DEFAULT 0
            )""")
        self.path.chmod(0o600)
        with self._connect() as db:
            db.execute("UPDATE command_history SET state='interrupted', "
                       "finished_at=? WHERE state IN ('running','queued')", (time.time(),))

    def _connect(self):
        connection = sqlite3.connect(str(self.path), timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def record(self, job) -> None:
        # Running snapshots can end in the middle of a UTF-8 character.
        # Defer that suffix until the next checkpoint rather than persisting a
        # replacement character that would change subsequent page offsets.
        raw = bytes(job.log[:MAX_OUTPUT])
        complete = job.state not in ("queued", "running") and len(job.log) <= MAX_OUTPUT
        text = scrub(codecs.utf_8_decode(raw, "replace", complete)[0])
        encoded = text.encode("utf-8")[:MAX_OUTPUT]
        # Redaction and replacement may expand the byte count. Keep the stored
        # output bounded and valid UTF-8 even at the storage limit.
        _, consumed = codecs.utf_8_decode(encoded, "strict", False)
        output = encoded[:consumed]
        with self.lock, self._connect() as db:
            db.execute("""INSERT INTO command_history
                (job_id,workspace_id,task_id,command,state,created_at,
                 started_at,finished_at,exit_code,output,output_limit_hit)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id) DO UPDATE SET
                    state=excluded.state,started_at=excluded.started_at,
                    finished_at=excluded.finished_at,exit_code=excluded.exit_code,
                    output=excluded.output,output_limit_hit=excluded.output_limit_hit""",
                (job.job_id, job.workspace_id, job.task_id, safe_argv(job.argv),
                 job.state, job.created_at, job.started_at, job.finished_at,
                 job.exit_code, output, int(job.output_limit_hit)))
            now = time.time()
            db.execute("DELETE FROM command_history WHERE finished_at IS NOT NULL AND finished_at < ?",
                       (now - RETAIN_SECONDS,))
            db.execute("""DELETE FROM command_history WHERE job_id IN (
                SELECT job_id FROM command_history WHERE finished_at IS NOT NULL
                ORDER BY finished_at DESC LIMIT -1 OFFSET ?)""", (MAX_ENTRIES,))

    def list(self, workspace_id: str, limit: int = 20) -> dict:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Invalid history limit")
        with self.lock, self._connect() as db:
            rows = db.execute("""SELECT job_id,workspace_id,task_id,command,state,
                created_at,started_at,finished_at,exit_code,length(output) AS log_bytes,
                output_limit_hit FROM command_history WHERE workspace_id=?
                ORDER BY created_at DESC, job_id DESC LIMIT ?""",
                (workspace_id, limit)).fetchall()
        return {"jobs": [dict(row) for row in rows]}

    def log(self, workspace_id: str, job_id: str, offset: int = 0,
            max_bytes: int = 4096) -> dict:
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            raise ValueError("Invalid job ID")
        if type(offset) is not int or offset < 0 or type(max_bytes) is not int or not 1 <= max_bytes <= 8192:
            raise ValueError("Invalid history pagination")
        with self.lock, self._connect() as db:
            row = db.execute("SELECT state,output,output_limit_hit FROM command_history "
                             "WHERE job_id=? AND workspace_id=?", (job_id, workspace_id)).fetchone()
        if row is None:
            raise ValueError("Command history not found in workspace")
        raw = bytes(row["output"])
        if offset > len(raw):
            raise ValueError("Offset exceeds output length")
        text, next_offset = decode_log_page(raw, offset, max_bytes)
        return {"job_id": job_id, "offset": offset,
                "next_offset": next_offset, "total_bytes": len(raw),
                "state": row["state"], "output_limit_hit": bool(row["output_limit_hit"]),
                "text": text}
