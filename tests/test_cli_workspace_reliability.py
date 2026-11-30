"""Workspace and CLI reliability regressions, without live credentials."""
from __future__ import annotations

import json
import os
import pwd
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from agent.cli_policy import shell_script_limit, validate_cli_argv, validate_shell_script
from agent.long_tasks import LongTaskManager
from agent.worker import Worker, WorkspaceError
from gateway.relay import Dispatch, State


def test_inline_shell_utf8_boundaries(monkeypatch):
    monkeypatch.delenv("KRW_MAX_SHELL_SCRIPT_BYTES", raising=False)
    assert shell_script_limit() == 65536
    script = "# " + "é" * 32767
    validate_shell_script(script)
    assert validate_cli_argv(["bash", "-c", script])[-1] == script
    with pytest.raises(ValueError, match=r"ShellScriptTooLarge: 65538 UTF-8 bytes; maximum 65536"):
        validate_shell_script(script + "é")
    for bad in ("", " \n", "true\x00", "\ud800"):
        with pytest.raises(ValueError, match="Invalid shell script"):
            validate_shell_script(bad)
    with pytest.raises(ValueError, match="Invalid CLI argv"):
        validate_cli_argv(["python", "-c", "x" * 4097])
    monkeypatch.setenv("KRW_MAX_SHELL_SCRIPT_BYTES", "4096")
    with pytest.raises(ValueError, match="maximum 4096"):
        validate_shell_script("#" * 4097)
    monkeypatch.setenv("KRW_MAX_SHELL_SCRIPT_BYTES", "65537")
    with pytest.raises(ValueError, match="must be"):
        shell_script_limit()


@pytest.mark.asyncio
async def test_relay_checks_shell_size_before_dispatch(monkeypatch):
    monkeypatch.delenv("KRW_MAX_SHELL_SCRIPT_BYTES", raising=False)
    state = State({"test-agent": "a" * 48}, "b" * 48, cli_enabled=True)
    for script, expected in (("#" * 65537, 400), ("#" * 65536, 503)):
        with pytest.raises(HTTPException) as error:
            await state.submit(Dispatch(device_id="test-agent", operation="run_cli",
                                       arguments={"argv": ["bash", "-c", script]}))
        assert error.value.status_code == expected


def wait_cli(worker, job_id):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = worker.get_cli_job({"job_id": job_id})
        if result["state"] not in ("queued", "running"):
            assert result["exit_code"] == 0, result
            return worker.read_cli_log({"job_id": job_id})["text"]
        time.sleep(0.03)
    pytest.fail("job did not finish")


@pytest.mark.parametrize("size", [4096, 4097, 65536])
def test_actual_large_bash_job(tmp_path, monkeypatch, size):
    monkeypatch.delenv("KRW_MAX_SHELL_SCRIPT_BYTES", raising=False)
    prefix = "printf 'large-script-ok\\n'\n#"
    script = prefix + "x" * (size - len(prefix))
    worker = Worker(tmp_path, cli_enabled=True)
    try:
        result = worker.run_cli({"argv": ["bash", "-c", script]})
        assert wait_cli(worker, result["job_id"]) == "large-script-ok\n"
    finally:
        worker.long_task_manager.shutdown()


@pytest.mark.parametrize("mode", ["isolated", "host"])
def test_home_policy_actual_child(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("KRW_CLI_HOME_MODE", mode)
    monkeypatch.setenv("KRW_AGENT_TOKEN", "synthetic-agent-value")
    monkeypatch.setenv("GH_TOKEN", "synthetic-github-value")
    monkeypatch.setenv("HOME", "/untrusted-environment-home")
    worker = Worker(tmp_path, cli_enabled=True)
    try:
        result = worker.run_cli({"argv": ["bash", "-c",
            'printf "%s\\n" "$HOME"; test -z "${KRW_AGENT_TOKEN+x}" && test -z "${GH_TOKEN+x}"']})
        actual = wait_cli(worker, result["job_id"]).strip()
        if mode == "host":
            assert actual == pwd.getpwuid(os.geteuid()).pw_dir
        else:
            assert Path(actual).name.startswith("krw-long-task-")
        assert actual != "/untrusted-environment-home"
        assert LongTaskManager._environment(str(tmp_path), cli=False)["HOME"] == str(tmp_path)
        info = worker.get_device_info({})
        assert info["cli_home_mode"] == mode
    finally:
        worker.long_task_manager.shutdown()


def test_invalid_home_mode_rejected_before_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("KRW_CLI_HOME_MODE", "invalid")
    worker = Worker(tmp_path, cli_enabled=True)
    with pytest.raises(WorkspaceError, match="must be isolated or host"):
        worker.run_cli({"argv": ["bash", "-c", "true"]})


def test_path_diagnostics_preserve_owner_approval(tmp_path, monkeypatch):
    name = "test_secret_hardening.py"
    (tmp_path / name).write_text("# synthetic source\n")
    (tmp_path / ".env").write_text("synthetic")
    (tmp_path / "alias.py").symlink_to(name)
    w = Worker(tmp_path, write_enabled=True)
    with pytest.raises(WorkspaceError, match="exact owner approval"):
        w.read_file({"path": name})
    with pytest.raises(WorkspaceError, match="exact owner approval"):
        w.edit_file({"path": name, "old_string": "synthetic", "new_string": "changed"})
    for path, reason in ((".env", "protected name"), ("../x.py", "parent traversal"),
                         (str(tmp_path / name), "relative paths"), ("alias.py", "Symlink")):
        with pytest.raises(WorkspaceError, match=reason):
            w.path(path)
    monkeypatch.setenv("KRW_APPROVED_SOURCE_PATHS_JSON", json.dumps({str(tmp_path): [name]}))
    approved = Worker(tmp_path, write_enabled=True)
    assert approved.read_file({"path": name})["content"] == "# synthetic source\n"
    with pytest.raises(WorkspaceError, match="protected name"):
        approved.path(".env")


def test_review_candidates_does_not_approve_or_read_files(tmp_path, monkeypatch):
    import subprocess
    from scripts.review_workspace_source_paths import candidates

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in ("token_service.py", "ordinary.py", ".env", "credentials.json"):
        (repo / name).write_text("# synthetic fixture\n")
    (repo / "secret_alias.py").symlink_to("ordinary.py")
    (repo / "password_untracked.py").write_text("# not tracked\n")
    subprocess.run(["git", "-C", str(repo), "add", "--", "token_service.py",
                    "ordinary.py", ".env", "credentials.json", "secret_alias.py"], check=True)
    monkeypatch.delenv("KRW_APPROVED_SOURCE_PATHS_JSON", raising=False)
    assert candidates(tmp_path, repo) == ["repo/token_service.py"]
    assert os.getenv("KRW_APPROVED_SOURCE_PATHS_JSON") is None
    with pytest.raises(WorkspaceError, match="exact owner approval"):
        Worker(tmp_path).path("repo/token_service.py")
    with pytest.raises(ValueError, match="inside"):
        candidates(repo, tmp_path)
