"""path safety regressions for symlink bypasses and legacy ingress port conflict."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest
from agent.worker import Worker, WorkspaceError


def test_internal_symlink_to_hidden_file_is_denied(tmp_path):
    (tmp_path / '.env.dev').write_text('DO-NOT-READ', encoding='utf-8')
    (tmp_path / 'alias.txt').symlink_to('.env.dev')
    w = Worker(tmp_path)
    with pytest.raises(WorkspaceError):
        w.read_file({'path': 'alias.txt'})
    assert 'alias.txt' not in [e['name'] for e in w.list_directory({'path': '.'})['entries']]


def test_internal_symlink_to_regular_file_is_denied(tmp_path):
    (tmp_path / 'normal.txt').write_text('regular', encoding='utf-8')
    (tmp_path / 'alias.txt').symlink_to('normal.txt')
    with pytest.raises(WorkspaceError):
        Worker(tmp_path).read_file({'path': 'alias.txt'})


def test_intermediate_symlink_is_denied(tmp_path):
    directory = tmp_path / 'real'
    directory.mkdir()
    (directory / 'ok.txt').write_text('safe', encoding='utf-8')
    (tmp_path / 'aliasdir').symlink_to('real', target_is_directory=True)
    w = Worker(tmp_path)
    with pytest.raises(WorkspaceError):
        w.read_file({'path': 'aliasdir/ok.txt'})
    with pytest.raises(WorkspaceError):
        w.list_directory({'path': 'aliasdir'})


def test_normal_nested_reads_and_lists_still_work(tmp_path):
    directory = tmp_path / 'docs'
    directory.mkdir()
    (directory / 'hello.txt').write_text('Xin chào', encoding='utf-8')
    w = Worker(tmp_path)
    assert w.read_file({'path': 'docs/hello.txt', 'max_bytes': 64})['content'] == 'Xin chào'
    assert 'hello.txt' in [e['name'] for e in w.list_directory({'path': 'docs'})['entries']]


@pytest.mark.parametrize('script', ['agent_quick_tunnel.sh', 'run_ingress.sh'])
def test_legacy_public_ingress_scripts_fail_closed(script):
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(['bash', str(project / 'scripts' / script)],
                            cwd=project, env={'PATH': '/usr/bin:/bin'},
                            capture_output=True, text=True, timeout=3, check=False)
    assert result.returncode == 2
    assert 'DISABLED' in result.stderr


def test_exact_owner_approved_source_file(tmp_path, monkeypatch):
    import json
    source = tmp_path / "password_controller.rb"
    source.write_text("class PasswordController; end")
    blocked = tmp_path / "other_token.rb"
    blocked.write_text("not approved")
    monkeypatch.setenv("KRW_APPROVED_SOURCE_PATHS_JSON",
                       json.dumps({str(tmp_path): [source.name]}))
    worker = Worker(tmp_path)
    assert "PasswordController" in worker.read_file({"path": source.name})["content"]
    assert source.name in [e["name"] for e in worker.list_directory({"path": "."})["entries"]]
    for name in (blocked.name, "../password_controller.rb", str(source)):
        with pytest.raises(WorkspaceError):
            worker.path(name)
    source.unlink()
    source.symlink_to(blocked)
    with pytest.raises(WorkspaceError):
        worker.read_file({"path": source.name})


@pytest.mark.parametrize("name", [".env", "credentials.json", "token.txt", ".git/token.rb", "secrets/token.rb", "../token.rb", "token.pem", "*.rb"])
def test_owner_source_exception_rejects_unsafe_entries(tmp_path, monkeypatch, name):
    import json
    monkeypatch.setenv("KRW_APPROVED_SOURCE_PATHS_JSON",
                       json.dumps({str(tmp_path): [name]}))
    with pytest.raises(ValueError):
        Worker(tmp_path)


@pytest.mark.parametrize("relative", [
    "app/models/personal_access_token.rb",
    "app/controllers/access_tokens_controller.rb",
    "db/migrate/20261128220000_create_personal_access_tokens.rb",
])
def test_rails_security_source_requires_exact_owner_approval(tmp_path, monkeypatch, relative):
    import json
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    source.write_text("# Reviewed Rails source\n", encoding="utf-8")
    unrelated = source.parent / "secret_token.rb"
    unrelated.write_text("secret", encoding="utf-8")
    with pytest.raises(WorkspaceError):
        Worker(tmp_path).read_file({"path": relative})
    monkeypatch.setenv("KRW_APPROVED_SOURCE_PATHS_JSON",
                       json.dumps({str(tmp_path): [relative]}))
    worker = Worker(tmp_path, write_enabled=True)
    assert worker.read_file({"path": relative})["content"] == "# Reviewed Rails source\n"
    worker.edit_file({"path": relative, "old_string": "Reviewed", "new_string": "Updated"})
    assert "Updated" in source.read_text()
    assert source.name in [e["name"] for e in worker.list_directory({"path": str(source.parent.relative_to(tmp_path))})["entries"]]
    with pytest.raises(WorkspaceError):
        worker.read_file({"path": str(unrelated.relative_to(tmp_path))})


def test_approved_source_path_is_not_a_directory_exception(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv("KRW_APPROVED_SOURCE_PATHS_JSON",
                       json.dumps({str(tmp_path): ["password_controller.rb"]}))
    (tmp_path / "password_controller.rb").mkdir()
    with pytest.raises(WorkspaceError):
        Worker(tmp_path).path("password_controller.rb")
    with pytest.raises(WorkspaceError):
        Worker(tmp_path).path("password_controller.rb/child.rb")


def test_source_approval_does_not_allow_creating_or_moving_directories(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv("KRW_APPROVED_SOURCE_PATHS_JSON",
                       json.dumps({str(tmp_path): ["password_controller.rb"]}))
    worker = Worker(tmp_path, write_enabled=True)
    (tmp_path / "ordinary").mkdir()
    with pytest.raises(WorkspaceError):
        worker.create_directory({"path": "password_controller.rb"})
    with pytest.raises(WorkspaceError):
        worker.move_directory({"source": "ordinary", "destination": "password_controller.rb"})
    assert (tmp_path / "ordinary").is_dir()
    assert not (tmp_path / "password_controller.rb").exists()
