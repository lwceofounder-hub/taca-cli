"""Shared primitives for taca tools: error types and workspace-jailed paths."""

from __future__ import annotations

from pathlib import Path


class ToolError(Exception):
    """Raised by tools when a request cannot be fulfilled.

    The message is surfaced back to the model as the tool result.
    """


# Directories never walked by tools that scan the workspace.
IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "target",
    "dist",
    "build",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".tox",
    ".eggs",
    "coverage",
    ".next",
    ".turbo",
    "vendor",
}


def resolve_path(workspace: str | Path, path: str | Path) -> Path:
    """Resolve *path* inside the workspace, refusing anything that escapes it.

    Relative paths resolve against the workspace root; absolute paths are
    accepted only if they land inside the workspace after symlink resolution.
    """
    root = Path(workspace).resolve()
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = root / p
    p = p.resolve(strict=False)
    if p != root and not p.is_relative_to(root):
        raise ToolError(
            f"Path escapes the workspace sandbox: {path!r} "
            f"(workspace is {root}) — use a relative path instead."
        )
    return p


def rel_to_workspace(workspace: str | Path, path: str | Path) -> str:
    root = Path(workspace).resolve()
    try:
        return str(Path(path).resolve(strict=False).relative_to(root))
    except ValueError:
        return str(path)


def truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n... [truncated, {len(text) - max_chars} chars dropped]"
