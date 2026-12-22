"""Shell tool: run a command in the workspace with captured output."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

from .base import ToolError, resolve_path, truncate

# write-capable verbs and redirects (auto-approval confines these to the
# workspace; read-only access outside it stays allowed for toolchains)

DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300
_WRITE_VERBS = {"rm", "mv", "cp", "tee", "dd", "truncate", "chmod", "chown",
                "touch", "mkdir", "rmdir", "rsync", "shred", "unlink"}
_REDIRECT = re.compile(r"(\d?>>|\d?>|>>|>)\s*(\S+)")


def _outside(workspace: str, candidate: str) -> bool:
    """True when *candidate* resolves outside *workspace* (absolute, ~, ../)."""
    if not candidate:
        return False
    cand = candidate
    if cand.startswith("~"):
        cand = os.path.expanduser(cand)
    cand = cand.rstrip("/>")  # stray redirect/pipe punctuation
    if not (cand.startswith("/") or cand.startswith("..")
            or cand.startswith("~")):
        return False
    try:
        resolved = Path(cand).resolve()
    except (OSError, ValueError):
        return False
    root = Path(workspace).resolve()
    return not str(resolved).startswith(str(root))


def ensure_workdir_only(workspace: str | Path, command: str) -> None:
    """Raise ToolError when *command* would write outside *workspace*.

    In ask mode the user previews and explicitly allows such commands; under
    auto-approval nobody is watching, so they are refused here. Read-only
    access outside the workspace stays allowed for toolchains."""
    work = str(workspace)
    try:
        toks = shlex.split(command, posix=True)
    except ValueError:
        toks = command.split()
    quotes = chr(39) + chr(34)  # ' and "
    problems = []
    for i, tok in enumerate(toks):
        bare = tok.lstrip("-")
        if bare in _WRITE_VERBS:
            for arg in toks[i + 1:i + 3]:
                stripped = arg.strip(quotes)
                if _outside(work, stripped):
                    problems.append(bare + " " + stripped)
        if tok in (">", ">>") and i + 1 < len(toks):
            target = toks[i + 1].strip(quotes)
            if _outside(work, target):
                problems.append("redirect to " + target)
        else:
            m = _REDIRECT.search(tok)
            if m and _outside(work, m.group(2).strip(quotes)):
                problems.append("redirect to " + m.group(2))
    for m in _REDIRECT.finditer(command):
        target = m.group(2).strip(quotes)
        if _outside(work, target):
            problems.append("redirect to " + target)
    if problems:
        raise ToolError(
            "auto-approval confines write operations to the workspace; "
            "these targets fall outside it: "
            + ", ".join(sorted(set(problems)))
            + f" (workspace: {work}). Remove them, use relative paths inside it, "
            "or ask the user to approve with /ask.")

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
