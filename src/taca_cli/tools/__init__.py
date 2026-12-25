"""Tool registry: JSON schemas the model sees, plus handler metadata.

Every handler has the uniform signature ``handler(workspace, **args) -> dict``
and raises ``ToolError`` with a human-guidance message on failure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .base import ToolError
from .errors import scan_errors
from .fs import edit_file, grep_search, list_dir, read_file, write_file
from .map import project_map
from .scaffold import TEMPLATES, create_project, setup_toolchain
from .shell import run_shell
from .web import fetch_url, web_search


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., dict]
    destructive: bool = False
    preview_arg: Callable[[dict], str] | None = None


def build_tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="read_file",
            description="Read a text file (optionally a line range) inside the workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path."},
                    "start_line": {"type": "integer", "description": "1-based first line (optional)."},
                    "end_line": {"type": "integer", "description": "1-based last line (optional)."},
                },
                "required": ["path"],
            },
            handler=read_file,
        ),
        ToolSpec(
            name="grep_search",
            description="Search file contents with a regex, optionally filtered by a glob.",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex or literal text (set is_regex=false for literal)."},
                    "path": {"type": "string", "description": "Directory to search (default: workspace root)."},
                    "glob": {"type": "string", "description": 'Filename filter, e.g. "*.py" (optional).'},
                    "ignore_case": {"type": "boolean", "description": "Case-insensitive match (default false)."},
                    "is_regex": {"type": "boolean", "description": "Treat pattern as regex (default true)."},
                },
                "required": ["pattern"],
            },
            handler=grep_search,
        ),
        ToolSpec(
            name="list_dir",
            description="List the entries of a directory inside the workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory (default: workspace root)."},
                },
            },
            handler=list_dir,
        ),
        ToolSpec(
            name="map_project",
            description=(
                "Compact symbol index of the workspace (signatures only: "
                "classes/functions/types per file; no bodies). On large codebases "
                "run this FIRST to orient yourself — it answers 'what is this "
                "project and where does X live' in one call instead of many "
                "list_dir/grep round-trips."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Subdirectory or single file to map (default: workspace root)."},
                },
            },
            handler=project_map,
        ),
        ToolSpec(
            name="write_file",
            description=(
                "Create or extend a file that BELONGS to the delivered project. "
                "IMPORTANT: keep each call's content SMALL — at most ~60 lines per "
                "call. Compose larger files incrementally: write the first part, "
                "then extend with edit_file (use the file's last line as "
                "old_string). Oversized calls get truncated by the transport and "
                "fail. Do NOT create helper/debug/scratch scripts — run_shell "
                "one-liners replace them."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
            handler=write_file,
            destructive=True,
            preview_arg=lambda args: f"write_file {args.get('path')} ({len(args.get('content', ''))} chars)",
        ),
        ToolSpec(
            name="edit_file",
            description=(
                "Replace an exact snippet in an existing file, or APPEND: use the "
                "file's last line as old_string and the extended text as new_string. "
                "old_string must match exactly (once), or set replace_all=true. Keep "
                "each call under ~60 lines."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["path", "old_string", "new_string"],
            },
            handler=edit_file,
            destructive=True,
            preview_arg=lambda args: f"edit_file {args.get('path')}",
        ),
        ToolSpec(
            name="setup_toolchain",
            description=(
                "Install a MISSING toolchain (today: 'java' — an Adoptium JDK) with the "
                "correct platform-specific official build: download, extract, expose on "
                "PATH. Use this INSTEAD of web-searching installer URLs — it always "
                "downloads the right build for this OS/arch, no HTML/cookies/arch "
                "guesswork. Workspace toolchains installed by hand stay supported."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "enum": ["java"], "description": "Tool to install (default java)."},
                    "version": {"type": "string", "description": "JDK major version (default 17)."},
                },
            },
            handler=setup_toolchain,
        ),
        ToolSpec(
            name="create_project",
            description=f"Scaffold a new starter project with git init. Templates: {', '.join(TEMPLATES)}.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "template": {"type": "string", "enum": list(TEMPLATES)},
                    "target_dir": {"type": "string", "description": "Parent directory (default: workspace root)."},
                },
                "required": ["name", "template"],
            },
            handler=create_project,
            destructive=True,
            preview_arg=lambda args: f"create_project {args.get('name')} ({args.get('template')})",
        ),
        ToolSpec(
            name="scan_errors",
            description=(
                "Scan a project for errors with available compilers/linters "
                "(ruff/mypy/python, tsc, cargo, go vet) and return normalized diagnostics."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string", "description": "Project root (default: workspace root)."},
                    "max_files": {"type": "integer", "description": "Walk at most this many files (default 2000)."},
                },
            },
            handler=scan_errors,
        ),
        ToolSpec(
            name="run_shell",
            description="Run a shell command in the workspace (jailed cwd) and capture stdout/stderr.",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "description": "Seconds, max 300 (default 60)."},
                    "cwd": {"type": "string", "description": "Subdirectory of the workspace (default: root)."},
                },
                "required": ["command"],
            },
            handler=run_shell,
            destructive=True,
            preview_arg=lambda args: f"$ {args.get('command')}",
        ),
        ToolSpec(
            name="web_search",
            description="Search the web (Tavily/Brave keys if set, else ddgs) and return result snippets.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "description": "Default 5, max 10."},
                },
                "required": ["query"],
            },
            handler=web_search,
        ),
        ToolSpec(
            name="fetch_url",
            description="Fetch an http(s) URL and return its text content (HTML stripped).",
            parameters={
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
            handler=fetch_url,
        ),
    ]


TOOLS = build_tools()
TOOLS_BY_NAME: dict[str, ToolSpec] = {t.name: t for t in TOOLS}
OPENAI_TOOL_SPECS = [
    {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
    for t in TOOLS
]

__all__ = ["ToolSpec", "build_tools", "TOOLS", "TOOLS_BY_NAME", "OPENAI_TOOL_SPECS"]
