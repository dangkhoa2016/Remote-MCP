"""Select only explicitly configured workspace roots per device request."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from contextlib import contextmanager
import threading
from agent.command_history import CommandHistory
from agent.task_runner import TaskError

from agent.worker import Worker, WorkspaceError
from agent.long_tasks import LongTaskManager

_WORKSPACE_ID = re.compile(r"[a-z][a-z0-9_-]{0,39}\Z")
MAX_WORKSPACES = 12

# A workspace can serve parallel reads, but each write has exclusive access.
_MUTATIONS = {
    "write_file", "edit_file", "create_directory", "move_file",
    "delete_file", "move_directory", "delete_directory", "git_stage",
    "git_unstage", "git_commit", "git_branch_create", "git_branch_switch",
    "git_fetch", "git_pull", "git_push", "execute_command", "run_task",
    "start_long_task", "run_cli", "cancel_long_task", "cancel_cli_job",
}


class WorkspaceLock:
    def __init__(self):
        self.cond = threading.Condition()
        self.readers = 0
        self.writer = False
        self.waiting = 0

    @contextmanager
    def hold(self, exclusive: bool):
        with self.cond:
            if exclusive:
                self.waiting += 1
                try:
                    self.cond.wait_for(lambda: not self.writer and self.readers == 0)
                finally:
                    self.waiting -= 1
                self.writer = True
            else:
                self.cond.wait_for(lambda: not self.writer and self.waiting == 0)
                self.readers += 1
        try:
            yield
        finally:
            with self.cond:
                if exclusive:
                    self.writer = False
                else:
                    self.readers -= 1
                self.cond.notify_all()



class WorkspaceRouter:
    def __init__(self, default_root: Path, extra_roots: dict[str, str] | None = None,
                 *, commands_enabled: bool = False, tests_enabled: bool = False,
                 write_enabled: bool = False, checks_enabled: bool = False,
                 git_write_enabled: bool = False, git_push_enabled: bool = False,
                 tasks_enabled: bool = False, test_tasks_enabled: bool = False,
                 long_tasks_enabled: bool = False, cli_enabled: bool = False,
                 history_path: str | None = None):
        if extra_roots is None:
            extra_roots = {}
        if not isinstance(extra_roots, dict) or len(extra_roots) > MAX_WORKSPACES - 1:
            raise ValueError("Invalid KRW_WORKSPACES_JSON mapping")
        roots = {"default": default_root}
        for workspace_id, raw_path in extra_roots.items():
            if (not isinstance(workspace_id, str) or
                    not _WORKSPACE_ID.fullmatch(workspace_id) or
                    workspace_id == "default" or
                    not isinstance(raw_path, str) or not Path(raw_path).is_absolute()):
                raise ValueError("Invalid workspace ID or absolute path")
            roots[workspace_id] = Path(raw_path)
        self.locks = {key: WorkspaceLock() for key in roots}
        if history_path:
            history_file = Path(history_path).expanduser().resolve()
            if any(history_file == path.resolve() or
                   history_file.is_relative_to(path.resolve()) for path in roots.values()):
                raise ValueError("Command history must be outside all workspaces")
            history = CommandHistory(history_file)
        else:
            history = None
        self.long_task_manager = LongTaskManager(history)
        self.workers: dict[str, Worker] = {}
        for workspace_id, path in roots.items():
            worker = Worker(
                path, commands_enabled=commands_enabled, tests_enabled=tests_enabled,
                write_enabled=write_enabled, checks_enabled=checks_enabled,
                git_write_enabled=git_write_enabled, git_push_enabled=git_push_enabled,
                tasks_enabled=tasks_enabled, test_tasks_enabled=test_tasks_enabled,
                long_tasks_enabled=long_tasks_enabled, cli_enabled=cli_enabled,
                long_task_manager=self.long_task_manager,
            )
            # Prevent aliases and nested roots from creating an implicit path
            # between two otherwise independently authorized workspaces.
            if any(
                worker.root == existing.root
                or worker.root.is_relative_to(existing.root)
                or existing.root.is_relative_to(worker.root)
                for existing in self.workers.values()
            ):
                raise ValueError("Workspace roots must be disjoint")
            self.workers[workspace_id] = worker

    @classmethod
    def from_env(cls, root: Path) -> "WorkspaceRouter":
        try:
            extra = json.loads(os.getenv("KRW_WORKSPACES_JSON", "{}"))
        except json.JSONDecodeError as exc:
            raise ValueError("KRW_WORKSPACES_JSON must be a JSON object") from exc
        return cls(
            root, extra,
            commands_enabled=os.getenv("KRW_COMMANDS_ENABLED", "0") == "1",
            tests_enabled=os.getenv("KRW_ALLOW_TEST_COMMANDS", "0") == "1",
            write_enabled=os.getenv("KRW_ALLOW_FILE_WRITES", "0") == "1",
            checks_enabled=os.getenv("KRW_ALLOW_STATIC_CHECKS", "0") == "1",
            git_write_enabled=os.getenv("KRW_ALLOW_GIT_WRITES", "0") == "1",
            git_push_enabled=os.getenv("KRW_ALLOW_GIT_PUSH", "0") == "1",
            tasks_enabled=os.getenv("KRW_ALLOW_TASKS", "0") == "1",
            test_tasks_enabled=os.getenv("KRW_ALLOW_TEST_TASKS", "0") == "1",
            long_tasks_enabled=os.getenv("KRW_ALLOW_LONG_TASKS", "0") == "1",
            cli_enabled=os.getenv("KRW_ALLOW_CLI", "0") == "1",
            history_path=(os.getenv("KRW_COMMAND_HISTORY_DB") or
                str(Path.home() / ".local/state/remote-mcp/commands.sqlite"))
                if os.getenv("KRW_COMMAND_HISTORY_ENABLED", "0") == "1" else None,
        )

    def list_workspaces(self) -> dict[str, Any]:
        return {"workspaces": [
            {"id": key, "name": worker.root.name, "path": str(worker.root),
             "default": key == "default"}
            for key, worker in self.workers.items()
        ]}

    def shutdown(self) -> None:
        self.long_task_manager.shutdown()

    def dispatch(self, operation: str, args: dict[str, Any]) -> dict[str, Any]:
        if operation == "list_workspaces":
            return self.list_workspaces()
        if not isinstance(args, dict):
            raise WorkspaceError("Invalid arguments")
        requested = args.get("workspace_id", "default")
        if type(requested) is not str or requested not in self.workers:
            raise WorkspaceError("Workspace ID not configured on this device")
        exclusive = operation in _MUTATIONS
        with self.locks[requested].hold(exclusive):
            if exclusive and operation not in {"cancel_long_task", "cancel_cli_job",
                                                    "run_cli", "start_long_task"} and (
                    self.long_task_manager.workspace_busy(requested)):
                # A background test/CLI can change files after its MCP call returns.
                raise WorkspaceError("Workspace has an active CLI/test job")
            if operation in ("list_command_history", "read_command_history_log"):
                try:
                    if operation == "list_command_history":
                        return self.long_task_manager.list_history(
                            requested, args.get("limit", 20))
                    return self.long_task_manager.read_history_log(
                        args.get("job_id"), requested, args.get("offset", 0),
                        args.get("max_bytes", 4096))
                except TaskError as exc:
                    raise WorkspaceError(str(exc)) from exc
            return self.workers[requested].dispatch(operation, args)
