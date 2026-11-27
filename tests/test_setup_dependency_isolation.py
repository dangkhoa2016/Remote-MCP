"""Offline integration tests: real pip, venv, fallback and import provenance."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _wheel(wheels, name, version, requires=None):
    tag = f"{name}-{version}"
    dist = tag + ".dist-info"
    with zipfile.ZipFile(wheels / (tag + "-py3-none-any.whl"), "w") as archive:
        archive.writestr(name + "/__init__.py", f"__version__ = {version!r}\n")
        archive.writestr(dist + "/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n" +
                         (f"Requires-Dist: {requires}\n" if requires else ""))
        archive.writestr(dist + "/WHEEL", "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(dist + "/RECORD", "")


@pytest.fixture(scope="module")
def host_fixture(tmp_path_factory):
    root = tmp_path_factory.mktemp("dependency-host")
    wheels = root / "wheels"
    wheels.mkdir()
    _wheel(wheels, "fixturedep", "1.0")
    _wheel(wheels, "fixturedep", "2.0")
    _wheel(wheels, "fixturehost", "1.0", "fixturedep==1.0")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PIP_", "KRW_")) and k != "PYTHONPATH"}
    env.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=str(wheels), PIP_CONFIG_FILE=os.devnull)
    result = subprocess.run([sys.executable, "-m", "venv", str(root / "host")], env=env,
                            capture_output=True, text=True, timeout=30)
    host = root / "host/bin/python"
    native_ensurepip = result.returncode == 0
    if not native_ensurepip:
        result = subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / "host")],
                                env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        # Bootstrap the fixture's pip offline from the test interpreter's
        # installed distribution. The fixture still exercises real pip.
        import shutil
        import pip
        site = subprocess.check_output([str(host), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                       env=env, text=True).strip()
        shutil.copytree(Path(pip.__file__).parent, Path(site) / "pip", dirs_exist_ok=True)
    result = subprocess.run([str(host), "-m", "pip", "install", "fixturehost==1.0"], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return host, env, native_ensurepip


def _bundle(tmp_path):
    path = tmp_path / "bundle.tar.gz"
    code = b'''import importlib.util, json, os, sys
import fixturedep
assert importlib.util.find_spec("fixturehost") is None
assert fixturedep.__version__ == "2.0"
print(json.dumps({"version": fixturedep.__version__, "path": fixturedep.__file__, "python": sys.executable, "device": os.environ["KRW_DEVICE_ID"], "logging": os.environ["KRW_LOG_COMMAND_OUTPUT"]}))
'''
    names = ("agent/__init__.py", "agent/agent.py", "agent/worker.py", "agent/git_readonly.py",
             "agent/git_write.py", "agent/workspace_routes.py", "agent/task_runner.py", "agent/long_tasks.py",
             "agent/command_history.py", "agent/workspace_edit.py", "agent/workspace_manage.py", "agent-requirements.txt")
    with tarfile.open(path, "w:gz") as tar:
        for name in names:
            data = b"fixturedep==2.0\n" if name.endswith("requirements.txt") else code if name == "agent/agent.py" else b""
            item = tarfile.TarInfo(name)
            item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
    return path


@pytest.mark.parametrize("mode", ["normal", "pipless", "target"])
def test_real_pip_isolation_and_upgrade(tmp_path, host_fixture, mode):
    host, env, native_ensurepip = host_fixture
    if mode == "pipless":
        help_result = subprocess.run([str(host), "-m", "pip", "--help"], env=env, capture_output=True, text=True)
        if "--python" not in help_result.stdout:
            pytest.skip("host pip does not support --python")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = bin_dir / "python3"
    python.write_text('''#!/usr/bin/env bash
if [[ "$1" == '-m' && "$2" == 'venv' ]]; then
  if [[ "$FIXTURE_MODE" == target ]]; then exit 1; fi
  if [[ "$FIXTURE_MODE" == pipless && "$3" != --without-pip ]]; then exit 1; fi
  if [[ "$FIXTURE_MODE" == normal && "$FIXTURE_NATIVE_ENSUREPIP" == 0 && "$3" != --without-pip ]]; then
    "$FIXTURE_HOST" -m venv --without-pip "$3" || exit 1
    "$FIXTURE_HOST" -c 'import pathlib,pip,shutil,subprocess,sys; site=subprocess.check_output([sys.argv[1],"-c","import sysconfig; print(sysconfig.get_path(\"purelib\"))"],text=True).strip(); shutil.copytree(pathlib.Path(pip.__file__).parent,pathlib.Path(site)/"pip",dirs_exist_ok=True)' "$3/bin/python"
    exit $?
  fi
fi
exec "$FIXTURE_HOST" "$@"
''')
    python.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text('''#!/usr/bin/env bash
set -e
for ((i=1; i<=$#; i++)); do
  if [[ "${!i}" == -o ]]; then j=$((i+1)); cp "$FIXTURE_ARCHIVE" "${!j}"; exit 0; fi
done
exit 1
''')
    curl.chmod(0o755)
    archive = _bundle(tmp_path)
    installer = tmp_path / "setup.sh"
    installer.write_text((ROOT / "gateway/setup.sh").read_text().replace("__KRW_PUBLIC_ORIGIN__", "https://example.test").replace("__KRW_AGENT_BUNDLE_SHA256__", hashlib.sha256(archive.read_bytes()).hexdigest()))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    install = tmp_path / "install"
    config = tmp_path / "config"
    poison = tmp_path / "inherited"
    poison.mkdir()
    (poison / "fixturedep.py").write_text('raise RuntimeError("unexpected inherited PYTHONPATH")\n')
    install_env = dict(env, PATH=f'{bin_dir}:{env["PATH"]}', FIXTURE_HOST=str(host), FIXTURE_MODE=mode,
                       FIXTURE_NATIVE_ENSUREPIP=str(int(native_ensurepip)),
                       FIXTURE_ARCHIVE=str(archive), KRW_INSTALL_DIR=str(install), KRW_CONFIG_DIR=str(config),
                       KRW_WORKSPACE_ROOT=str(workspace), KRW_DEVICE_ID="fixture-agent", KRW_AGENT_TOKEN="x"*48,
                       KRW_LOG_COMMAND_OUTPUT="1", PYTHONPATH=str(poison))
    def run(e):
        result = subprocess.run(["bash", str(installer)], env=e, capture_output=True, text=True, timeout=45)
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout.strip().splitlines()[-1])
        assert data["version"] == "2.0"
        assert Path(data["path"]).is_relative_to(install)
        assert data["device"] == "fixture-agent" and data["logging"] == "1"
        if mode == "target":
            assert ".packages." in data["path"]
            assert "using isolated --target" in result.stderr
        else:
            assert "/.venv/" in data["path"]
            assert "incompatible" not in result.stderr
            if mode == "pipless":
                assert "without ensurepip" in result.stderr
        return data
    first = run(install_env)
    settings = config / "agent.env"
    assert settings.stat().st_mode & 0o077 == 0
    before = settings.read_bytes()
    upgrade = dict(install_env)
    for key in ("KRW_AGENT_TOKEN", "KRW_DEVICE_ID", "KRW_LOG_COMMAND_OUTPUT", "KRW_WORKSPACE_ROOT"):
        upgrade.pop(key)
    second = run(upgrade)
    assert settings.read_bytes() == before
    if mode == "target":
        assert first["path"] != second["path"]
        assert Path(first["path"]).exists()
    probe = subprocess.run([str(host), "-I", "-c", "import fixturedep,fixturehost; assert fixturedep.__version__ == '1.0'"],
                           env=env, capture_output=True, text=True, timeout=10)
    assert probe.returncode == 0, probe.stderr
