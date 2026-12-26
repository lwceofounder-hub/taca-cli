"""Filesystem tools: read, write, edit, grep, directory listing.

Every path is resolved inside the workspace jail (see ``base.resolve_path``).
``write_file`` and ``edit_file`` accept ``apply=False`` to return a unified
diff preview without touching disk, which the agent shows before asking for
confirmation.
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path

from .base import IGNORED_DIRS, ToolError, rel_to_workspace, resolve_path, truncate


def read_file(
    workspace: str | Path,
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
) -> dict:
    """Read a text file, optionally clamped to a line range. Accepts the
    aliases line_start/line_end too (models mix up the names; every rejected
    call is a lost turn)."""
    start_line = start_line if start_line is not None else line_start
    end_line = end_line if end_line is not None else line_end
    p = resolve_path(workspace, path)
    if not p.exists() or not p.is_file():
        raise ToolError(f"File not found: {path}")
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ToolError(f"Cannot read {path}: {exc}") from exc
    if len(text) > 4_000_000:
        raise ToolError(f"File too large to read in full ({len(text)} chars); read a range instead.")
    if "\x00" in text[:4096]:
        raise ToolError(f"Refusing to read binary file: {path}")
    lines = text.splitlines()
    total = len(lines)
    start = max(1, int(start_line or 1))
    end = min(total, int(end_line or total))
    if start > end:
        raise ToolError(f"Invalid range [{start}, {end}]: end_line must be >= start_line.")
    numbered = "\n".join(f"{i:>5} | {lines[i - 1]}" for i in range(start, end + 1))
    # the 200k cap must not LIE: cut at a line boundary and report the range
    # actually served, so the summary/log ("lines X–Y of N") stays truthful
    if len(numbered) > 200_000:
        cut = numbered[:200_000]
        nl = cut.rfind("\n")
        if nl > 0:
            cut = cut[:nl]
        try:
            served_end = int(cut.rsplit("\n", 1)[-1].split("|", 1)[0].strip())
        except ValueError:
            served_end = end
        if served_end < end:
            numbered = cut
            end = served_end
            return {
                "path": rel_to_workspace(workspace, p),
                "total_lines": total,
                "start_line": start,
                "end_line": end,
                "truncated": True,
                "content": numbered,
                "note": ("content cut at ~200k chars: the range above is what was "
                         "actually read, not the requested end"),
            }
    return {
        "path": rel_to_workspace(workspace, p),
        "total_lines": total,
        "start_line": start,
        "end_line": end,
        "content": numbered,
    }


def _match_file(relpath: str, glob: str | None) -> bool:
    if not glob:
        return True
    return Path(relpath).match(glob)


def grep_search(
    workspace: str | Path,
    pattern: str,
    path: str = ".",
    glob: str | None = None,
    ignore_case: bool = False,
    is_regex: bool = True,
    max_matches: int = 300,
) -> dict:
    """Search file contents under *path* for *pattern* (regex by default)."""
    root = resolve_path(workspace, path or ".")
    if not root.is_dir():
        raise ToolError(f"Not a directory: {path}")
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise ToolError(f"Invalid regex: {exc}") from exc
    needle_src = pattern if is_regex else re.escape(pattern)

    matches: list[dict] = []
    files_searched = 0
    truncated = False
    for fpath in _walk(root):
        rel = rel_to_workspace(workspace, fpath)
        if not _match_file(rel, glob):
            continue
        try:
            if fpath.stat().st_size > 2_000_000:
                continue
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "\x00" in text[:4096]:
            continue
        files_searched += 1
        for lineno, line in enumerate(text.splitlines(), start=1):
            if rx.search(line):
                matches.append({"file": rel, "line": lineno, "text": line.strip()[:400]})
                if len(matches) >= max_matches:
                    truncated = True
                    break
        if truncated or files_searched > 5000:
            truncated = True
            break
    if not matches:
        raise ToolError(f"No matches for pattern {pattern!r} in {path or '.'} "
                        f"(searched {files_searched} files).")
    return {
        "pattern": needle_src,
        "file_count": files_searched,
        "match_count": len(matches),
        "truncated": truncated,
        "matches": matches,
    }


def _unified_diff(before: str, after: str, rel: str) -> str:
    diff = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{rel}",
        tofile=f"b/{rel}",
    )
    return "".join(diff).rstrip("\n")


def _preview(before: str, after: str, rel: str) -> str:
    if not before:
        return f"(new file) +{len(after.splitlines())} lines\n" + "\n".join(after.splitlines()[:60])
    return _unified_diff(before, after, rel)


_BRACED_EXTS = (".cs", ".java", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
                ".kt", ".swift", ".csx")

# write_content guard: a model slip the Java CalculatorSwing project exposed
# (user hit 2026-12-25) — the agent pasted its build/run shell lines INTO
# Main.java instead of writing source. A short "file" whose every non-empty
# line starts with a build/run command token is shell, not code.
_CODE_EXTS = (".java", ".py", ".cs", ".ts", ".tsx", ".js", ".jsx", ".rs",
              ".go", ".kt", ".c", ".cpp", ".swift", ".rb", ".php")
_BUILD_TOKENS = {
    "javac", "java", "mvn", "gradle", "gcc", "cargo", "dotnet", "npm",
    "node", "python", "python3", "go", "rustc", "clang++", "g++",
}


def _rejects_shell_as_code(path_ext: str, content: str) -> str | None:
    ext = (path_ext or "").lower()
    if ext not in _CODE_EXTS:
        return None
    lines = [l.strip() for l in (content or "").splitlines() if l.strip()]
    if not lines or len(lines) > 6:
        return None
    for l in lines:
        first = l.split(None, 1)[0]
        # shell wrappers (pkg, paths, javac -d bin etc.) still start with the
        # token; strip leading "./"
        if first.startswith("./"):
            first = first[2:]
        if first not in _BUILD_TOKENS:
            return None
    return (f"Content looks like shell commands, not source code. Run them "
            f"via run_shell (or document them in the README); write the real "
            f"{ext[1:] or ext} implementation instead.")


def _deflatten_code(path_ext: str, content: str) -> str:
    """Models sometimes flatten tool-call content to ONE line (real newlines
    became spaces). For braced languages, restore line structure with
    deterministic splits so the file is compilable (not pretty — the verify
    build checks correctness)."""
    if path_ext not in _BRACED_EXTS:
        return content
    if "\n" in content or len(content) < 200:
        return content
    text = content
    text = text.replace("; ", ";\n")
    text = text.replace("{ ", "{\n")
    text = text.replace(" } ", "\n}\n")
    text = text.replace(" }", "\n}")
    text = text.replace("} ", "}\n")
    # class/enum/interface/using/namespace headers start a line
    for kw in ("public ", "private ", "internal ", "protected ", "using ",
               "namespace ", "class ", "enum ", "interface ", "readonly "):
        text = text.replace("\n" + kw, "\n" + kw)
    return text


def write_file(
    workspace: str | Path,
    path: str,
    content: str,
    apply: bool = True,
) -> dict:
    """Create or overwrite a file (workspace-jailed)."""
    p = resolve_path(workspace, path)
    shell_guard = _rejects_shell_as_code(p.suffix.lower(), content or "")
    if shell_guard:
        raise ToolError(shell_guard)
    content = _deflatten_code(p.suffix.lower(), content or "")
    if not content.strip() and p.suffix.lower() in _BRACED_EXTS:
        # empty write to a CODE file: the model's tool-call content was
        # swallowed/truncated mid-stream. Refusing (instead of creating a
        # junk empty file) makes the retry ladder salvage the real payload
        # and keeps the task moving — an empty ExpressionEvaluator.java
        # caused a 10-turn creation loop in the live session
        raise ToolError(
            "write_file refused: content is EMPTY for a code file (the tool-call "
            "payload was likely truncated by the transport). Do NOT re-emit an "
            "empty write. Reissue the call with a SHORTER first part of the file "
            "(<=40 lines); if the file already exists, extend it with edit_file.")
    existed = p.is_file()
    before = ""
    if existed:
        before = p.read_text(encoding="utf-8", errors="replace")
        if before == content:
            return {"path": rel_to_workspace(workspace, p), "action": "unchanged"}
    if apply:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return {
        "path": rel_to_workspace(workspace, p),
        "action": "updated" if existed else "created",
        "size": len(content),
        "diff": truncate(_preview(before, content, rel_to_workspace(workspace, p)), 20_000),
    }


def edit_file(
    workspace: str | Path,
    path: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
    apply: bool = True,
) -> dict:
    """Replace an exact snippet inside an existing file.

    ``old_string`` must occur exactly once unless ``replace_all`` is set;
    this keeps edits unambiguous for the model.
    """
    p = resolve_path(workspace, path)
    if not p.is_file():
        raise ToolError(f"File not found: {path}")
    before = p.read_text(encoding="utf-8", errors="replace")

    def _rescue(candidate: str) -> str | None:
        """Small models often emit snippets with LITERAL escape sequences
        instead of real characters — sometimes single (\\n) and sometimes
        double (\\\\n). When the exact text is absent, try unescaping (and
        then unescaping the result); content that matches after that means
        the intent is clear and the edit is safe with converted text."""
        if candidate in before:
            return candidate
        attempt = candidate
        for _ in range(2):  # single-, then double-escaped forms
            if "\\n" in attempt or "\\t" in attempt:
                attempt = attempt.replace("\\n", "\n").replace("\\t", "\t")
                if attempt in before:
                    return attempt
        return None

    rescue_applied = False
    fixed = _rescue(old_string)
    if fixed is not None and fixed != old_string:
        old_string, rescue_applied = fixed, True
        if "\\n" in new_string:
            # keep the double-escape depth consistent: unescape twice, then
            # one step back so both sides see the same depth
            twice = new_string.replace("\\n", "\n").replace("\\t", "\t")
            twice = twice.replace("\\n", "\n").replace("\\t", "\t") \
                if "\\n" in twice or "\\t" in twice else new_string
            new_string = twice.replace("\n", "\\n") if fixed.count("\n") != twice.count("\n") else twice
    count = before.count(old_string)
    if count == 0:
        snippet = old_string[:120].replace("\n", "\\n")
        raise ToolError(
            f"old_string not found in {path}: {snippet!r}. "
            "Re-read the file and copy the snippet exactly, including whitespace."
        )
    if count > 1 and not replace_all:
        raise ToolError(
            f"old_string occurs {count} times in {path}; either include more "
            "surrounding context to make it unique, or set replace_all=true."
        )
    rel = rel_to_workspace(workspace, p)
    after = before.replace(old_string, new_string) if replace_all else before.replace(
        old_string, new_string, 1
    )
    if apply:
        p.write_text(after, encoding="utf-8")
    return {
        "path": rel,
        "occurrences": count,
        "replacements": count if replace_all else 1,
        **({"rescued": "old_string used literal \\n escapes; matched unescaped"}
           if rescue_applied else {}),
        "diff": truncate(_preview(before, after, rel), 20_000),
    }


def list_dir(workspace: str | Path, path: str = ".", max_entries: int = 500) -> dict:
    """List entries of a directory inside the workspace (dirs first)."""
    p = resolve_path(workspace, path or ".")
    if not p.is_dir():
        raise ToolError(f"Not a directory: {path}")
    dirs: list[str] = []
    files: list[str] = []
    for child in sorted(p.iterdir()):
        name = child.name
        (dirs if child.is_dir() else files).append(name + ("/" if child.is_dir() else ""))
        if len(dirs) + len(files) >= max_entries:
            break
    entries = sorted(dirs) + sorted(files)
    return {
        "path": rel_to_workspace(workspace, p),
        "entries": entries,
        "truncated": len(entries) >= max_entries,
    }


def walk_files(root: Path, max_files: int = 5000) -> list[Path]:
    """Yield files under *root*, skipping ignored directories."""
    out: list[Path] = []
    for path in _walk(root):
        out.append(path)
        if len(out) >= max_files:
            break
    return out


def _walk(root: Path):
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            children = sorted(current.iterdir())
        except OSError:
            continue
        for child in children:
            name = child.name
            if child.is_dir():
                if name in IGNORED_DIRS:
                    continue
                stack.append(child)
            elif child.is_file():
                yield child
