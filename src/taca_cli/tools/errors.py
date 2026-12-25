"""scan_errors: run available compilers/linters and normalize diagnostics.

Each diagnostic is normalized to ``file:line:col: severity: [code] message``.
Only tools relevant to the detected project are run (ruff/mypy/python-compile
for Python, tsc for TypeScript, cargo for Rust, go vet for Go).
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from .base import IGNORED_DIRS
from .fs import walk_files

TOOL_TIMEOUT = 180
CHUNK = 100  # files per tool invocation (keeps command lines below ARG_MAX)
MARKER_LIMIT = 10
MAX_DIAGNOSTICS = 500

_PYTHON_EXT = {".py"}
_TS_EXT = {".ts", ".tsx"}
_JAVA_EXT = {".java"}


@dataclass
class Diagnostic:
    file: str
    line: int
    col: int
    severity: str
    code: str
    message: str
    tool: str


# --- parser helpers ---------------------------------------------------------

_FILE_LINE_COL = r"(?P<file>[^:\s][^:]*):(?P<line>\d+)(?::(?P<col>\d+))?"


def parse_ruff(output: str) -> list[Diagnostic]:
    """Parse `ruff check --output-format=concise`: path:line:col: CODE msg."""
    out = []
    for line in output.splitlines():
        m = re.fullmatch(
            _FILE_LINE_COL + r": (?P<code>[A-Z]+[0-9]+) (?P<msg>.*)", line.strip()
        )
        if m:
            out.append(_diag(m, "ruff", "warning"))
    return out


def parse_mypy(output: str) -> list[Diagnostic]:
    """Parse mypy: path:line(:col)?: error|note|warning: msg [code]."""
    out = []
    for line in output.splitlines():
        m = re.fullmatch(
            _FILE_LINE_COL + r": (?P<severity>error|warning|note): (?P<msg>.*)?", line.strip()
        )
        if m:
            msg = m.group("msg") or ""
            code = re.findall(r"\[(\S+)\]$", msg)
            out.append(Diagnostic(
                file=m.group("file"),
                line=int(m.group("line")),
                col=int(m.group("col") or 1),
                severity="error" if m.group("severity") == "error" else "warning",
                code=code[0] if code else "",
                message=re.sub(r"\s*\[\S+\]$", "", msg),
                tool="mypy",
            ))
    return out


def parse_python_compile(output: str, workspace: Path) -> list[Diagnostic]:
    """In-process syntax check of Python sources (compileall equivalent)."""
    out = []
    for path in walk_files(workspace):
        if path.suffix not in _PYTHON_EXT:
            continue
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            compile(source, str(path), "exec")
        except SyntaxError as exc:
            out.append(Diagnostic(
                file=str(path.relative_to(workspace)) if path.is_relative_to(workspace) else str(path),
                line=exc.lineno or 1,
                col=exc.offset or 1,
                severity="error",
                code="SyntaxError",
                message=exc.msg,
                tool="python-compile",
            ))
    return out


def parse_tsc(output: str) -> list[Diagnostic]:
    """Parse `tsc --noEmit --pretty false`: path:line:col - error TSxxxx: msg."""
    out = []
    for line in output.splitlines():
        m = re.fullmatch(
            _FILE_LINE_COL + r" - (?P<severity>error|warning)(?: (?P<code>TS\d+))?"
            r"(?:: (?P<msg>.*))?",
            line.strip(),
        )
        if m:
            out.append(Diagnostic(
                file=m.group("file"),
                line=int(m.group("line")),
                col=int(m.group("col") or 1),
                severity=m.group("severity"),
                code=m.group("code") or "",
                message=(m.group("msg") or "").replace(f"{m.group('code')}: ", ""),
                tool="tsc",
            ))
    return out


def parse_cargo_short(output: str) -> list[Diagnostic]:
    """Parse `cargo check --message-format=short`: path:line:col: error[E0..]: msg."""
    out = []
    for line in output.splitlines():
        m = re.fullmatch(
            _FILE_LINE_COL + r": (?P<severity>\w+)(?:\[(?P<code>[^\]]+)\])?: (?P<msg>.*)",
            line.strip(),
        )
        if m:
            out.append(_diag(m, "cargo", m.group("severity") or "error"))
    return out


def parse_go_vet(output: str) -> list[Diagnostic]:
    """Parse `go vet ./...`: path:line(:col)?: msg."""
    out = []
    for line in output.splitlines():
        m = re.fullmatch(_FILE_LINE_COL + r": (?P<msg>.*)", line.strip())
        if m:
            out.append(Diagnostic(
                file=m.group("file"),
                line=int(m.group("line")),
                col=int(m.group("col") or 1),
                severity="error",
                code="",
                message=m.group("msg"),
                tool="go vet",
            ))
    return out


def parse_javac(output: str) -> list[Diagnostic]:
    """Parse javac diagnostics: path:line(:col)?: error|warning: msg, with an
    optional trailing `[bracket]` note (javac warning tags) kept as code."""
    out = []
    for line in output.splitlines():
        m = re.fullmatch(
            _FILE_LINE_COL + r": (?P<severity>error|warning): (?P<msg>.*?)"
            r"(?: \[(?P<code>[^\]]+)\])?",
            line.strip(),
        )
        if m:
            out.append(_diag(m, "javac", m.group("severity")))
    return out


def _java_home_javac() -> str | None:
    home = os.environ.get("JAVA_HOME", "")
    if home:
        cand = os.path.join(home, "bin", "javac")
        if os.path.isfile(cand):
            return cand
    return None


def _javac_usable() -> str | None:
    """A javac that actually works. macOS keeps an OS stub at /usr/bin/javac
    that `which` FINDS yet only prints "Unable to locate a Java Runtime" and
    exits 1 — treating the stub as a toolchain made scan_errors report 0
    errors on an una-verified project (user hit 2026-12-25). `-version` is
    the disambiguator: the stub answers like the real thing except exit 0."""
    cand = shutil.which("javac") or _java_home_javac()
    if cand is None:
        return None
    try:
        proc = subprocess.run([cand, "-version"], capture_output=True, text=True, timeout=60)
        if proc.returncode == 0:
            return cand
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _diag(m: re.Match, tool: str, severity: str) -> Diagnostic:
    return Diagnostic(
        file=m.group("file"),
        line=int(m.group("line")),
        col=int(m.group("col") or 1),
        severity=severity,
        code=m.group("code") or "",
        message=m.group("msg") or "",
        tool=tool,
    )


# --- runners ----------------------------------------------------------------


def _run(cmd: list[str], cwd: Path, env: dict | None = None) -> str:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                              errors="replace", timeout=TOOL_TIMEOUT, env=env)
        return (proc.stdout or "") + "\n" + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError) as exc:
        return f"{type(exc).__name__}: {exc}"


def parse_generic_lines(output: str, tool: str) -> list:
    """Loose parser for build-tool output: flag 'error'-marked lines as
    diagnostics so a failing build shows up in scan_errors results."""
    out: list = []
    for ln in output.splitlines():
        low = ln.lower()
        if ("error" in low or "failed" in low) and len(ln.strip()) > 12:
            out.append({"file": "", "line": 0, "severity": "error",
                        "message": ln.strip()[:300], "tool": tool})
    return out[:200]


def _chunked_text_paths(paths: list[Path]) -> list[list[str]]:
    return [[str(p) for p in paths[i:i + CHUNK]] for i in range(0, len(paths), CHUNK)]


def _find_marker_roots(root: Path) -> dict[str, list[Path]]:
    markers: dict[str, list[Path]] = {}
    stack = [root]
    while stack and sum(len(v) for v in markers.values()) <= MARKER_LIMIT:
        current = stack.pop()
        for child in sorted(current.iterdir(), reverse=True):
            if child.is_dir():
                if child.name in IGNORED_DIRS:
                    continue
                stack.append(child)
            elif child.is_file():
                bucket = None
                if child.name in ("pyproject.toml", "setup.py", "setup.cfg"):
                    bucket = "python"
                elif child.name == "tsconfig.json":
                    bucket = "ts"
                elif child.name == "Cargo.toml":
                    bucket = "rust"
                elif child.name == "go.mod":
                    bucket = "go"
                elif child.name.endswith(".csproj") or child.name.endswith(".sln"):
                    bucket = "dotnet"
                elif child.name == "package.json":
                    bucket = "node"
                elif child.name in ("pom.xml", "build.gradle", "build.gradle.kts",
                                    "settings.gradle", "settings.gradle.kts"):
                    bucket = "java-build"
                if bucket:
                    markers.setdefault(bucket, []).append(current)
    return markers


def scan_errors(
    workspace: str | Path,
    root: str = ".",
    max_files: int = 2000,
) -> dict:
    """Walk *root*, detect projects, run available toolchains, gather diagnostics."""
    base = Path(workspace).resolve()
    scan_root = Path(root).resolve(strict=False) if Path(root).is_absolute() else base / root
    if not scan_root.is_dir():
        raise FileNotFoundError(f"scan root is not a directory: {root}")

    files = walk_files(scan_root, max_files=max_files)
    diagnostics: list[Diagnostic] = []
    tools_run: list[str] = []
    files_skipped = max(0, len(files) - max_files)

    py_files = [f for f in files if f.suffix in _PYTHON_EXT]
    ts_files = [f for f in files if f.suffix in _TS_EXT]
    java_files = [f for f in files if f.suffix in _JAVA_EXT]
    markers = _find_marker_roots(scan_root)

    # Python: ruff, then mypy if configured, always syntax-check via compile().
    if shutil.which("ruff") and py_files:
        parser = parse_ruff
        for chunk in _chunked_text_paths(py_files):
            diagnostics += parser(_run(["ruff", "check", "--output-format", "concise", *chunk], scan_root))
        tools_run.append("ruff")
    else:
        diagnostics += parse_python_compile("", scan_root)
        tools_run.append("python-compile")
    if shutil.which("mypy") and (markers.get("python") or py_files):
        first = (markers.get("python") or [scan_root])[:MARKER_LIMIT]
        for marker_dir in first:
            diagnostics += parse_mypy(_run(["mypy", "--no-error-summary", "."], marker_dir))
        tools_run.append("mypy")

    # TypeScript
    if tsconfig_dirs := markers.get("ts"):
        if ts_files and shutil.which("tsc"):
            for marker_dir in tsconfig_dirs[:MARKER_LIMIT]:
                diagnostics += parse_tsc(_run(["tsc", "--noEmit", "--pretty", "false"], marker_dir))
            tools_run.append("tsc")

    # Rust
    if (cargo_dirs := markers.get("rust")) and shutil.which("cargo"):
        for marker_dir in cargo_dirs[:MARKER_LIMIT]:
            diagnostics += parse_cargo_short(_run(["cargo", "check", "--message-format", "short"], marker_dir))
        tools_run.append("cargo")

    # C#/.NET: dotnet build per solution/project dir
    if (dotnet_dirs := markers.get("dotnet")) and (shutil.which("dotnet") or os.path.isdir(os.path.expanduser("~/.dotnet"))):
        env = dict(os.environ)
        extra = os.path.expanduser("~/.dotnet")
        env["PATH"] = extra + os.pathsep + env.get("PATH", "")
        for marker_dir in dotnet_dirs[:MARKER_LIMIT]:
            for marker_file in sorted(marker_dir.glob("*.csproj")):
                diagnostics += parse_dotnet_build(_run(
                    ["dotnet", "build", str(marker_file)], marker_dir, env=env))
            tools_run.append("dotnet")

    # Node: package.json scripts (build/test) if npm is present
    if (node_dirs := markers.get("node")) and shutil.which("npm"):
        for marker_dir in node_dirs[:MARKER_LIMIT]:
            out = _run(["npm", "run", "build", "--silent"], marker_dir)
            if "error" in out.lower():
                diagnostics += parse_generic_lines(out, "npm-build")
            tools_run.append("npm-build")

    # Go
    if (go_dirs := markers.get("go")) and shutil.which("go"):
        for marker_dir in go_dirs[:MARKER_LIMIT]:
            diagnostics += parse_go_vet(_run(["go", "vet", "./..."], marker_dir))
        tools_run.append("go vet")

    # Java: javac compile of every .java source (chunks keep ARG_MAX safe).
    # -sourcepath lets javac also pull in cross-file dependencies; -d goes to
    # a throwaway dir. Build-tool projects (maven/gradle markers) get their
    # real tool when installed; javac still catches plain syntax/type errors.
    # NO toolchain at all → one loud diagnostic telling the agent to surface
    # the missing JDK instead of improvising (user hit 2026-12-25: an agent
    # left build commands pasted INTO Main.java).
    if java_files:
        javac = _javac_usable()
        if javac:
            import tempfile
            for chunk in _chunked_text_paths(java_files):
                with tempfile.TemporaryDirectory() as td:
                    diagnostics += parse_javac(_run(
                        [javac, "-d", td, "-encoding", "UTF-8",
                         "-sourcepath", str(scan_root), *chunk], scan_root))
            tools_run.append("javac")
        else:
            diagnostics.append(Diagnostic(
                file="", line=0, col=1, severity="error", code="javac",
                message="No Java toolchain found — install a JDK yourself via "
                        "run_shell (web_search the official JDK tarball, curl into "
                        "$HOME/jdk-17, extract; taca exposes it on PATH), verify with "
                        "'javac -version', then build. Do NOT write build/run commands "
                        "into .java files.",
                tool="javac",
            ))
            tools_run.append("javac")
        # maven builds when a pom and mvn are both present (offline-ish: -q,
        # no explicit network plugins beyond defaults; failures parse loose).
        if (java_dirs := markers.get("java-build")) and shutil.which("mvn"):
            for marker_dir in java_dirs[:MARKER_LIMIT]:
                out = _run(["mvn", "-q", "compile"], marker_dir)
                if "error" in out.lower() or "fail" in out.lower():
                    diagnostics += parse_generic_lines(out, "mvn-compile")
                tools_run.append("mvn-compile")

    def norm(d: Diagnostic) -> dict:
        data = asdict(d)
        try:
            data["file"] = str((scan_root / d.file).resolve(strict=False).relative_to(scan_root))
        except ValueError:
            pass  # absolute external path — keep
        return data

    normalized = [norm(d) for d in diagnostics][:MAX_DIAGNOSTICS]
    errors = sum(1 for d in normalized if d["severity"] == "error")
    warnings = len(normalized) - errors
    return {
        "root": str(scan_root),
        "files_scanned": len(files),
        "files_scanned_complete": files_skipped == 0,
        "tools_run": tools_run,
        "error_count": errors,
        "warning_count": warnings,
        "truncated": len(diagnostics) > MAX_DIAGNOSTICS,
        "diagnostics": normalized,
    }
