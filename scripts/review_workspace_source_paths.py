"""List tracked source paths eligible for explicit local-owner review.

This does not read file contents, grant approval, or change Agent settings.
Run locally as the owner; never blindly copy the suggested list.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from agent.worker import _source_exception_eligible


def candidates(workspace: Path, repository: Path) -> list[str]:
    workspace = workspace.resolve(strict=True)
    repository = repository.resolve(strict=True)
    if not repository.is_relative_to(workspace):
        raise ValueError("Repository must be inside the selected workspace")
    result = subprocess.run(
        ["git", "-C", str(repository), "ls-files", "-z"],
        check=True, capture_output=True, timeout=20,
    )
    reviewed = set()
    for raw in result.stdout.split(b"\x00"):
        if not raw:
            continue
        try:
            tracked = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        file = repository / tracked
        relative = file.relative_to(workspace).as_posix()
        if not _source_exception_eligible(relative):
            continue
        current = workspace
        for part in Path(relative).parts:
            current = current / part
            if current.is_symlink():
                break
        else:
            if file.is_file() and file.resolve().is_relative_to(workspace):
                reviewed.add(relative)
    return sorted(reviewed)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--repository", required=True, type=Path)
    args = parser.parse_args()
    paths = candidates(args.workspace, args.repository)
    print(json.dumps({"review_required": True, "workspace": str(args.workspace.resolve()),
                      "candidate_paths": paths, "count": len(paths)},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
