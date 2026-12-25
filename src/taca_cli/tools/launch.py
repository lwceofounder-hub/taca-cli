"""/launch: deterministically build + run the current project's application.

Weak models misread "compile and launch for me", improvise wrong run
commands, or never detach (a GUI app would block the tool loop forever).
This module does the whole job without the model: detect the project kind
by its manifests, run the standard build, spawn the standard entry point
DETACHED (own session, log to ~/.taca/launch/<project>.log) so taca stays
usable while the app runs."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .shell import toolchain_env

BUILD_TIMEOUT = 900          # fresh builds (maven/grandle/cargo) may be slow
_LAUNCH_LOG_DIR = Path.home() / ".taca" / "launch"

# directory names that are never a project itself
_SKIP_DIRS = {".git", ".claude", ".idea", ".vscode", "__pycache__", ".venv",
              "venv", "node_modules", "target", "build", "dist", "bin",
              "obj", "vendor", ".gradle", "out"}

_MANIFESTS = (  # (filename, kind) — checked in order
    ("pom.xml", "maven"),
    ("build.gradle", "gradle"), ("build.gradle.kts", "gradle"),
    ("package.json", "node"),
    ("Cargo.toml", "rust"),
    ("pyproject.toml", "python"), ("setup.py", "python"),
)

_SINGLE_ENTRY = ("main.py", "app.py", "run.py")  # loose python entries


def _java_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*.java")
            if not any(part in _SKIP_DIRS or part.startswith(".") for part in p.parts)]


def _java_files_top(root: Path, max_depth: int = 2) -> list[Path]:
    """Java sources owned by *root* itself (immediately or one level below a
    src/ dir) — NOT sources of java subprojects nested deeper. Depth ≤2 lets
    `src/Main.java` count while `SomeProject/src/impl/Main.java` does not,
    so a workspace that merely CONTAINS a java project stays unclassified
    and detection descends into the real project dir."""
    return [p for p in _java_files(root)
            if len(p.relative_to(root).parts) <= max_depth]


def _classify_dir(d: Path) -> str | None:
    for fname, kind in _MANIFESTS:
        if (d / fname).is_file():
            return kind
    if _java_files_top(d) and not _java_files_top(d.parent):  # java needs no manifest
        return "java"
    if any((d / n).is_file() or (d / "src" / n).is_file() for n in _SINGLE_ENTRY):
        return "python"
    return None


def find_project(workspace: str | Path):
    """The project to launch: the workspace root if it IS a project, else the
    most recently recognized subdirectory. Returns (root, kind) or (None, None)."""
    ws = Path(workspace)
    if not ws.is_dir():
        return None, None
    kind = _classify_dir(ws)
    if kind:
        return ws, kind
    candidates = []
    for d in sorted(p for p in ws.iterdir() if p.is_dir()
                    and not p.name.startswith(".") and p.name not in _SKIP_DIRS):
        k = _classify_dir(d)
        if k:
            try:
                mtime = max(p.stat().st_mtime for p in d.rglob("*") if p.is_file())
            except Exception:
                mtime = d.stat().st_mtime
            candidates.append((mtime, d, k))
    if not candidates:
        return None, None
    candidates.sort(reverse=True)
    return candidates[0][1], candidates[0][2]


def _run(cmd: list, cwd: Path, env: dict, timeout: int = BUILD_TIMEOUT) -> dict:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                              errors="replace", timeout=timeout, env=env)
        return {"exit_code": proc.returncode, "stdout": proc.stdout,
                "stderr": proc.stderr}
    except FileNotFoundError:
        return {"exit_code": -1, "stdout": "", "stderr": f"{cmd[0]} not found"}
    except subprocess.TimeoutExpired:
        return {"exit_code": -1, "stdout": "",
                "stderr": f"{' '.join(cmd[0:1])} timed out after {timeout}s"}


def _usable(prog: str, env: dict) -> str | None:
    """A program that actually WORKS. macOS keeps a stub at /usr/bin/javac
    that `which` FINDS yet only prints "Unable to locate a Java Runtime" —
    so every candidate is gated through its version flag."""
    cand = shutil.which(prog, path=env.get("PATH", ""))
    if cand is None:
        return None
    try:
        proc = subprocess.run([cand, "-version"], capture_output=True,
                              text=True, timeout=60)
        if proc.returncode == 0:
            return cand
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _find_java_main(root: Path) -> str | None:
    pat = re.compile(r"\bstatic\s+(void|strictfp\s+void)\s+main\s*\(")
    pkg = re.compile(r"^\s*package\s+([\w.]+)\s*;")
    for f in _java_files(root):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if pat.search(text):
            m = pkg.search(text)
            return (m.group(1) + "." + f.stem) if m else f.stem
    return None


def _build(root: Path, kind: str, env: dict) -> dict:
    """Compile. Returns {'ok': bool, 'step': str, 'output': str}."""
    def step(name, cmd, timeout=BUILD_TIMEOUT):
        res = _run(cmd, root, env, timeout)
        return {
            "ok": res["exit_code"] == 0,
            "step": name,
            "output": (res["stdout"] + "\n" + res["stderr"]).strip()[-2000:],
        }

    if kind == "maven":
        mvn = shutil.which("mvn", path=env.get("PATH", "")) or (
            str(root / "mvnw") if (root / "mvnw").is_file() else None)
        if mvn is None:
            return {"ok": False, "step": "maven", "output": "mvn not found on PATH"}
        return step("mvn package", [mvn, "-q", "-DskipTests", "package"])
    if kind == "gradle":
        wrapper = root / "gradlew"
        gradle = str(wrapper) if wrapper.is_file() else shutil.which("gradle", path=env.get("PATH", ""))
        if not gradle:
            return {"ok": False, "step": "gradle", "output": "gradle not found"}
        return step("gradle build", [gradle, "-q", "build", "-x", "test"])
    if kind == "node":
        if not (root / "node_modules").is_dir():
            res = step("npm install", ["npm", "install"])
            if not res["ok"]:
                return res
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8", errors="replace"))
        if "build" in (pkg.get("scripts") or {}):
            return step("npm run build", ["npm", "run", "build"])
        return {"ok": True, "step": "install only", "output": ""}
    if kind == "rust":
        if shutil.which("cargo", path=env.get("PATH", "")) is None:
            return {"ok": False, "step": "cargo", "output": "cargo not found"}
        return step("cargo build --release", ["cargo", "build", "--release"])
    if kind == "dotnet":
        if shutil.which("dotnet", path=env.get("PATH", "")) is None:
            return {"ok": False, "step": "dotnet", "output": "dotnet not found"}
        return step("dotnet build", ["dotnet", "build"])
    if kind == "java":
        javac = _usable("javac", env)
        if javac is None:
            return {"ok": False, "step": "javac", "output":
                    "No working javac on PATH (macOS ships a stub that only prints "
                    "\"Unable to locate a Java Runtime\"). Install a JDK first."}
        files = [str(p) for p in _java_files(root)]
        if not files:
            return {"ok": False, "step": "javac", "output": "no .java sources found"}
        chunks = [files[i:i + 100] for i in range(0, len(files), 100)]
        out = ""
        for chunk in chunks:
            res = _run([javac, "-d", "bin", "-encoding", "UTF-8"] + chunk, root, env)
            out += (res["stdout"] + res["stderr"])
            if res["exit_code"] != 0:
                return {"ok": False, "step": "javac", "output": out.strip()[-2000:]}
        return {"ok": True, "step": "javac", "output": ""}
    if kind == "python":
        # nothing to compile; a syntax check catches obvious breakage
        entry = _python_entry(root)
        if entry and entry.suffix == ".py":
            return step("py_compile", [sys.executable, "-m", "py_compile", str(entry)], 120)
        return {"ok": True, "step": "none", "output": ""}
    return {"ok": False, "step": kind, "output": f"unknown kind {kind}"}


def _python_entry(root: Path) -> Path | None:
    for name in _SINGLE_ENTRY:
        if (root / name).is_file():
            return root / name
    for r in ("src", ""):
        for name in _SINGLE_ENTRY:
            cand = root / r / name
            if cand.is_file():
                return cand
    return None


def _spawn(cmd: list, cwd: Path, env: dict, log: Path) -> subprocess.Popen:
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log, "ab")
    return subprocess.Popen(
        cmd, cwd=str(cwd), stdout=handle, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, env=env, start_new_session=True,
    )


def _rust_bin_name(root: Path) -> str | None:
    m = re.search(r'^\s*name\s*=\s*"([^"]+)"', (root / "Cargo.toml").read_text(
        encoding="utf-8", errors="replace"), re.M)
    return m.group(1) if m else None


def launch_project(workspace: str | Path) -> dict:
    """Build then run the current project. NEVER raises: returns a result
    dict with either a launch (pid/log) or an 'error' key."""
    root, kind = find_project(workspace)
    if root is None:
        return {"error": f"No recognized project under {workspace} "
                         "(looked for pom.xml, build.gradle, package.json, Cargo.toml, "
                         "pyproject.toml, setup.py, main/app/run.py, or .java sources)."}
    env = toolchain_env()

    build = _build(root, kind, env)
    if not build["ok"]:
        return {"error": f"BUILD FAILED ({build['step']}):\n{build['output'][-1500:]}",
                "project": root.name, "kind": kind}

    log = _LAUNCH_LOG_DIR / f"{root.name}.log"
    if kind == "java":
        main = _find_java_main(root)
        if main is None:
            return {"error": "no class with `static void main` found", "kind": kind}
        cmd = ["java", "-cp", "bin", main]
    elif kind == "maven":
        jars = sorted((root / "target").glob("*.jar"))
        jars = [j for j in jars if not re.search(r"(sources|javadoc|tests|shaded)", j.name)] or jars
        if not jars:
            return {"error": "mvn package produced no jar in target/", "kind": kind}
        cmd = ["java", "-jar", str(jars[-1])]
    elif kind == "gradle":
        gradlew = root / "gradlew"
        cmd = [str(gradlew) if gradlew.is_file() else "gradle", "run"]
    elif kind == "node":
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8", errors="replace"))
        script = "start" if "start" in (pkg.get("scripts") or {}) else "dev"
        cmd = ["npm", "run", script]
    elif kind == "rust":
        name = _rust_bin_name(root)
        binp = root / "target" / "release" / (name or root.name)
        if binp.is_file():
            cmd = [str(binp)]
        else:
            cmd = ["cargo", "run", "--release"]
    elif kind == "dotnet":
        cmd = ["dotnet", "run", "--no-build"]
    elif kind == "python":
        py = shutil.which("python3", path=env.get("PATH", "")) or sys.executable
        pyproj = root / "pyproject.toml"
        if pyproj.is_file() and "uvicorn" in pyproj.read_text(encoding="utf-8", errors="replace") \
                and (root / "app" / "main.py").is_file():
            cmd = [py, "-m", "uvicorn", "app.main:app", "--port", "8000"]
        else:
            entry = _python_entry(root) or (root / "src" / (root.name.replace("-", "_")) / "main.py")
            if not entry.is_file():
                return {"error": "no entry file (main.py/app.py/run.py) found",
                        "kind": kind, "project": root.name}
            cmd = [py, str(entry)]
    else:
        cmd = None

    if cmd is None:
        return {"error": f"cannot launch kind {kind}", "kind": kind}

    try:
        proc = _spawn(cmd, root, env, log)
    except OSError as exc:
        return {"error": f"could not start {cmd[0]}: {exc}", "kind": kind,
                "project": root.name}
    # a GUI/CLI app that dies in the first second is a failed launch —
    # surface it now instead of a lying "launched"
    time.sleep(1.5)
    if proc.poll() is not None:
        tail = ""
        try:
            tail = log.read_text(errors="replace")[-1200:]
        except OSError:
            pass
        return {"error": f"the app exited immediately (exit {proc.returncode}):\n{tail}",
                "kind": kind, "project": root.name}
    return {
        "project": root.name, "path": str(root), "kind": kind,
        "build": build["step"], "pid": proc.pid, "cmd": cmd, "log": str(log),
    }
