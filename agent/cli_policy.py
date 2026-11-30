"""Bounded CLI input policy shared by Gateway, Relay and Agent."""
from __future__ import annotations

import os
import re

MAX_SHELL_SCRIPT_BYTES = 65_536


def shell_script_limit() -> int:
    raw = os.getenv("KRW_MAX_SHELL_SCRIPT_BYTES", str(MAX_SHELL_SCRIPT_BYTES))
    if not re.fullmatch(r"[1-9][0-9]{0,4}", raw) or int(raw) > MAX_SHELL_SCRIPT_BYTES:
        raise ValueError("KRW_MAX_SHELL_SCRIPT_BYTES must be 1–65536")
    return int(raw)


def validate_shell_script(script: object) -> None:
    if type(script) is not str or not script.strip():
        raise ValueError("Invalid shell script: nonempty text required")
    if "\x00" in script:
        raise ValueError("Invalid shell script: NUL is not permitted")
    try:
        size = len(script.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("Invalid shell script: invalid UTF-8") from None
    limit = shell_script_limit()
    if size > limit:
        raise ValueError(f"ShellScriptTooLarge: {size} UTF-8 bytes; maximum {limit}")


def validate_cli_argv(argv: object) -> list[str]:
    if type(argv) is not list or not 1 <= len(argv) <= 32:
        raise ValueError("Invalid CLI argv")
    if any(type(part) is not str or not part or "\x00" in part for part in argv):
        raise ValueError("Invalid CLI argv")
    if len(argv) == 3 and argv[:2] == ["bash", "-c"]:
        validate_shell_script(argv[2])
        return list(argv)
    try:
        lengths = [len(part.encode("utf-8")) for part in argv]
    except UnicodeEncodeError:
        raise ValueError("Invalid CLI argv") from None
    if max(lengths) > 4096 or sum(lengths) > 16384:
        raise ValueError("Invalid CLI argv: argument or total byte limit exceeded")
    return list(argv)
