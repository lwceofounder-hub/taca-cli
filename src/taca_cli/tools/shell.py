"""Shell tool: run a command in the workspace with captured output."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .base import ToolError, resolve_path, truncate

DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300


def run_shell(
    workspace: str | Path,
    command: str,
    timeout: int | None = None,
    cwd: str | None = None,
) -> dict:
    """Execute *command* with the shell, cwd jailed to the workspace."""
    if not command or not command.strip():
        raise ToolError("run_shell: command must be a non-empty string.")
    workdir = resolve_path(workspace, cwd) if cwd else Path(workspace)
    if not workdir.is_dir():
        raise ToolError(f"cwd is not a directory: {workdir}")
    timeout = int(timeout or DEFAULT_TIMEOUT)
    timeout = max(1, min(timeout, MAX_TIMEOUT))
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(workdir),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        timed_out = False
        stdout, stderr, returncode = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = (exc.stderr or b"").decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        returncode, _ = -1, None
    max_out = 12_000
    return {
        "cwd": str(workdir),
        "command": command,
        "timeout": timeout,
        "timed_out": timed_out,
        "exit_code": returncode,
        "stdout": truncate(stdout, max_out),
        "stderr": truncate(stderr, max_out),
    }
