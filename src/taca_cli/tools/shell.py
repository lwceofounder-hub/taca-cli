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


# Toolchain caches that build/restore commands legitimately write outside the
# workspace (dotnet/nuget/npm). Blocking them kills whole build tasks in
# auto-approval; they are package caches, not user data.
_TOOLCHAIN_ALLOW = (
    ".nuget", ".dotnet", ".templateengine", ".cache", ".config", ".npm",
    ".local/share/NuGet", ".local/share/dotnet", "Library/Caches",
    "Library/Application Support",
)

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
        root = Path(workspace).resolve()
    except (OSError, ValueError):
        return False
    if str(resolved).startswith(str(root)):
        return False
    # allowlist: toolchain cache dirs under $HOME stay permitted
    home = Path.home()
    if str(resolved).startswith(str(home)):
        try:
            rel = str(resolved.relative_to(home))
        except ValueError:
            rel = ""
        parts = rel.replace("\\", "/")
        for allow in _TOOLCHAIN_ALLOW:
            if parts == allow or parts.startswith(allow + "/"):
                return False
    return True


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


# Recon/read shortcuts the code tools already cover better (structured, cheap,
# capped). A command made ONLY of these is refused with a pointed redirect.
_FILE_READERS = {"cat", "head", "tail", "less", "more"}
_READ_PROGS = _FILE_READERS | {
    "ls", "find", "pwd", "wc", "echo", "which", "type", "stat", "du", "df",
    "grep", "rg", "awk", "sed", "cut", "sort", "uniq", "tree", "whereis",
    "file", "env", "printenv", "uname",
}
_GIT_READ_SUBS = {"status", "log", "diff", "show", "branch", "remote",
                  "ls-files", "rev-parse", "describe", "tag"}
_NODE_READ = {"--version", "-v", "-v:"}

# -- human-readable command descriptions (approval previews + result lines) --

_GIT_VERBS = {
    "status": "show working-tree status",
    "log": "show commit history",
    "diff": "show file changes",
    "show": "show a commit/object",
    "add": "stage files",
    "branch": "list/create branches",
    "commit": "commit staged changes",
    "push": "PUSH to the remote",
    "pull": "PULL from the remote",
    "fetch": "fetch from the remote",
    "checkout": "switch/restore branch or files",
    "restore": "restore files",
    "stash": "stash changes",
    "clone": "clone a repository",
    "remote": "manage remotes",
    "tag": "list/create tags",
}
_NPM_VERBS = {
    "install": "install dependencies",
    "i": "install dependencies",
    "ci": "clean install dependencies",
    "test": "run the test suite",
    "t": "run the test suite",
    "build": "build the project",
    "start": "start the app (dev)",
    "run": "run a package script",
    "lint": "lint the code",
    "update": "update dependencies",
}
_FILE_VERBS = {
    "cp": "copy", "mv": "move/rename", "rm": "DELETE", "mkdir": "create directory",
    "rmdir": "remove empty directory", "touch": "create empty file",
    "cat": "print file", "head": "print start of", "tail": "print end of",
    "ls": "list", "pwd": "print the working dir", "find": "find files",
    "grep": "search text in", "echo": "print", "tar": "archive/extract",
    "unzip": "extract", "curl": "fetch", "wget": "download", "sed": "stream-edit",
    "chmod": "change permissions of", "tee": "write to", "which": "locate",
    "stat": "show metadata for", "wc": "count in", "env": "print environment",
    "true": "no-op", "false": "no-op (fails)", "sleep": "wait",
}


def _operand_list(seg_words: list) -> str:
    ops = [w for w in seg_words[1:] if not w.startswith("-")]
    return " ".join(ops[:2]) + ("…" if len(ops) > 2 else "")


def _segment_note(seg: str) -> tuple[str, list]:
    """Human note for one command segment + paths it writes."""
    words = seg.split()
    if not words:
        return "", []
    prog = words[0].split("/")[-1]
    writes: list = []
    tail = ""
    # redirections: > f / >> f (incl. attached forms like ">f")
    for m in re.finditer(r"(?:^|\s)(>{1,2})\s*([^\s]+)", seg):
        target = m.group(2)
        writes.append(target)
        tail = (" (then writes " if not tail else "; writes ") + target + (
            ", appending" if m.group(1) == ">>" else "")
    if prog == "git" and len(words) > 1:
        sub = words[1]
        note = _GIT_VERBS.get(sub, f"git {sub}")
        args_text = " ".join(w for w in words[2:] if not w.startswith("-"))
        if args_text:
            note += f" ({args_text[:40]})"
        if sub == "rm":
            note = "delete tracked files" + (" (recursive!)" if "-r" in seg else "")
        if sub in ("commit", "push", "pull", "reset", "rebase", "merge", "checkout", "clean"):
            ops = [w for w in words[2:] if not w.startswith("-")]
            writes.extend(ops[:2])
        return note + tail, writes
    if prog in ("npm", "pnpm", "yarn", "bun"):
        sub = words[1] if len(words) > 1 else ""
        note = f"{prog} "
        note += _NPM_VERBS.get(sub, sub or "(interactive)")
        if sub == "run" and len(words) > 2:
            note += f" '{words[2]}'"
        return note + tail, writes
    if prog in ("rm",):
        ops = [w for w in words[1:] if not w.startswith("-")]
        flags = "".join(w for w in words if w.startswith("-"))
        writes.extend(ops)
        note = f"DELETE {', '.join(ops[:3])}"
        if "R" in flags or "r" in flags:
            note += " (recursive!)"
        if "f" in flags:
            note += " (force)"
        return note + tail, writes
    if prog in _FILE_VERBS:
        ops = [w for w in words[1:] if not w.startswith("-")]
        note = _FILE_VERBS[prog] + ((" " + " ".join(ops[:2]) + ("…" if len(ops) > 2 else "")) if ops else "")
        if prog in ("cp", "mv", "tee", "sed") and len(ops) >= 1:
            writes.extend(ops[-1:])
        if prog == "sed" and "-i" in words:
            note = "edit file(s) in place"
        return note + tail, writes
    # interpreters / compilers: run them as-is
    if prog in ("python", "python3", "pip", "pip3", "node", "npx", "tsc", "cargo",
                "go", "make", "rustc", "javac", "java", "dotnet", "pytest"):
        label = {"python3": "run a Python script" if len(words) > 1 else "run python",
                 "python": "run a Python script" if len(words) > 1 else "run python",
                 "tsc": "typecheck/build with tsc",
                 "cargo": "build/run with cargo",
                 "go": "go toolchain" if prog == "go" else prog,
                 "pytest": "run pytest tests", "pip": "install/package with pip",
                 "pip3": "install/package with pip"}.get(prog, f"run {prog}")
        rest = " ".join(words[1:2]) if words[1:2] else ""
        return f"{label}" + (f" {rest}" if rest else "") + tail, writes
    return f"run `{prog}`" + (f" {words[1]}" if len(words) > 1 else "") + tail, writes


def describe_shell(command: str, max_segments: int = 3) -> str:
    """A one-line, human-readable summary of what a shell command does."""
    segs = _segments(command)
    if not segs:
        return "no-op"
    notes = [_segment_note(s)[0] for s in segs[:max_segments]]
    if len(segs) > max_segments:
        notes.append(f"… (+{len(segs) - max_segments} more steps)")
    return " ; ".join(n for n in notes if n) or "no-op"


def shell_write_paths(command: str) -> list:
    """Paths a shell command writes/moves/deletes, for the approval preview."""
    out: list = []
    for seg in _segments(command):
        for w in _segment_note(seg)[1]:
            w = w.strip("'\"")
            if w:
                out.append(w)
    seen: set = set()
    return [w for w in out if not (w in seen or seen.add(w))][:6]


def _segments(command: str) -> list[str]:
    """Split on shell separators ; && || | (pipelines count as chains)."""
    parts = re.split(r";|&&|\|\||\|", command)
    return [p.strip() for p in parts if p.strip()]


def read_shortcut_note(command: str) -> str | None:
    """Return a redirect note when *command* is a pure read/recon shortcut.

    Redirected: any use of a file reader (cat/head/tail), or a chain of two
    or more read-only programs (git status; git log; ls; node --version …).
    Single quick checks (git status, node --version, ls dist) still pass —
    what's being stopped is reading the project through the shell instead of
    map_project / read_file / grep_search.
    """
    low = command.lower()
    # toolchain detection/repair (dotnet/brew/node/…) is legitimate shell
    # work even when it mixes `which`/`ls`/`cat` — only project-file reading
    # is redirected
    for tc in ("dotnet", "mono ", "csc ", "mcs ", "brew ", "node", "npm",
               "python", "java", "go ", "cargo", "rustc", "gcc", "clang",
               "dotnet-install"):
        if tc in low:
            return None
    segs = _segments(command)
    if not segs:
        return None
    readers = git_reads = chain_reads = 0
    for seg in segs:
        words = seg.split()
        prog = ""
        for tok in words:
            if re.match(r"^[A-Za-z_][\w.=]*$", tok) and "=" not in tok:
                prog = tok
                break
        if not prog:
            return None  # too complex to classify — let it run
        if prog in _FILE_READERS:
            readers += 1
            continue
        if prog == "git" and words[1:]:
            if words[1] in _GIT_READ_SUBS:
                git_reads += 1
            continue
        if prog in _READ_PROGS:
            chain_reads += 1
            continue
        return None  # any real work in the chain → run it as-is
    note = None
    if readers:
        note = "a file reader (%s) — read files with read_file (slices save context)" % (
            "/" + "/".join(sorted(_FILE_READERS))
        )
    elif git_reads + chain_reads >= 2:
        note = "a recon chain of read-only shell commands — orient with map_project, search with grep_search"
    if note:
        return (
            "run_shell refused: this is %s. Use map_project (project structure), "
            "read_file (file contents), grep_search (search/listing) or list_dir "
            "instead — they are structured, capped and do not dump shell output "
            "into the context. Commands that do real work (builds, tests, "
            "installs, git mutations) run normally." % note
        )
    return None

def toolchain_env() -> dict:
    """os.environ with PATH extended by $HOME toolchain dirs, so builds and
    launches work even when the user's terminal PATH lacks the binaries
    (dotnet installs at ~/.dotnet, JDKs under ~/jdk-*, cargo, etc.). Shared
    by run_shell and the /launch command."""
    import glob as _glob
    env = dict(os.environ)
    extra_bins = [
        os.path.expanduser(p) for p in (
            "~/.local/bin", "~/.cargo/bin", "~/go/bin",
            "~/bin", "~/node_modules/.bin",
        )
    ]
    extra_bins += sorted(_glob.glob(os.path.expanduser("~/.dotnet*") + "/"))
    import glob as _g2
    extra_bins += sorted(set(_g2.glob(os.path.expanduser("~/jdk-*") + "/**/bin/", recursive=True)
                             + _g2.glob(os.path.expanduser("~/jdk-*/bin/"))))
    extra_bins += sorted(_glob.glob(os.path.expanduser("~/*toolchain*") + "/bin/"))
    home_nugget = [
        os.path.expanduser("~/dotnet"),  # some install layouts
    ]
    env["PATH"] = ":".join([p for p in (extra_bins + home_nugget) if os.path.isdir(p)]
                           + [env.get("PATH", "")])
    return env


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
    # expose installed toolchains even when the user's terminal PATH lacks
    # them — shared PATH shim (see toolchain_env)
    env = toolchain_env()
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(workdir),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env=env,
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
