"""Project symbol map: a compact, signature-only index of the workspace.

Built deterministically with regexes (no model, no deps), so it scales to
million-line repos: signatures never include bodies, dir walks skip build
trees, and the output is hard-capped. This is the "orient the model in one
call" tool — run it FIRST on large codebases instead of blind list/grep
round-trips.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .base import IGNORED_DIRS, ToolError, resolve_path, truncate

MAX_FILE_BYTES = 300_000
MAX_FILES = 2_000
MAX_SYMBOLS_PER_FILE = 15
MAX_OUTPUT_CHARS = 6_000

_SKIP_NAMES = {".DS_Store", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb"}

_TEXT_EXTS = {
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".cs", ".rb", ".php", ".swift", ".kt",
    ".c", ".h", ".cpp", ".hpp",
}

# tooling/test-driver dirs that aren't app code — they bury the real tree
_SKIP_DIRS = {".claude", ".codex", ".idea", ".vscode", ".vscode-test", ".github", ".storybook", ".cypress"}


def _walk_files(start: Path):
    for dirpath, dirnames, filenames in os.walk(start):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in IGNORED_DIRS and d not in _SKIP_DIRS)
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if name in _SKIP_NAMES:
                continue
            ext = p.suffix.lower()
            if ext not in _TEXT_EXTS:
                continue
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield p

# (compiled regex, signature format string) — one match per line, cheap.
_RULES = [
    # python
    (re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)"), r"def {0}"),
    (re.compile(r"^\s*class\s+([A-Za-z_]\w*)"), r"class {0}"),
    # javascript / typescript / tsx
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"), r"fn {0}"),
    (re.compile(r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"), r"class {0}"),
    (re.compile(r"^\s*(?:export\s+)?(?:interface|type|enum)\s+([A-Za-z_$][\w$]*)\s*[={,]?"), r"type {0}"),
    (re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\(|function\b)"), r"fn {0}"),
    # go
    (re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"), r"func {0}"),
    # rust
    (re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"), r"fn {0}"),
    (re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)"), r"type {0}"),
    # java / c#
    (re.compile(r"^\s*(?:public|private|protected|internal|static|final|abstract|sealed|partial|readonly|override|\s)*\s*(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"), r"class {0}"),
]

_METHOD = re.compile(
    r"^\s*(?:public|private|protected|internal)\s+(?:(?:static|async|virtual|override|sealed|final|abstract|suspend)\s+)*"
    r"(?:[\w<>\[\], .]+?\s+)?([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:\{|$)"
)


def _scan_text(text: str) -> list[str]:
    """Signatures for one file body, in line order, deduped, capped."""
    out: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        for rule, fmt in _RULES:
            m = rule.match(line)
            if m:
                sig = fmt.format(m.group(1))
                break
        else:
            m = _METHOD.match(line)
            sig = f"fn {m.group(1)}" if m else None
        if sig and sig not in seen:
            seen.add(sig)
            out.append(sig)
            if len(out) >= MAX_SYMBOLS_PER_FILE:
                break
    return out


_SOURCE_DIRS = {"src", "app", "lib", "packages", "renderer", "components", "internal", "cmd"}


def _map_rank(rel: str) -> int:
    """App-source dirs rank before scripts/tools/test drivers — under a hard
    output cap, files most likely to hold the app's real structure win."""
    first = rel.split(os.sep, 1)[0]
    return 0 if first in _SOURCE_DIRS else 1


def project_map(workspace: str | Path, path: str = "") -> dict:
    """Signature-only index of the workspace (or a subdirectory), bounded."""
    root = Path(workspace).resolve()
    start = resolve_path(workspace, path or ".")
    if not start.is_file() and not start.is_dir():
        raise ToolError(f"Not a directory in the workspace: {path!r}")
    if start.is_file():
        file_iter = iter([start])
    else:
        file_iter = _walk_files(start)

    files: list = []
    files_truncated = False
    for p in file_iter:
        if len(files) >= MAX_FILES:
            files_truncated = True
            break
        try:
            files.append((os.path.relpath(p, root), p))
        except ValueError:
            continue
    files.sort(key=lambda rp: (_map_rank(rp[0]), rp[0]))

    lines: list[str] = []
    file_count = symbol_count = 0
    for rel, p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        sigs = _scan_text(text)
        if not sigs:
            continue
        if lines:
            lines.append("")
        lines.append(rel + ":")
        lines.extend("  " + s for s in sigs)
        file_count += 1
        symbol_count += len(sigs)
        if len("\n".join(lines)) > MAX_OUTPUT_CHARS:
            lines = lines[: max(1, len(lines) // 2)]
            symbol_count = sum(1 for ln in lines if ln.startswith("  "))
            files_truncated = True
            break

    index = "\n".join(lines)
    if files_truncated:
        index += f"\n… [files or symbols beyond the cap skipped — narrow with path=…]"
    return {
        "root": str(path or "."),
        "file_count": file_count,
        "symbol_count": symbol_count,
        "files_truncated": files_truncated,
        "map": index,
    }
