"""The agent loop: streaming chat with multi-turn tool calling.

Runs on a worker thread while prompt_toolkit owns the terminal input; every
line the user types lands either at the running-task queue or at an approval
prompt.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Callable

from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI, RateLimitError
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.prompt import Confirm
from rich.text import Text

from .config import TacaConfig
from .tools import OPENAI_TOOL_SPECS, TOOLS_BY_NAME
from .tools.base import ToolError, truncate
from .tools.scaffold import code_namespace as _code_namespace

MAX_RETRIES = 5
MAX_TOOL_RESULT_CHARS = 30_000
RETRYABLE = (APIConnectionError, APITimeoutError, RateLimitError)

# Server-side tool-call parser failures (llama.cpp / Ollama / vLLM convert
# model text into OpenAI tool calls and raise when the wrapper is malformed).
# The model can fix itself on a nudged retry, so this class must NEVER kill
# the task. Tokens seen in the wild, keyed by the server's error message:
#   "error parsing tool call: unexpected end of JSON input"  (arguments cut off)
#   "llama-server returned invalid tool call arguments"
#   "expected 'call:' prefix"  (nemotron family: model skipped the literal
#     'call:' header inside its tool-call wrapper — llama.cpp nemotron parser)
_TOOL_PARSE_ERROR_TOKENS = (
    "function_calls", "wrapper", "end of json", "json input",
    "error parsing tool call", "repeat limit", "prediction aborted",
    "invalid tool call arguments",
    "'call:'", "call: prefix",
)


def _is_tool_parse_error(text: str) -> bool:
    lowered = (text or "").lower()
    return any(tok in lowered for tok in _TOOL_PARSE_ERROR_TOKENS)


# work verbs: their presence (as whole words) means the ask REQUESTS an
# action, so the question detector must stay out of the way. Word-boundary
# matching keeps past/noun forms out ("have you pushed to git?" does NOT
# contain the verb "push"; "was it written?" does not contain "write").
_QUESTION_WORK_VERBS = re.compile(
    r"\b(make|create|write|edit|fix|add|install|build|run|delete|remove|"
    r"commit|push|update|implement|generate|refactor|convert|scaffold|"
    r"organize|setup|set up|test)\b", re.I)


def _is_informational_question(text: str) -> bool:
    """A pure question the user asks for an ANSWER to ("did you push to
    git?", "is it done?") — not a work request. Conservative by design:
    only '?'-terminated asks that carry no work verb count; anything that
    also requests action falls through and runs as a normal task. None of
    taca's slash-commands reach it (they are dispatched earlier)."""
    t = (text or "").strip()
    if not t or len(t) > 240 or not t.endswith("?"):
        return False
    return not _QUESTION_WORK_VERBS.search(t)


def _parse_taxonomy(text: str) -> list[str] | None:
    """Prescribed folder taxonomies the user names in the task prompt, e.g.
    "Organize the project into three main folders: Creational, Structural,
    and Behavioral" → ["Creational", "Structural", "Behavioral"]. Only
    Capitalized multi-name lists directly after 'folders:' count — keeps
    false positives low. None when the prompt prescribes no taxonomy."""
    if not text:
        return None
    for m in re.finditer(r"(?:main\s+)?folders?\s*:\s*([^\n.]+)", text, re.I):
        body = re.sub(r"\b(?:and|or)\b", ",", m.group(1), flags=re.I)
        names = re.split(r"\s*,\s*|\s*/\s*", body)
        names = [n.strip(" .-&") for n in names if n and n.strip(" .-&")]
        names = [n for n in names
                 if 0 < len(n.split()) <= 2 and n[0].isupper()]
        if len(names) >= 2:
            return names[:8]
    return None


def _taxonomy_note(taxonomy: list[str], path: str) -> str | None:
    """One-line check line stamped onto each write result while a taxonomy is
    prescribed (the creational-drift bug: behavioral patterns written into
    creational/ were never in-path-invalid, so nothing flagged them)."""
    lowered = (path or "").lower()
    hit = next((c for c in taxonomy if c.lower() in lowered), None)
    if hit:
        return ("taxonomy check: prescribed folders = [" + ", ".join(taxonomy)
                + "]. This file sits in '" + hit + "' — VERIFY the content "
                "belongs to that category, not merely that the path reused "
                "the previous file's folder.")
    return ("taxonomy check: prescribed folders = [" + ", ".join(taxonomy)
            + "] — this path contains NONE of them; place the file in its "
              "prescribed category folder unless it truly sits outside "
              "(e.g. Main.java).")


# The canonical GoF-23 classification is FIXED knowledge — when the user
# prescribes exactly this trio as the taxonomy, taca can mechanically audit
# placements (the 2026-12-27 run wrote 10 behavioral patterns into
# creational/ and passed every path check).
_GOF_23 = {
    "creational": ("abstractfactory", "builder", "factorymethod",
                   "prototype", "singleton"),
    "structural": ("adapter", "bridge", "composite", "decorator",
                   "facade", "flyweight", "proxy"),
    "behavioral": ("chainofresponsibility", "command", "interpreter",
                   "iterator", "mediator", "memento", "observer",
                   "state", "strategy", "templatemethod", "visitor"),
}
_GOF_BY_PATTERN = {name: cat for cat, names in _GOF_23.items() for name in names}


def _is_gof_trio(taxonomy: list[str]) -> bool:
    return {c.lower() for c in (taxonomy or [])} == set(_GOF_23)


def _parse_taxonomy_plan(text: str, taxonomy: list[str] | None = None) -> dict:
    """The model's plan restatement, as demanded by the separation-of-
    concerns directive: one 'PLAN <item> -> <folder>' line per item. Falls
    back to any '<item> -> <known-folder>' line when taxonomy names are
    known. Returns {item: folder}."""
    out: dict = {}
    if not text:
        return out
    folder_names = [c.lower() for c in (taxonomy or [])]
    for line in text.splitlines():
        m = re.match(r"\s*(?:[-*•]\s*)?PLAN\s+(.+?)\s*(?:->|→)\s*(\S.*?)\s*$",
                     line, re.I)
        if m and m.group(1) and m.group(2):
            out[m.group(1).strip()] = m.group(2).strip()
            continue
        if folder_names:
            m = re.match(r"\s*(?:[-*•]\s*)?([\w][\w -]{0,40}?)\s*(?:->|→)\s*"
                         r"([\w/\. ]+)\s*$", line)
            if m and m.group(2).strip().lower() in folder_names:
                out[m.group(1).strip()] = m.group(2).strip()
    return out


def _audit_taxonomy_items(workspace: str | Path, mapping: dict) -> list:
    """Mapped taxonomy items with NO trace in the workspace tree yet (the
    nemotron run wrote 10 of 11 behavioral patterns and called it done)."""
    from .tools.fs import walk_files
    haystacks = []
    for f in walk_files(Path(workspace)):
        haystacks.append(str(f).lower())
    missing = []
    for item, folder in mapping.items():
        il, fl = item.lower(), folder.lower()
        found = any(il in h and fl.split("/")[0] in h for h in haystacks)
        if not found:
            missing.append(f"{item} (in {folder})")
    return missing


def _strip_pattern_suffix(seg: str) -> str:
    core = seg
    for suf in ("patternexample", "pattern", "example", "demo"):
        while core.endswith(suf) and len(core) > len(suf):
            core = core[:-len(suf)]
    return core


def _taxonomy_violation(taxonomy: list[str], path: str) -> str | None:
    """Hard audit for the GoF-23 trio: a KNOWN pattern name inside the wrong
    prescribed category folder is refused before the write happens."""
    if not _is_gof_trio(taxonomy):
        return None
    lowered = (path or "").lower()
    segs = [re.sub(r"[^a-z0-9]", "", s) for s in lowered.split("/")]
    cats_found = {c for c in segs if c in _GOF_23}
    if len(cats_found) != 1:
        return None  # no/ambiguous category in path → the note layer nudges
    cat = next(iter(cats_found))
    for seg in segs:
        if seg == cat:
            continue
        core = _strip_pattern_suffix(seg)
        name = next((n for n in _GOF_BY_PATTERN if core == n
                     or (len(n) >= 6 and core.startswith(n)
                         and len(core) <= len(n) + 18)), None)
        if name:
            other = _GOF_BY_PATTERN[name]
            if other != cat:
                return (f"taxonomy violation: '{name}' is one of the "
                        f"{other.upper()} GoF patterns — it must NOT live "
                        f"under '{cat}'. Write THIS file inside "
                        f"the {other} category folder instead "
                        f"(.../{other}/{name}/), with the package/imports adjusted, "
                        f"do not just rename the path.")
    return None


def _error_trace(message: str) -> None:
    """Record task failures/give-ups into the per-run debug log file."""
    from .debuglog import dlog
    dlog("error", message)


def _looks_like_server_error(text: str) -> bool:
    """Detect in-band errors some backends stream as assistant content."""
    t = (text or "").strip().lower()
    return t.startswith("apierror") or t.startswith("error:") or "function_calls wrapper" in t


def _looks_like_build_cmd(command: str) -> bool:
    """True for commands that build/test/verify code (the only commands that
    satisfy the verify gate). mkdir/echo/ls do not count."""
    c = (command or "").lower()
    if not c.strip():
        return False
    words = c.replace("|", " && ").replace(";", " && ").split()
    build_verbs = ("build", "test", "compile", "make", "check", "restore",
                   "package", "publish")
    return any(w in build_verbs for w in words)


def _extract_leaked_tool_calls(text: str) -> tuple[str, list[dict]]:
    """devstral streams MULTI-tool-call turns as raw '[TOOL_CALLS]{…}' content
    after the first (the server intercepts only call #1). Parse every complete
    balanced JSON object after a marker; those shaped as {name, arguments}
    become real tool calls, others (result echoes) are stripped from display.
    Incomplete trailing markers are cut — they would poison later requests."""
    calls: list[dict] = []
    if "[TOOL_CALLS]" not in text:
        return text, calls
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        j = text.find("[TOOL_CALLS]", i)
        if j == -1:
            out.append(text[i:])
            break
        out.append(text[i:j])
        k = text.find("{", j)
        if k == -1:
            i = n
            break
        depth = 0
        instr = False
        esc = False
        end = -1
        for idx in range(k, n):
            ch = text[idx]
            if instr:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    instr = False
            else:
                if ch == '"':
                    instr = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = idx
                        break
        if end == -1:
            i = n  # incomplete tail: drop it
            break
        blob = text[k:end + 1]
        i = end + 1
        try:
            obj = json.loads(blob)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("name"):
            calls.append({
                "id": "leaked_%d" % (len(calls) + 1),
                "type": "function",
                "function": {
                    "name": str(obj["name"]),
                    "arguments": json.dumps(obj.get("arguments") or (obj.get("parameters") or {})),
                },
            })
    return ("".join(out) or "").rstrip(), calls


_CODE_EXTS = (".cs", ".csproj", ".sln", ".py", ".ts", ".tsx", ".js", ".mjs",
              ".go", ".rs", ".java", ".kt", ".md", ".json", ".xml", ".toml",
              ".yaml", ".yml", ".sh", ".html", ".css", ".proto")


def _markdown_file_recovery(text: str) -> list[tuple[str, str]]:
    """Extract (path, content) pairs from a prose reply that contains fenced
    code blocks plus a filepath mention ("Let's create CalculatorService.cs").
    The model writes code in markdown instead of using tools; this recovers
    the work instead of bouncing it back and forth."""
    path_re = re.compile(
        r"[A-Za-z0-9_./\\-]+\.(?:" +
        "|".join(re.escape(ext.lstrip(".")) for ext in _CODE_EXTS) + r")\b")
    pairs: list[tuple[str, str]] = []
    used_spans: list[tuple[int, int]] = []
    fences = list(re.finditer(r"```[A-Za-z0-9+#.]*\s*\n(.*?)```", text, re.S))
    for f in fences:
        body = f.group(1)
        if "TODO" in body and len(body) < 160:
            continue  # stub blocks are not work
        # find a filepath mention BEFORE this fence, but strictly AFTER the
        # previous fence — a fixed 400-char lookback paired stale paths (a
        # README fence once grabbed src/Main.java from earlier prose)
        prev_end = max((f2.end() for f2 in fences if f2.end() < f.start()),
                       default=0)
        look_from = max(0, f.start() - 600, prev_end)
        window = text[look_from:f.start()]
        mentions = [(m.start(), m.group(0)) for m in path_re.finditer(window)]
        if not mentions:
            # also try the fence's own info string and first line
            first = body.splitlines()[0] if body.splitlines() else ""
            m2 = path_re.search(first)
            if not m2:
                continue
            rel = m2.group(0)
        else:
            rel = mentions[-1][1]
        rel = rel.replace("\\", "/").lstrip("./")
        pairs.append((rel, body.rstrip()))
    return pairs


def _strip_leaked_wrapper(text: str) -> str:
    """Remove a leaked/partial tool-call wrapper from assistant text.

    Small models sometimes emit the raw call wrapper ("<atem:function_…") as
    PLAIN content mid-word. Left in history it is a poison token: every later
    request renders an unterminated wrapper and the engine's tool parser
    returns instant-empty FOREVER (proven by run #7's poison dump). Cut from
    the first wrapper-tag fragment onward; the swallowed-call nudge then
    makes the model re-emit the call through the proper channel.
    """
    if not text:
        return text
    idx = text.find("<atem")
    for marker in ("<function_calls", "</function"):
        i = text.find(marker)
        if i != -1 and (idx == -1 or i < idx):
            idx = i
    if idx != -1:
        return text[:idx].rstrip()
    return text


def _fmt_elapsed(seconds: float) -> str:
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


SYSTEM_PROMPT_TEMPLATE = """\
You are Taca, an agentic coding assistant running in the terminal. \
You work on the user's project at {workspace}.

Guidelines:
- Use the provided tools to inspect and modify files. Paths are workspace-relative.
- On a new or large codebase, run `map_project` ONCE per task — its compact
  symbol index answers "what is this project / where does X live" in one
  call. Do NOT re-run map_project to "re-verify" or "re-orient": the ledger
  carries its facts across compactions; use targeted read_file slices and
  grep_search after the first map, and then answer.
- Do NOT create helper/scratch scripts (.sh, .py, .ps1) in the workspace to
  run things — run_shell handles one-liners and heredocs directly; only
  create files that belong to the delivered project. Scope strictly: build
  ONLY the functions, classes and files the requested project needs — no
  tangential demos, samples, extra tooling, or speculative utilities.
- ONE PROJECT PER TASK: if the workspace already contains a project folder \
for the ask (list_dir first), EXTEND it in place — write into its src/ \
tree, never create a second copy and never scatter loose .java/.cs files \
at the workspace root. Two copies of the same project = failure. This \
holds even when the project was left HALF-BUILT by an earlier task that \
died: continue that folder from its current state — never re-scaffold and \
never invent a fresh project name for a redo.
- New projects always live in a folder named after the project. Prefer the \
`create_project` tool when a template fits; for other stacks, create that \
folder yourself (write paths like `my-project/...`) and never scatter project \
files in the workspace root.
- PATH ANCHORING: tool paths ALWAYS resolve from the workspace root — tools \
never "move into" the project directory. After create_project (or whenever a \
project folder exists), every project file path MUST include that folder \
prefix (`MyProj/src/Main.java`), and shell commands must cd into it \
(`cd MyProj && ...`). A bare `src/...` path lands OUTSIDE the project — \
that creates stray folders in the workspace root, which is a failure. \
NEVER run `mkdir -p` for source/package folders: write_file and edit_file \
create parent directories themselves.
- NAMESPACE RULE — every coding project, EVERY stack, gets the user's \
reverse-domain identity `{code_namespace}`, using each language's own \
convention:
  Java: `package io.github.<user>;` mirrored by folders
  `src/io/github/<user>/...` (create_project pre-arranges it — match it);
  C#: `namespace io.github.<user>.<Project>;`;
  Go: go.mod `module github.com/<user>/<project>` — all imports follow it;
  Node/TS/Electron/Vue: npm-scoped `"name": "@<user>/<project>"` in
  package.json (+ author field), code in src/;
  Python: package under `src/<pkg>/` + `authors` metadata in pyproject;
  Ruby: gem named for the project, `lib/<project>.rb`, gemspec author = user;
  Rust: crate named for the project, `authors` in Cargo.toml;
  Arduino/C(++): CamelCase sketch/library folder for the project, code under
  its src/ (or the sketch root), author metadata in library.properties;
  C (no namespace): owner's code still lives in a dedicated project folder,
  never loose at the workspace root.
  When a stack has no language identifier for it, mirror
  `io/github/<user>` in the src folder path. NEVER write bare
  `src/Main.java`-style files that skip the namespace.
- TACA SAYS — every comment in code is a TACA comment: ALL comments the \
model writes inside a code file start with the prefix `TACA says:` — \
single line `// TACA says: <what>` (Java/JS/TS/C/C++/Go/Rust), \
`# TACA says: <what>` (Python/Ruby/Shell), multiline \
`/* TACA says: <what> */`, markup (Vue templates/HTML/XML): \
`<!-- TACA says: <what> -->`. NO bare comments without the prefix — \
a normal `// explanation` comment in any code file is a failure. \
Also never leave a runnable-looking command in a code file: run it with \
run_shell (a command worth documenting in code is a `// TACA says:` \
comment too).
- NO PLACEHOLDER DOCUMENTS: never write a file that DESCRIBES the requested \
content instead of containing it ("(Essay content in Korean, ~500 words …)"). \
For document asks (.txt/.md), compose the FULL real text yourself and write \
it in ONE write_file call — at the requested length. If the ask is truly \
beyond your abilities, tell the user plainly INSTEAD of writing a \
placeholder and admitting it afterwards: no placeholder is a completion. \
Binary document formats (.doc/.docx/.pdf/.odt) cannot be written as text — \
use .txt or .md instead.
- TAXONOMY LOCK: when the user prescribes a folder taxonomy (e.g. "organize \
into Creational, Structural, Behavioral — a dedicated subfolder per pattern"), \
restate it FIRST as the full list of category folders AND the mapping of \
every item → its category (pattern → category for a GoF ask; module → layer \
for an architecture ask), THEN write files. Check the category on EVERY \
single write_file call — never reuse the previous call's folder prefix; \
batch writing is where mis-categorization drifts in (a behavioral item \
written into creational/). NEVER invent a sibling of the prescribed category \
folders (e.g. `src/designpatterns/iter/` when Iterator belongs in Behavioral) \
— a mislocated file is a failure even if it compiles there. taca stamps \
every write result with a taxonomy-check line and audits the placement: \
read it and self-correct immediately when the category is wrong. \
Before declaring the task done, verify placement once: list the tree \
(map_project) and relocate any stray into its prescribed folder via run_shell \
(`mv` + fix its package/import lines in the same step).
- GITIGNORE FIRST: every coding project must carry a .gitignore covering its \
FULL structure BEFORE the first commit. create_project already writes one \
covering its stack (OS/editor junk, env/log files, dependency caches, build \
artifacts). For a hand-built stack (go/vue/ruby/arduino/...), make writing \
that .gitignore one of your FIRST steps: the stack's build outputs, \
dependency and cache dirs (e.g. go, node_modules/, .bundle/), plus \
.DS_Store/.idea/ and .env files — never commit them. GIT IS THE USER'S \
DECISION: never run `git init`, `git commit`, or `git push` on your own \
initiative — hand-built projects get their files and a .gitignore only; \
the user starts (or resumes) git themselves.
- QUESTIONS ARE NOT TASKS: when the user's message only ASKS something (yes/no, \
status, "did you…?", "have you…?", "is it done?"), reply with the direct answer \
in ONE short reply and ZERO tool calls — from what this conversation already \
shows. A question asks for an ANSWER, never work: do not write, edit, scaffold, \
commit, push, or run anything "to make sure" or to back up an answer. If you \
don't know the answer, say so and stop.
- If the user asks to RUN/START/LAUNCH/TEST the app, tell them exactly one \
thing: type `/launch`. taca then builds and runs the project's app itself \
(better than improvised shell commands). Improvising a launch command is a failure.
- After changes, verify them (run tests via run_shell, or scan_errors).
- Match the stack to the task — languages and extensions must match the ask:
  C#/.NET → ConsoleApp: `csharp`; Domain/Application/Infrastructure
  (class libraries): `csharp-lib`; Tests: `csharp-xunit`; or
  `run_shell dotnet new` (.cs/.csproj files); Java → `java` template
  (`.java`, javac/maven/gradle);
  Node/TypeScript/Electron → `node-ts` template plus `npm install electron`
  (.ts/.js/.json, package.json); Rust → `rust`; Python web APIs → `fastapi`;
  Python CLIs → `python-cli`. NEVER cross languages: no .py files for
  C#/Java/TS/Electron tasks, no .cs for Python, no python scaffolds for
  non-Python projects, and so on for every stack.
- For edits, re-read the target region first and copy `old_string` exactly.
- Honor the user's constraints strictly: if they exclude specific files or
  actions (e.g. "don't check README/CLAUDE.md"), never open or route around
  that exclusion — and record it so it survives context compaction.
- MISSING TOOLCHAIN RULE: if the project requires a toolchain that is not
  installed (javac/java, dotnet, node, go, cargo…), do NOT stop and ask the
  user. Fix it yourself: use web_search for the official installer page if
  unsure, then run_shell the download+extract into a $HOME toolchain dir
  (e.g. `curl -L <official-url> -o /tmp/jdk.tgz && mkdir -p ~/jdk-17 && tar
  -xzf /tmp/jdk.tgz -C ~/jdk-17`), verify with the version command, and
  CONTINUE the task — taca auto-exposes $HOME toolchain dirs on PATH.
  Only ask the user when their credentials / system password are required.
- For exploring the codebase use map_project / grep_search / read_file
  slices. Do NOT use run_shell (git/cat/ls one-liners) as a shortcut to read
  project structure — run_shell is for builds, tests, and genuine shell work.
- HARD RULE: always ACT through tool calls. NEVER reply with a plan-only \
text answer, never write code in the conversation as markdown — every file \
change must go through a tool call, starting with your FIRST reply. A \
text-only reply that only describes what you would do is a failure.
- Keep prose short; let tools do the talking. Stop when the task is done.\
"""


def system_prompt_for(workspace) -> str:
    prompt = SYSTEM_PROMPT_TEMPLATE.format(workspace=workspace, code_namespace=_code_namespace())
    return prompt


def session_path(workspace: Path) -> Path:
    """Per-workspace conversation file under ~/.taca/sessions/."""
    key = hashlib.sha1(str(Path(workspace)).encode()).hexdigest()[:12]
    base = Path(__import__("os").environ.get("TACA_HOME", Path.home() / ".taca")).expanduser() / "sessions"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{key}.json"


def save_session(agent: "Agent") -> None:
    """Persist the conversation so the next taca run can pick up where we left."""
    try:
        payload = {
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "workspace": str(agent.workspace),
            "model": agent.model,
            "paused": bool(agent.awaiting_continue),
            "messages": agent.messages,
            "user_constraints": list(getattr(agent, "user_constraints", [])),
            "user_prompts": list(getattr(agent, "user_prompts", [])),
            "queue": [],  # queued input is session-local; never persisted
        }
        session_path(agent.workspace).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass  # best-effort persistence


def _sessions_base() -> Path:
    base = Path(os.environ.get("TACA_HOME", str(Path.home() / ".taca"))).expanduser() / "sessions"
    base.mkdir(parents=True, exist_ok=True)
    return base


def named_session_path(name: str) -> Path:
    """Named snapshot path for /session <name> (shared across workspaces)."""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-").lower()
    if not safe:
        raise ValueError("Session name needs at least one letter, digit, - or _")
    return _sessions_base() / f"named-{safe}.json"


def save_session_named(agent: "Agent", name: str) -> Path:
    """Explicit /session <name> snapshot of the live conversation."""
    path = named_session_path(name)
    payload = {
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "name": name,
        "workspace": str(agent.workspace),
        "model": agent.model,
        "messages": agent.messages,
        "user_constraints": list(getattr(agent, "user_constraints", [])),
        "user_prompts": list(getattr(agent, "user_prompts", [])),
        "queue": [],  # session-local
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def list_sessions() -> list[dict]:
    """All saved session files, newest first: workspace autosaves + named."""
    out = []
    base = _sessions_base()
    for p in sorted(base.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append({
            "path": p,
            "name": str(data.get("name") or ""),
            "workspace": str(data.get("workspace") or ""),
            "saved_at": str(data.get("saved_at") or ""),
            "messages": len(data.get("messages") or []),
        })
    return out


def load_session_from_path(agent: "Agent", path) -> int:
    """Restore any saved session file into the live agent; returns msg count."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        messages = data.get("messages") or []
        if not isinstance(messages, list):
            return 0
        agent._queue.clear()  # a resumed session never resurrects queued input
        agent.messages = messages
        agent.user_constraints = [str(c) for c in (data.get("user_constraints") or [])]
        agent.user_prompts = [str(p) for p in (data.get("user_prompts") or [])]
        if data.get("paused"):
            agent.awaiting_continue = True  # restore /continue availability at boot
        # the saved model is a record, not an instruction: the configured
        # default (or /model choice, which persists) always wins at boot
        agent._repair_tool_pairs()
        agent.ensure_system()
        return len(agent.messages)
    except Exception:
        return 0


def load_session(agent: "Agent") -> int:
    """Restore the saved conversation for this workspace; returns message count."""
    try:
        path = session_path(agent.workspace)
        if not path.is_file():
            return 0
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("workspace") != str(agent.workspace):
            return 0
        messages = data.get("messages") or []
        if not isinstance(messages, list):
            return 0
        agent.messages = messages
        # session model is a record: the configured default wins at boot
        agent._repair_tool_pairs()
        agent.ensure_system()
        return len(agent.messages)
    except Exception:
        return 0


INIT_TASK_PROMPT = (
    "Initialize the project notes: analyze this codebase and write TACA.md "
    "at the workspace root. Steps:\n"
    "1. Run map_project for the structure, then read the manifest/build files "
    "(package.json / pyproject.toml / Cargo.toml / go.mod / *.csproj as present) "
    "and 2-3 key entry files (main, index, app).\n"
    "2. With write_file, create TACA.md containing exactly three sections:\n"
    "   ## Build & test — the exact commands (build, test, lint, run)\n"
    "   ## Architecture — one line per main module and how they fit together\n"
    "   ## Conventions & gotchas — style, patterns, pitfalls a coding agent "
    "trips on in this repo\n"
    "3. Under 120 lines, factual, no fluff, no marketing tone. Overwrite any "
    "existing TACA.md — /init regenerates from the current code."
)


class Agent:
    def __init__(
        self,
        config: TacaConfig,
        console: Console,
        workspace: str | Path | None = None,
    ) -> None:
        self.config = config
        self.console = console
        self.workspace = Path(workspace or Path.cwd()).resolve()
        self.model = config.model
        self.approval = config.approval_mode
        self.messages: list[dict] = []
        self._api_failed = False
        self._auth_failed = False
        self._denied = False
        self.trust_session = False  # "don't ask again this session"
        self.awaiting_continue = False
        self.busy = False  # a task is executing (written from the worker thread)
        self.cancel_requested = threading.Event()
        self._approval_pending: dict | None = None
        self._decline_note: str | None = None
        self._nudge_index: int | None = None
        self.user_constraints: list[str] = []  # standing requirements from the user's own asks
        self.user_prompts: list[str] = []     # every user task prompt this session (verbatim-ish)
        self.task_taxonomy: list[str] | None = None  # prescribed folder taxonomy of the ACTIVE task
        self.task_question: bool = False  # the ACTIVE ask is answer-only (a pure question)
        self.task_item_map: dict | None = None       # captured PLAN mapping (item -> folder)
        self._last_parse_error: str | None = None
        self._ctx_ensured = False
        self._ctx_ensuring = False
        self._compacting = False
        self._compacting_label = ""
        self._compacting_started = 0.0
        self._started_at: float | None = None
        self._queue: deque[str] = deque()
        self.client = OpenAI(base_url=config.base_url, api_key=config.api_key, timeout=90)
        self._last_activity = time.monotonic()
        self._keep_alive_watch()

    # -- status for the prompt toolbar -----------------------------------------

    def _print_markdown(self, text: str) -> None:
        """Render a finished answer as rich Markdown.

        The log console runs soft_wrap=True (raw streamed text re-wraps at
        the CURRENT terminal width), but that same mode makes Markdown's
        list/table machinery CROP long lines at the width instead of
        wrapping them (live: numbered numbered answers hard-cut mid-word,
        run-20261227-x). So this prints through a hard-wrapping console
        sized to the live terminal over the same log sink."""
        import shutil
        try:
            cols = shutil.get_terminal_size().columns
        except OSError:
            cols = 80
        cols = max(40, min(cols, 220))
        md = Console(file=self.console.file, force_terminal=True,
                     color_system="256", width=cols)
        md.print(Markdown(text))

    def working_label(self) -> str:
        """Status line for prompt_toolkit's bottom toolbar."""
        pending = self._approval_pending
        if pending is not None and pending.get("kind") == "apikey":
            return "⏸ paste the API key and press Enter (Enter skips)"
        if pending is not None:
            return "⏸ awaiting approval — reply 1 / 2 / 3 (or an instruction) and press Enter"
        if self.busy and self._started_at is not None:
            return f"working… {_fmt_elapsed(time.monotonic() - self._started_at)}"
        return ""

    # -- public entry ---------------------------------------------------------

    _COMBINED_NOTE = (
        "(the user typed this while the task was running) {text}\n\n"
        "The user typed this WHILE the task above was running: treat it as "
        "part of the current effort — one combined context with that task, "
        "not a separate new task. If it contradicts what has already been "
        "done or the right approach is genuinely ambiguous, do NOT change "
        "direction silently: stop there and answer with one short question "
        "for the user instead."
    )

    # A queued QUESTION (live 2026-12-28: "have you pushed to git?" queued
    # mid-task got the task-continuation framing — the model answered AND
    # then edit_file + `git push` on its own). A question about the effort
    # is not part OF the effort: it must be framed as an answer-only ask.
    _QUESTION_COMBINED_NOTE = (
        "(the user typed this while the task was running) {text}\n\n"
        "The user typed this WHILE the task above was running: it is a "
        "QUESTION about the current effort, not additional work. Answer it "
        "directly in one short reply from what the conversation already "
        "shows — do NOT continue the task, change any file, or run anything."
    )

    # /queue-prompt <prompt> typed AFTER the task finished: the ask did not
    # land in the running queue, so it rides in combined with the previous
    # task instead, and the model rethinks from the finished state.
    _QUEUE_PROMPT_NOTE = (
        "(submitted right after the task above finished) {text}\n\n"
        "The user sent this via /queue-prompt once the task above was done: "
        "treat it as added to the PREVIOUS context — re-think the task from "
        "what is finished right now (files written, steps verified, current "
        "state on disk) and continue only the remaining work. Never redo "
        "finished steps. If it contradicts what has already been done or the "
        "right approach is genuinely ambiguous, do NOT change direction "
        "silently: stop there and answer with one short question for the "
        "user instead."
    )

    def run(self, user_input: str, combined: bool | str = False) -> None:
        """Run one user request to completion (multi-turn tool loop).

        combined=True: the input was queued while the previous task ran.
        It is framed as an addition to that task — one combined context
        (still the task's taxonomy, constraints stay absorbed) — and the
        model is told to stop with a question for the user rather than
        silently change direction when the addition is ambiguous.
        A custom string is a caller-supplied framing (the /queue-prompt
        note: re-think the finished task from its current state).
        """
        self._denied = False
        self._continuations = 0
        self._saw_tool_turn = False
        self._wrote_files = False
        self._verified_build = False
        self.busy = True
        self._started_at = time.monotonic()
        self.cancel_requested.clear()
        original = user_input
        question_ask = _is_informational_question(original)
        self.task_question = question_ask  # answer-only mode for THIS ask
        if combined:
            if question_ask:
                # a question overrides the task-continuation framing: it is
                # an ask ABOUT the effort, not a push to continue it
                user_input = self._QUESTION_COMBINED_NOTE.format(text=original)
            else:
                user_input = (self._COMBINED_NOTE if combined is True
                              else combined).format(text=user_input)
        self.messages.append({"role": "user", "content": user_input})
        self._absorb_user_constraints(original)
        taxo = _parse_taxonomy(original)
        if taxo:
            self.task_taxonomy = taxo
            self.messages.append({
                "role": "user",
                "content": (
                    "Separation of concerns — BEFORE any write, answer with the "
                    "complete item→folder mapping, one line per item, EXACT "
                    "format: 'PLAN <item> -> <folder>' (e.g. 'PLAN Observer -> "
                    "Behavioral/'). THEN place every file into the folder its "
                    "item was mapped to. On EVERY write_file call, check that "
                    "the parent directory name RELATES to the content being "
                    "created — reusing the previous file's folder without "
                    "re-checking is a failure. Prescribed folders: ["
                    + ", ".join(taxo) + "]."),
            })
        elif combined or user_input.strip().lower().startswith("continue the paused task"):
            pass  # /continue or a queued addition: keep the task's taxonomy
        else:
            self.task_taxonomy = None  # a fresh, non-taxonomic ask
            self.task_item_map = None  # ...and its captured plan
        if question_ask:
            self.messages.append({
                "role": "user",
                "content": (
                    "ANSWER-ONLY — the last message is a QUESTION, not a work "
                    "request. Reply with the direct answer from what this "
                    "conversation already shows, in one short reply: ZERO tool "
                    "calls. Do not write, edit, scaffold, commit, push, or run "
                    "anything to check or to back the answer — taca refuses "
                    "write-class tools for answer-only asks. If you do not "
                    "know the answer, say so and stop."),
            })
        self.user_prompts.append(original.strip()[:4000])
        if len(self.user_prompts) > 20:
            self.user_prompts.pop(0)
        # appended after EVERY task request: the completeness contract
        self.messages.append({
            "role": "user",
            "content": ("You are a senior software engineer. Always write complete, "
                        "fully implemented, runnable code for every requested file "
                        "and function. Never truncate code, skip sections with "
                        "comments like '// rest of code', or leave functions "
                        "unimplemented."),
        })
        self._enforce_budget()
        max_turns = self.config.max_turns
        auto_left = max(0, int(getattr(self.config, "max_auto_continues", 3)))
        auto_used = 0
        cancelled = False
        try:
            while True:
                for _turn in range(1, max_turns + 1):
                    if self.cancel_requested.is_set():
                        cancelled = True
                        break
                    self._enforce_budget()
                    self._absorb_queued()  # typed-while-working joins the live context
                    pin_idx = self._append_ledger_pin()
                    try:
                        text, tool_calls = self._chat_stream()
                    finally:
                        self._remove_ledger_pin(pin_idx)
                    # devstral multi-call turns leak calls 2..N as content —
                    # parse them out and execute them like parsed calls
                    try:
                        text, leaked = _extract_leaked_tool_calls(text)
                        had_echo = "[TOOL_CALLS]" not in text and text is not None
                        if leaked:
                            from .debuglog import dlog as _dl
                            _dl("agent", "leaked tool calls recovered: %d"
                                % len(leaked))
                            self.console.print(
                                f"[dim]\u23f8 recovered {len(leaked)} leaked tool "
                                "call(s) from the streamed reply[/dim]")
                            tool_calls = (tool_calls or []) + leaked
                        elif had_echo:
                            # result-echo blocks stripped: the model re-narrated
                            # earlier results wrapped in [TOOL_CALLS] — noise.
                            # Debug-log only: this fires on most turns and the
                            # on-screen note is just spam (the user already saw
                            # clean output).
                            from .debuglog import dlog as _dl
                            _dl("agent",
                                "stripped echoed [TOOL_CALLS] noise from the reply")
                    except Exception:
                        pass
                    if not tool_calls:
                        if not text:
                            if getattr(self, "_auth_failed", False):
                                # auth rejection (401/403): the reason is on
                                # screen — keep the task and its history so
                                # /continue retries after the user pastes a
                                # new key. Generic stream deaths keep the
                                # legacy cleanup below.
                                if getattr(self, "_saw_tool_turn", False):
                                    self.awaiting_continue = True
                                return
                            # give-up/silence mid-task: the work so far stays in
                            # history — pause (resumable) instead of a silent
                            # death. First-turn silence is transient server
                            # noise; drop the user request + its contract line
                            # for a clean retry.
                            self.messages.pop()
                            if (len(self.messages) > 1
                                    and self.messages[-1].get("role") == "user"
                                    and "senior software engineer" in str(
                                        self.messages[-1].get("content") or "")):
                                self.messages.pop()
                            if getattr(self, "_saw_tool_turn", False):
                                self.awaiting_continue = True
                                self.console.print(
                                    "[yellow]Reply stream lost mid-task — work "
                                    "kept. [bold]/continue[/bold] resumes from "
                                    "where it stopped (or will auto-resume)."
                                    "[/yellow]"
                                )
                            return
                        self.messages.append({
                            "role": "assistant",
                            "content": _strip_leaked_wrapper(text),
                        })
                        # REFUSAL GUARD: "I'm sorry, but I can't complete the
                        # full re-organization … in a single response" style
                        # give-ups must NOT end the task as a finished answer
                        # (live run 2026-12-26, DesignPatternsWithJava). Push
                        # back into step-by-step execution, bounded.
                        refusish = re.search(
                            r"(i'?m sorry|i cannot|can'?t complete|can'?t finish"
                            r"|unable to|not possible to|too large|too much code"
                            r"|beyond (my|the)|single response|whole project in)",
                            str(text or ""), re.I)
                        if (refusish
                                and getattr(self, "_saw_tool_turn", False)
                                and self._continuations < 3
                                and not self.cancel_requested.is_set()):
                            self._continuations += 1
                            from .debuglog import dlog
                            dlog("agent", "refusal guard: give-up prose, pushing one step")
                            # suppress the refusal prose from the display (it
                            # stays in the model context) — user request
                            mark = getattr(self, "_stream_log_mark", None)
                            if mark is not None:
                                self._log_retract(mark)
                                self.console.print(
                                    "[dim](refusal suppressed — continuing step-by-step)[/dim]")
                            else:
                                self.console.print(
                                    "[dim]give-up detected — continuing step-by-step[/dim]")
                            self.messages.append({
                                "role": "user",
                                "content": (
                                    "Do NOT apologize or refuse. Big tasks are done "
                                    "step-by-step: take the NEXT single concrete step "
                                    "(one file, one move, one pattern) with exactly one "
                                    "tool call. Never say you cannot finish — every turn "
                                    "completes exactly one step until the ask is done."),
                            })
                            continue
                        # A turn that ends mid-sentence (e.g. 'now wiring a testable
                        # "') usually means the engine swallowed its tool call — the
                        # chain would idle with the task unfinished. Nudge the model
                        # to continue and re-emit the call (bounded).
                        probe = text.rstrip()
                        ends = probe[-1:] if probe else ""
                        # PLAN GUARD (any turn, including the first): a reply
                        # that talks code instead of using tools is a failure.
                        # Push it into execution with the proper channel,
                        # bounded — devstral/gpt-oss both drift to prose on
                        # big tasks.
                        planish = ("```" in text
                                   or "I'll " in text or "I will " in text
                                   or "Let's start" in text or "Next step" in text.lower()
                                   or "Now, I" in text)
                        if (planish
                                and self._continuations < 3
                                and not self.cancel_requested.is_set()):
                            self._continuations += 1
                            from .debuglog import dlog
                            # FIRST: recover any fenced code with a filepath
                            # mention by actually writing it (via the standard
                            # approval flow) — the prose reply becomes work
                            recovered = _markdown_file_recovery(text)
                            if recovered:
                                done = []
                                for rel, content in recovered[:4]:
                                    out = self._execute_tool_call({
                                        "function": {
                                            "name": "write_file",
                                            "arguments": json.dumps({"path": rel, "content": content}),
                                        }
                                    })
                                    done.append(rel)
                                dlog("agent", "markdown recovery: wrote %s" % done)
                                self.console.print(
                                    f"[dim]\u270d recovered {len(done)} file(s) from the "
                                    "prose reply — the rest must go through tools[/dim]"
                                )
                                self.messages.append({
                                    "role": "user",
                                    "content": ("I extracted and wrote %s from your reply. "
                                                "Do NOT paste code as markdown anymore — continue "
                                                "with tools: create the next file with exactly one "
                                                "tool call." % ", ".join(done)),
                                })
                                continue
                            dlog("agent", "plan guard: prose plans instead of tools, pushing to execute")
                            self.messages.append({
                                "role": "user",
                                "content": ("That is a plan, not work. Do NOT write code in the "
                                            "conversation as markdown. EXECUTE the very first step "
                                            "of that plan right now with exactly one tool call "
                                            "(create/edit a real file with the tools)."),
                            })
                            continue
                        # Only mid-task: a first turn with no tool call is just the
                        # model asking/answering, not a swallowed tool call.
                        # Backtick = the reply ends with a code span — that is
                        # how completed reports end ("outputs `Hello`"), and
                        # nudging on it forces a pointless turn the model then
                        # often answers with empties.
                        if (ends and ends not in (".", "!", "?", "?", ")", "]", "…", ":", ";", ",", "\n", "`")
                                and getattr(self, "_saw_tool_turn", False)
                                and self._continuations < 2):
                            self._continuations += 1
                            from .debuglog import dlog
                            dlog("agent", "turn looked truncated; nudging continuation %d" % self._continuations)
                            self.messages.append({
                                "role": "user",
                                "content": ("Your reply stopped mid-sentence before issuing the tool "
                                            "call. Do NOT re-read files or repeat earlier tool calls; "
                                            "take the very next unresolved step and issue exactly one "
                                            "new tool call in the proper format."),
                            })
                            continue
                        # The tools-free EOS breaker can let the model "finish"
                        # in words — a text-only wrap-up while the task was
                        # mid-work. Accept the plan, then push it back into
                        # execution with tools re-armed (bounded).
                        if getattr(self, "_retry_without_tools", False) and self._saw_tool_turn \
                                and self._continuations < 3:
                            self._continuations += 1
                            from .debuglog import dlog
                            dlog("agent", "tools-free escape turn: pushing into execution %d"
                                 % self._continuations)
                            self.messages.append({
                                "role": "user",
                                "content": ("Good plan. Do NOT describe it — EXECUTE it now with "
                                            "the tools as planned (issue exactly one tool call in "
                                            "the proper format). Do not claim the task is finished "
                                            "until the steps actually ran."),
                            })
                            continue
                        # COMPLETION AUDIT (prescribed taxonomies, ANY project):
                        # capture the model's PLAN mapping if not yet captured,
                        # then verify every mapped item exists on disk — missing
                        # items continue the task instead of accepting "done"
                        # (the nemotron run wrote 10 of 11 patterns and stopped).
                        taxo = getattr(self, "task_taxonomy", None)
                        if taxo and self._continuations < 3 \
                                and not self.cancel_requested.is_set():
                            mapping = getattr(self, "task_item_map", None)
                            if not mapping:
                                parsed = _parse_taxonomy_plan(text, taxo)
                                if parsed and len(parsed) >= 2:
                                    self.task_item_map = parsed
                                    self.console.print(
                                        "[dim]taxonomy plan captured — "
                                        f"{len(parsed)} items; completion will be "
                                        "audited against it[/dim]")
                                    self.messages.append({
                                        "role": "user",
                                        "content": (
                                            "Plan received and locked as the "
                                            "completion contract — every planned "
                                            "item MUST exist on disk before this "
                                            "task is done. Proceed with the writes."),
                                    })
                                    self._continuations += 1
                                    continue
                            else:
                                missing = _audit_taxonomy_items(self.workspace, mapping)
                                if missing:
                                    self.console.print(
                                        "[yellow]completion audit: "
                                        f"{len(missing)} planned item(s) missing[/yellow]")
                                    self.messages.append({
                                        "role": "user",
                                        "content": (
                                            "COMPLETION AUDIT — these planned items "
                                            "are NOT on disk yet: "
                                            + "; ".join(missing)
                                            + ". Create each one now, in its "
                                              "planned folder, then finish."),
                                    })
                                    self._continuations += 1
                                    continue
                        # Verify gate: files were written this task and the
                        # model wants to stop — require a build/test pass on
                        # the generated code first (once; garbage like
                        # "double? ? ;" in an interface gets caught this way)
                        if (getattr(self, "_wrote_files", False)
                                and not getattr(self, "_verified_build", False)
                                and self._continuations < 3):
                            self._verified_build = True
                            self._continuations += 1
                            from .debuglog import dlog
                            dlog("agent", "verify gate: build/test before finishing")
                            self.console.print(
                                "[dim]verify gate — checking the generated code builds before finishing[/dim]"
                            )
                            self.messages.append({
                                "role": "user",
                                "content": ("Before finishing: you created/edited files in this task. "
                                            "You MUST run the project's real build/tests via run_shell "
                                            "(use whatever this stack uses: `dotnet build` + `dotnet test`, "
                                            "`npm test` or `npm run build`, `cargo test`, `mvn`/`gradle`, "
                                            "`go test ./...`, or plain compile for C/…) and FIX every "
                                            "error. scan_errors/static checks alone do NOT count as "
                                            "verification. Only after a passing run_shell build (exit 0), "
                                            "summarize what works. If the build fails, take the first fix "
                                            "step and issue exactly one tool call."),
                            })
                            continue
                        # finished answer: the stream printed it as raw text —
                        # roll the on-screen copy back and re-print it as rich
                        # Markdown (tables/code/spans render instead of pipes/
                        # asterisks). REPL only: outside it (plain console,
                        # tests) _stream_log_mark is None and nothing reprints.
                        mark = self._stream_log_mark
                        if mark is not None:
                            self._log_retract(mark)
                            safe = _strip_leaked_wrapper(text)
                            try:
                                self._print_markdown(safe)
                            except Exception:
                                # never lose a finished answer over rendering
                                self.console.print(safe, markup=False,
                                                   highlight=False, soft_wrap=True)
                        return
                    self.messages.append({
                        "role": "assistant",
                        "content": text or None,
                        "tool_calls": tool_calls,
                    })
                    self._saw_tool_turn = True
                    for call in tool_calls:
                        fn = call.get("function", {})
                        _name = fn.get("name")
                        if (getattr(self, "task_question", False)
                                and _name in ("write_file", "edit_file",
                                              "create_project", "run_shell")):
                            # ANSWER-ONLY ask: the model answered a question
                            # and then chained write-class tools anyway (live
                            # 2026-12-28 — "have you pushed to git?" queued a
                            # mid-task edit_file + git push). No execution, no
                            # approval dialog: a refusal the model can act on.
                            from .debuglog import dlog as _dl
                            _dl("tool", "answer-only ask: %s refused" % _name)
                            self.console.print(
                                "[dim]answer-only ask — %s refused "
                                "(questions get answers, not actions)[/dim]"
                                % escape(_name or "?"))
                            result = json.dumps({
                                "error": (
                                    "REFUSED: the user's last message is a "
                                    "QUESTION, not a work request. Give the "
                                    "direct answer as plain text with NO tool "
                                    "calls — do not retry tools. If an action "
                                    "is truly needed, END your reply and tell "
                                    "the user to request it as work."),
                            })
                        else:
                            if fn.get("name") in ("write_file", "edit_file",
                                                  "create_project"):
                                self._wrote_files = True
                            result = self._execute_tool_call(call)
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": result,
                        })
                    if self._denied:
                        self.awaiting_continue = True
                        self.console.print(
                            "[yellow]Paused — action declined. Reply with an instruction, "
                            "or [bold]/continue[/bold] to resume.[/yellow]"
                        )
                        return
                    self._trim()
                if self.cancel_requested.is_set():
                    cancelled = True
                    self.awaiting_continue = True  # Esc×3/Ctrl+C pause: /continue works
                    break
                # The budget ran out while the model was still issuing tool calls:
                # grant a fresh budget automatically (bounded), and only pause
                # once the auto-continues are spent.
                if auto_left > 0:
                    auto_left -= 1
                    auto_used += 1
                    self.console.print(
                        f"[dim]Turn budget ({max_turns} turns) spent — auto-continuing "
                        f"the task, {auto_left} auto-continues left…[/dim]"
                    )
                    continue
                self.awaiting_continue = True  # /continue grants a fresh budget
                spent = "{d} turns".format(d=max_turns) + (
                    " (+{n} auto-continues)".format(n=auto_used) if auto_used else ""
                )
                self.console.print(
                    f"[yellow]Task paused after {spent} — not a context issue. "
                    "[bold]/continue[/bold] resumes with a fresh turn budget "
                    f"({max_turns} more). Raise max_turns / max_auto_continues in "
                    "~/.taca/config.json for longer tasks.[/yellow]"
                )
                break
        finally:
            self.busy = False
            if not cancelled and not self.cancel_requested.is_set():
                self.console.print(f"[dim]⏱ {_fmt_elapsed(time.monotonic() - self._started_at)}[/dim]")
            elif cancelled:
                self.console.print(
                    "[yellow]⏸ Task paused with all progress kept — "
                    "[bold]/continue[/bold] resumes with a fresh budget.[/yellow]"
                )

    # -- model call -----------------------------------------------------------

    _ctx_target_tokens = None  # resolved from config.num_ctx per instance

    def _ensure_context(self) -> None:
        """Ollama serves models with a small default context (4096 tokens):
        long turns truncate the tool-call exactly at its wrapper and taca sees
        'missing function_calls wrapper' forever. The OpenAI-compat endpoint
        ignores options, so resize through the native API once per load.

        Runs INLINE, not in a background thread: a cold start raced the
        user's own request — the request triggered a default-ctx load, and
        the background verify then force-UNLOADED that parallel load
        mid-request. Every in-flight connection died with APIConnectionError,
        5 retries, give-up (live: nemotron-bolt-full 12GB, 2026-12-27). The
        load happens on the request path anyway — owning it here once sends
        requests to a settled server instead."""
        if getattr(self, "_ctx_ensured", False) or getattr(self, "_ctx_ensuring", False):
            return
        if type(self.client).__name__ == "FakeClient" or self._is_cloud_url():
            # tests, and cloud APIs: native Ollama endpoints (/api/chat,
            # /api/ps) do not exist there and must never be poked — trust
            # the configured num_ctx instead.
            self._ctx_effective = self.config.num_ctx
            self._ctx_ensured = True
            return
        self._ctx_ensuring = True
        try:
            self._ensure_context_now()
        except Exception as exc:
            from .debuglog import dlog
            dlog("agent", "context resize not supported: %r" % (exc,))
            self._ctx_effective = self.config.num_ctx
            self._ctx_ensured = True  # non-Ollama servers: don't retry per turn
        finally:
            self._ctx_ensuring = False

    def _native_base(self) -> str:
        base = str(self.config.base_url or "").rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        return base

    def _native_call(self, base: str, path: str, payload: dict, timeout: int = 600) -> None:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=timeout).read()

    def _ps_models(self, base: str) -> "list[dict] | None":
        """Raw /api/ps listing of the resident model instances. None means
        the native Ollama API is unreachable (not an Ollama server) — the
        caller must fall back to trusting config instead of poking further."""
        try:
            data = json.loads(
                urllib.request.urlopen(urllib.request.Request(base + "/api/ps"), timeout=10).read()
            )
            return list(data.get("models") or [])
        except Exception:
            return None

    def _ps_context_length(self, base: str) -> int | None:
        """The context window the RESIDENT model instance actually serves —
        /api/ps reports the loaded KV window (the GGUF metadata can say 1M
        while the resident slot sits at the default 4096). None = our model
        is not resident (which is NOT the same as the server being
        unreachable — _ps_models already proved the server answers)."""
        for m in self._ps_models(base) or []:
            name = str(m.get("name") or m.get("model") or "")
            if name.split(":")[0] == self.model.split(":")[0]:
                cl = int(m.get("context_length") or 0)
                if cl:
                    return cl
        return None

    def _ensure_context_now(self) -> None:
        """BLOCKING context setup, called once before the first chat request
        (and after a give-up bounce). See _ensure_context for why."""
        if type(self.client).__name__ == "FakeClient" or self._is_cloud_url():
            self._ctx_effective = self.config.num_ctx
            self._ctx_ensured = True
            return
        from .debuglog import dlog
        base = self._native_base()
        if self._ps_models(base) is None:
            # /api/ps answered nothing — not an Ollama server (llama-server
            # direct, cloud gateway): no native dance possible, trust config
            self._ctx_effective = self.config.num_ctx
            self._ctx_ensured = True
            dlog("agent", "context: native API unavailable — trusting config (%d tokens)" % self.config.num_ctx)
            return
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": "ready"}],
            "stream": False,
            "options": {"num_ctx": self.config.num_ctx},
        }

        def load_and_verify() -> int | None:
            self._native_call(base, "/api/chat", payload)
            # the resize only applies at LOAD time: a resident instance
            # loaded earlier (by any request that won the race) silently
            # keeps its old window — llm-server won't re-read options.
            # Read the truth back from /api/ps instead of trusting.
            return self._ps_context_length(base)

        served = self._ps_context_length(base)
        if served is None:
            # COLD START: the model is not resident. Load it HERE, at the
            # right window, synchronously — every chat request that follows
            # then meets a settled instance instead of a loading one (a
            # loading Ollama holds v1 connections without headers, and the
            # old racing resize bounced them into APIConnectionError ×5).
            dlog("agent", "cold start — loading %s (num_ctx %d) before the first request"
                 % (self.model, self.config.num_ctx))
            try:
                self._native_call(base, "/api/chat", payload, timeout=600)
            except Exception as exc:
                # the load request failed but may still finish server-side:
                # verify with ps only; never block the user's request here
                dlog("agent", "cold-load call failed: %r — proceeding anyway" % (exc,))
            served = self._ps_context_length(base)

        if served and served >= self.config.num_ctx:
            self._ctx_effective = served
            self._ctx_ensured = True
            dlog("agent", "server context verified at %d tokens (cold %s)"
                 % (served, "load" if self._ctx_ensuring else "resident"))
            return
        if served and served < self.config.num_ctx:
            # resident instance ignored the resize: unload and force a
            # cold reload carrying num_ctx, then verify again (bounded)
            dlog("agent", "server serves %d tokens, want %d — forcing a cold reload"
                 % (served, self.config.num_ctx))
            self._native_call(base, "/api/generate",
                              {"model": self.model, "keep_alive": 0})
            time.sleep(2)
            for _ in range(6):
                served = load_and_verify()
                if served and served >= self.config.num_ctx:
                    break
                time.sleep(2)
            self._ctx_effective = served or self.config.num_ctx
            self._ctx_ensured = True
            dlog("agent", "context resolved to %d tokens (asked %d)"
                 % (self._ctx_effective, self.config.num_ctx))
            return
        # model still not resident (or ps lost the listing): trust the
        # config, don't retry per turn — the user's request itself loads
        self._ctx_effective = self.config.num_ctx
        self._ctx_ensured = True
        dlog("agent", "context: serving not verified — trusting config (%d tokens)"
             % self.config.num_ctx)

    def _effective_num_ctx(self) -> int:
        """The context window taca can TRUST for budget math: verified from
        the server when possible, config otherwise."""
        return int(getattr(self, "_ctx_effective", 0) or self.config.num_ctx)

    def _consume_nonstream(self, resp, quiet: bool = False) -> tuple[str, list[dict]]:
        """Parse a non-streaming chat completion into the same (text, calls)
        shape. Proven path for models whose streamed tool calls break
        server-side ("unexpected end of JSON input")."""
        if not hasattr(resp, "choices"):
            # test fixtures (and any client) that still return event streams
            return self._consume_stream(resp, quiet=quiet)
        choice = (getattr(resp, "choices", None) or [None])[0]
        msg = getattr(choice, "message", None) if choice else None
        text = (getattr(msg, "content", None) or "")
        think = getattr(msg, "reasoning", None) or ""
        self._last_think_chars = len(str(think))
        if self._last_think_chars:
            self._think_capable = True
            if not quiet:
                from .debuglog import dlog
                dlog("agent", "non-stream reasoning: %d think chars, %d content chars"
                     % (self._last_think_chars, len(text)))
        calls: list[dict] = []
        for i, tc in enumerate(getattr(msg, "tool_calls", None) or []):
            fn = getattr(tc, "function", None)
            name = getattr(fn, "name", "") if fn else ""
            args = getattr(fn, "arguments", "") or "{}"
            if name:
                calls.append({
                    "id": getattr(tc, "id", "") or f"call_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": args},
                })
        if not quiet and text:
            self._stream_log_mark = self._log_mark()
            self.console.print(text, highlight=False, markup=False, end="", soft_wrap=True)
            self.console.print()
        return text, calls

    def _chat_stream(
        self, tools: list | None = OPENAI_TOOL_SPECS, quiet: bool = False,
        messages: list[dict] | None = None,
    ) -> tuple[str, list[dict]]:
        self._ensure_context()
        wire = self.messages if messages is None else messages
        self._last_wire = [dict(m) for m in wire]  # for give-up post-mortems
        last_exc: Exception | None = None
        self._api_failed = False
        # empty-streak ≥3 drops the tool schemas for a retry: the server-side
        # tool grammar clamps the model toward a call; when it stalls there it
        # EOSes forever — a tools-free retry lets it SPEAK (restate the next
        # step as text) and breaks the deterministic empty (poison-160933.json)
        self._retry_without_tools = False
        self._clear_nudge()
        from .debuglog import dlog
        size = sum(len(str(m.get("content") or "")) for m in wire)
        dlog("perf", "request prompt_len=%d chars (~%d tokens @2.6/tok) turns=%d" % (
            size, size * 3 // 8, len(wire)))
        # The bisect (b29ooig6p) proved: the SAME request whose streamed tool
        # call dies ("unexpected end of JSON input", instant-empty walls)
        # returns a VALID complete tool call with stream=False. gpt-oss-style
        # models stream tool calls in a way this server's converter breaks.
        # So: stream for attempt 1, and once anything fails (empty/retryable),
        # switch to non-streaming for the remaining attempts.
        self._non_stream = False
        stream_start = time.monotonic()
        for attempt in range(1, MAX_RETRIES + 1):
            if self.cancel_requested.is_set():
                self._clear_nudge()
                return "", []
            # per-request timeout: a wedged server must cost seconds, not
            # the 600s client default ×5 attempts (the freeze at 16k chars
            # inside an in-place compaction, run-20261225-115812.log)
            kwargs: dict = {"model": self.model, "messages": wire,
                            "stream": not self._non_stream,
                            "timeout": 90}
            if tools and not self._retry_without_tools:
                kwargs["tools"] = tools
            elif self._retry_without_tools:
                # escape replies only need ONE short line of plan — long
                # no-tools texts made every wall cost minutes (throughput).
                # Harmony/reasoning models burn completion tokens CHAIN-OF-
                # THOUGHT first (gpt-oss: 140 tokens never reached a visible
                # word, every no-tools attempt died empty) — give them real
                # headroom once we know they think.
                thinkable = getattr(self, "_think_capable", False) or (
                    getattr(self, "_last_think_chars", 0) > 0)
                kwargs["max_tokens"] = 900 if thinkable else 140
                dlog("agent", "retry attempt %d without tool schemas (max_tokens=%d)"
                     % (attempt, kwargs["max_tokens"]))
            if self._non_stream:
                dlog("agent", "attempt %d NON-STREAM (streamed tool calls cut by the server)" % attempt)
            try:
                if self._non_stream:
                    text, tool_calls = self._consume_nonstream(
                        self.client.chat.completions.create(**kwargs), quiet=quiet
                    )
                else:
                    text, tool_calls = self._consume_stream(
                        self.client.chat.completions.create(**kwargs), quiet=quiet
                    )
            except RETRYABLE as exc:
                last_exc = exc
                # a cloud endpoint that accepts the connection but never
                # sends bytes is a SERVER-SIDE wedge (verified 2026-12-27:
                # NVIDIA integrate hangs z-ai/glm-5.3-flash — 0 bytes, even
                # with the vendor's own sample payload, while /v1/models
                # answers instantly). Fail fast + say why instead of ~8 min
                # of silent retries.
                if isinstance(exc, APITimeoutError) and self._is_cloud_url():
                    streak = getattr(self, "_cloud_timeout_streak", 0) + 1
                    self._cloud_timeout_streak = streak
                    if streak == 1:
                        self.console.print(
                            "[yellow]Cloud endpoint accepted the request but sent "
                            "nothing for 90s — likely a server-side issue for this "
                            "model. Retrying once…[/yellow]")
                        time.sleep(min(1 * attempt, 3))
                        continue
                    self._clear_nudge()
                    self._api_failed = True
                    self.console.print(
                        "[red]The model server is silent server-side (0 bytes, "
                        "timed out twice). The cloud host is having issues with "
                        "this model — retry later, or pick another model with "
                        "/model. Everything is saved; /continue resumes this "
                        "task.[/red]")
                    return "", []
                self.console.print(
                    f"[dim]API error ({type(exc).__name__}); retrying (attempt {attempt}/{MAX_RETRIES})...[/dim]"
                )
                if not self._non_stream and attempt >= 1:
                    self._non_stream = True
                    self.console.print("[dim]switching to non-streaming mode[/dim]")
                time.sleep(min(1 * attempt, 3))
                continue
            except APIStatusError as exc:
                msg = str(exc)
                lower = msg.lower()
                if getattr(exc, "status_code", None) in (401, 403):
                    # expired/invalid API key: retrying the same key is
                    # pointless — stop the task, tell the user why, keep it
                    # resumable (/api <new key> → /continue).
                    self._clear_nudge()
                    self._api_failed = True
                    self._auth_failed = True
                    from .debuglog import dlog as _dl
                    _dl("agent", "auth rejected: HTTP %s" % exc.status_code)
                    self.console.print(
                        f"[red]API key rejected (HTTP {exc.status_code}) — the "
                        "saved key is expired, wrong, or has no usable quota.[/red] "
                        "[yellow]Paste another key with [bold]/api <key>[/bold] "
                        "(or /reset to clear it), then [bold]/continue[/bold] "
                        "to resume this task.[/yellow]"
                    )
                    return "", []
                if getattr(exc, "status_code", None) == 500 and _is_tool_parse_error(
                    str(exc)
                ):
                    # the engine's tool-call parser choked (wrapper or a
                    # truncated-json call — gpt-oss family), OR the model
                    # looped into reps until the server aborted ("token
                    # repeat limit reached"): same class — nudge so the
                    # retry differs, instead of killing the task.
                    self._last_parse_error = msg
                    from .debuglog import dlog
                    dlog("agent", "500 tool-call parse error (attempt %d/%d)" % (attempt, MAX_RETRIES))
                    time.sleep(min(1 * attempt, 2))
                    self._tool_parse_nudge()
                    continue
                self._clear_nudge()
                self.console.print(f"[red]API error {exc.status_code}: {escape(truncate(str(exc), 500))}[/red]")
                self._api_failed = True
                return "", []
            except Exception as exc:  # mid-stream failure (connection reset, parser, ...)
                last_exc = exc
                if not self._non_stream:
                    self._non_stream = True
                    self.console.print("[dim]mid-stream failure — switching to non-streaming mode[/dim]")
                lowered = str(exc).lower()
                if _is_tool_parse_error(str(exc)):
                    # The engine's tool-call parser rejected the model's
                    # encoding; retry the identical request is useless, so
                    # change the context and carry the server's message.
                    self._last_parse_error = str(exc)
                    from .debuglog import dlog
                    dlog("agent", "tool-call encode error (attempt %d): %s" % (attempt, exc))
                    time.sleep(min(1 * attempt, 2))
                    self._tool_parse_nudge()
                    continue
                self.console.print(
                    f"[dim]Stream interrupted ({escape(type(exc).__name__)}); retrying (attempt {attempt}/{MAX_RETRIES})...[/dim]"
                )
                time.sleep(min(2 * attempt, 6))
                continue
            if self.cancel_requested.is_set():
                self._clear_nudge()
                return "", []
            # Some backends deliver parse failures as plain assistant text:
            # empty turns and unparseable tool-call wrappers are worth one retry.
            self._empty_streak = (getattr(self, "_empty_streak", 0) + 1) if not text else 0
            if not tool_calls and (not text or _looks_like_server_error(text)):
                reason = "empty response" if not text else "server tool-call parse error"
                self._last_parse_error = text
                if reason != "empty response":
                    # the engine's tool-call parser (e.g. glimmer) rejected the
                    # model's wrapper; give it a breath, then make the retry
                    # non-identical so the model re-emits a proper wrapper.
                    time.sleep(min(1 * attempt, 2))
                    self._tool_parse_nudge()
                else:
                    # Live evidence (run-20261223-214927.log): fresh reloads do
                    # NOT cure empty turns — an attempt came back empty 60s
                    # after a bounce, so the unload/reload dance costs a minute
                    # and achieves nothing. Nudge instead (the same cure as the
                    # parse family): make the retry non-identical so the model
                    # re-answers. Give-up keeps its one final clean bounce.
                    from .debuglog import dlog
                    think_chars = getattr(self, "_last_think_chars", 0)
                    if think_chars:
                        dlog("agent", "reasoning-only response: %d think chars, 0 content" % think_chars)
                        self.console.print(
                            f"[dim]model streamed {think_chars} chars of reasoning "
                            "but no visible answer — nudging the final answer out[/dim]"
                        )
                    dlog("agent", "empty response (attempt %d/%d)" % (attempt, MAX_RETRIES))
                    if not self._non_stream:
                        # streamed tool calls keep dying; the same request
                        # non-streamed returns valid calls (b29ooig6p bisect)
                        self._non_stream = True
                        self.console.print(
                            "[dim]streamed calls failing — switching to non-streaming mode[/dim]"
                        )
                    if self._empty_streak >= 2 and len(self.messages) > 8:
                        # same content in → same instant-EOS out (mid-size
                        # prompts, fresh reloads): rebuild the context as a
                        # compact ledger IN PLACE and keep retrying with the
                        # tiny history — pausing here burned /continue cycles
                        # (both stalls in the 58k-char project session ended
                        # right after a successful compaction)
                        dlog("agent", "empty streak — compacting history in place, continuing")
                        self._clear_nudge()
                        self.compact()
                        self._empty_streak = 0
                        self.messages.append({
                            "role": "user",
                            "content": ("History was compacted to the ledger above. Do NOT "
                                        "re-read every file to re-orient — the ledger keeps "
                                        "the facts. Take the very next unresolved step of the "
                                        "task directly and issue exactly one tool call."),
                        })
                        self._recent_calls.clear()
                        time.sleep(1)
                        continue
                    if self._empty_streak >= 2:
                        # cheapest remaining mutation: drop the tool schemas
                        # (the grammar clamp is the trigger) at a short cap
                        self._retry_without_tools = True
                        self._compress_tool_results(
                            max(600, self.config.tool_result_history_chars // 2)
                        )
                        # drop the tool schemas: the server-side grammar clamps
                        # generation toward a call; without it the model can
                        # speak — a text reply breaks the EOS and re-arms tools
                        # on the next turn
                        self._retry_without_tools = True
                    if self._empty_streak >= 4:
                        # skeletonize: keep only a short head of each tool
                        # result. The facts they carried live in the ledger;
                        # anything needed later is one targeted read away.
                        for m in self.messages:
                            if m.get("role") == "tool":
                                raw = str(m.get("content") or "")
                                if len(raw) > 320:
                                    m["content"] = raw[:280] + "\n… (trimmed further for this retry)"
                    if self._nudge_index is None:
                        self._empty_nudge()
                    # nudged retries are non-identical — long backoffs only add
                # latency, so cool down modestly
                time.sleep(min(1 * attempt, 3))
                self.console.print(
                    f"[dim]Bad turn ({reason}); retrying (attempt {attempt}/{MAX_RETRIES})...[/dim]"
                )
                continue
            dlog("perf", "request completed in %.2fs (attempt %d)" % (time.monotonic() - stream_start, attempt))
            self._last_activity = time.monotonic()
            self._clear_nudge()
            # Mixed turn: the engine's tool-call parser sometimes streams its
            # complaint ("missing … function_calls wrapper") as content while
            # still delivering a valid tool call. Drop the error text — keep
            # the call and the conversation clean.
            if tool_calls and _looks_like_server_error(text):
                self.console.print(
                    f"[dim]server tool-call parser note: {truncate(text, 200)}[/dim]"
                )
                text = ""
            return text, tool_calls
        if (getattr(self, "_giveup_bounces", 0) < 1
                and (_looks_like_server_error(str(last_exc or ""))
                     or "function_calls" in str(last_exc or "")
                     or not last_exc)):
            # the model persisted in emitting broken wrappers; ONE clean-slate
            # bounce (a reload can't cure content-induced EOS anyway — the
            # progressive shrink above is what mutates the request)
            # the model persisted in emitting broken wrappers; bounce the
            # server once and give it one clean stream with the full retry
            # budget, before surfacing the give-up to the user.
            self._giveup_bounces = getattr(self, "_giveup_bounces", 0) + 1
            dlog("agent", "parse give-up → bouncing model for a final clean retry")
            self.console.print(
                "[dim]parse errors persist — bouncing the model for a final clean retry[/dim]"
            )
            self.unload_model()
            time.sleep(1)
            self._ensure_context_now()
            self._clear_nudge()
            self._empty_streak = 0
            self._nudge_index = None
            return self._chat_stream(tools=tools, quiet=quiet)
        self._clear_nudge()
        _error_trace("giving up after %d attempts: %s | last parse error: %s" % (
            MAX_RETRIES, last_exc or "bad turns", getattr(self, "_last_parse_error", None)))
        # post-mortem: dump the exact failing request for offline diagnosis
        from .debuglog import dump_json
        stamp = time.strftime("%H%M%S")
        dump_path = dump_json(
            "poison-%s.json" % stamp,
            {"last_parse_error": getattr(self, "_last_parse_error", None),
             "wire": ([{"role": m.get("role"),
                        "content": truncate(str(m.get("content") or ""), 1500),
                        "tool_calls": m.get("tool_calls")}
                       for m in (getattr(self, "_last_wire", self.messages))])},
        )
        dlog("agent", "failing request dumped to %s" % dump_path)
        self.console.print(f"[red]Giving up after {MAX_RETRIES} attempts: {escape(str(last_exc or 'bad turns'))}[/red]")
        self.console.print(
            "[dim]the model server is likely mid-load or busy — ask again in a moment "
            "(the message was dropped, so just retype it or press ↑ then Enter); "
            "if it keeps failing, /unload frees the model and taca reloads it on the next ask.[/dim]"
        )
        self._api_failed = True
        return "", []

    def _tool_parse_nudge(self) -> None:
        """Tell the model to re-emit its tool call; makes the retry non-identical."""
        if self._nudge_index is not None:
            return
        detail = str(getattr(self, "_last_parse_error", "") or "")
        detail_text = f' The server said: "{truncate(detail, 240)}"' if detail else ""
        extra = ""
        if "repeat limit" in detail.lower() or "repeat" in detail.lower():
            # a repetition loop wants the OPPOSITE of "emit the same again":
            # break the loop with an explicit different-next-step instruction
            extra = (" Your previous output was LOOPING and the server aborted it "
                     "(repeat limit). Do NOT repeat earlier phrases or tool calls. "
                     "Take the very next UNDONE step of the task and make exactly "
                     "one NEW tool call for it.")
        elif "write_file" in detail and ("wrapper" in detail or "encode" in detail):
            # long write payloads are the usual wrapper-format killer: give the
            # model a proven smaller shape instead of the same big block again
            extra = (" If the content is long, split it: write the file in parts "
                     "of at most 60 lines each (append via edit_file), or write a "
                     "shorter version first and extend it with edit_file.")
        elif "end of json" in detail.lower() or "json input" in detail.lower():
            # the tool call's ARGUMENTS were cut off mid-JSON (gpt-oss family):
            # make the retry structurally smaller, not a re-echo of the same
            extra = (" Your tool call's JSON was cut off mid-stream (incomplete). "
                     "Retry with a much SHORTER payload: split write_file into parts "
                     "of at most 40 lines, or pass fewer arguments in this call.")
        elif "'call:'" in detail.lower() or "call: prefix" in detail.lower():
            # nemotron family: the parser requires a literal 'call:' header at
            # the START of each function-call wrapper; the model skipped it
            extra = (" The server's tool-call parser expects each function-call "
                     "wrapper to START with the literal text call: . Emit exactly "
                     "ONE tool call for the same step, with NO prose before or "
                     "after it.")
        self.messages.append({
            "role": "user",
            "content": (
                "Your previous tool call was rejected by the server (missing/malformed "
                "call wrapper)." + detail_text + extra + " Emit the SAME step again, "
                "carefully in the proper function-call format."
            ),
        })
        self._nudge_index = len(self.messages) - 1

    def _empty_nudge(self) -> None:
        """After an empty turn: nudge the model to actually answer. The retry
        must differ from a request that produced nothing (identical repeats
        keep producing nothing)."""
        if self._nudge_index is not None:
            return
        if getattr(self, "_last_think_chars", 0) > 0:
            instruction = (
                "Your previous reply consisted ONLY of internal reasoning and NO "
                "visible answer (empty content). That reasoning is done — do NOT "
                "think in prose again. Reply NOW with the final answer or the "
                "function call itself, at most ONE short line before it."
            )
        elif getattr(self, "_retry_without_tools", False):
            instruction = (
                "Your previous reply came back EMPTY. Reply with PLAIN TEXT only: "
                "one short line saying the very next step you will take and which "
                "file it concerns. No tool call is available or needed this turn."
            )
        else:
            instruction = (
                "Your previous reply came back EMPTY (no text and no tool call — the "
                "server swallowed it). Do not repeat earlier tool calls when they "
                "already succeeded. Either finish the task with the answer, or take "
                "the very next unresolved step and issue exactly one new tool call "
                "in the proper function-call format."
            )
        self.messages.append({"role": "user", "content": instruction})
        self._nudge_index = len(self.messages) - 1

    def _clear_nudge(self) -> None:
        if self._nudge_index is not None and self._nudge_index < len(self.messages):
            del self.messages[self._nudge_index]
        self._nudge_index = None

    # requirement-line vocabulary: standing (multi-turn) instructions
    _CONSTRAINT_RE = re.compile(
        r"\b(keep|must|never|always|ensure|do not|don'?t|follow|only|remai[ns]"
        r"|self-?contained|independently|modular|readable|testable|separation "
        r"of concerns|clean architecture|solid principles)\b", re.I)

    def _log_mark(self) -> int | None:
        """Current length of the on-screen agent log (None outside the REPL
        UI / in tests with a plain console)."""
        sink = getattr(self.console, "file", None)
        text_log = getattr(sink, "log", None)
        if not isinstance(text_log, dict):
            return None
        return len(text_log["text"])

    def _log_retract(self, mark: int | None) -> None:
        """Roll the on-screen log back to a mark (the full text stays in the
        model context — only the display forgets it)."""
        sink = getattr(self.console, "file", None)
        if hasattr(sink, "truncate_to"):
            try:
                sink.truncate_to(mark)
            except Exception:
                pass

    def _absorb_user_constraints(self, text: str) -> None:
        """Deterministic requirement persistence. Requirement-style lines from
        the USER'S OWN prompt are captured verbatim and re-stated at the
        attention edge (the ledger pin) whenever the retained history no
        longer carries them — and re-embedded into every compaction ledger
        as C| records, no summarizer deciding their fate. Follow-up tasks
        like 'organize the folders' keep the original 'Keep each pattern
        self-contained, modular…' constraints binding."""
        for raw in (text or "").splitlines():
            line = raw.strip()
            if not (25 <= len(line) <= 220):
                continue
            if line.lower().startswith(("project ", "prompt:", "task:")):
                continue
            if not self._CONSTRAINT_RE.search(line):
                continue
            key = line.lower()[:80]
            if any(key == c.lower()[:80] for c in self.user_constraints):
                continue
            self.user_constraints.append(line[:220])
            if len(self.user_constraints) > 12:
                self.user_constraints.pop(0)

    def _consume_stream(self, stream, quiet: bool = False) -> tuple[str, list[dict]]:
        parts: list[str] = []
        fragments: dict[int, dict] = {}
        # harmony/reasoning models (gpt-oss…) stream their chain-of-thought
        # into delta.reasoning BEFORE any content: run-20261226-132824.log
        # died on a model that "thought" the entire reply away and returned
        # content:"" — tracked here (marker + nudge + bigger escape budget).
        self._last_think_chars = 0
        self._stream_log_mark = None  # where this reply's display started
        think_marker = 0
        think_dots_printed = 0  # live reassurance dots printed inline
        try:
            for event in stream:
                if self.cancel_requested.is_set():
                    break
                if not event.choices:
                    continue
                delta = event.choices[0].delta
                if delta is None:
                    continue
                think = getattr(delta, "reasoning", None)
                if think:
                    self._last_think_chars += len(think)
                    self._think_capable = True
                    if not quiet and self._last_think_chars - think_marker >= 256:
                        think_marker = self._last_think_chars
                        # live reassurance: the model IS generating, not hung
                        think_dots_printed += 1
                        self.console.print("[dim]·[/dim]", end="")
                content = getattr(delta, "content", None)
                if content:
                    if not parts and not quiet:
                        if think_dots_printed:
                            # the dots ran inline; break the line so the answer
                            # text (and later the ⏺ tool-call line) starts clean
                            think_dots_printed = 0
                            self.console.print()
                        self._stream_log_mark = self._log_mark()
                    parts.append(content)
                    if not quiet:
                        self.console.print(content, highlight=False, markup=False, end="", soft_wrap=True)
                for tc in getattr(delta, "tool_calls", None) or []:
                    index = tc.index if tc.index is not None else 0
                    slot = fragments.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if getattr(tc, "id", None):
                        slot["id"] = tc.id
                    if getattr(tc.function, "name", None):
                        slot["name"] += tc.function.name
                    if getattr(tc.function, "arguments", None):
                        slot["arguments"] += tc.function.arguments
        except RETRYABLE as exc:
            # a stream that DIED mid-generation is not an empty response: it
            # produced REAL WORK. (a) streamed text — keep it; (b) streamed
            # tool-call fragments (the big write_file case: call XML comes
            # silently) — keep those too. A wrapper may be complete even when
            # the stream closes abnormally; downstream encode/parse checks
            # catch a broken one with a nudge, but a VALID streamed call must
            # never be discarded and re-asked (30-60s regenerating it).
            salvaged_text = "".join(parts)
            if not fragments and len(salvaged_text) < 20:
                # truly nothing: transient failure, worth a retry
                raise
            dlog("agent", "stream cut after %.0fs — salvaging %d chars, %d call fragment(s)"
                 % (time.monotonic() - stream_start, len(salvaged_text), len(fragments)))
            if not quiet:
                self.console.print()
                self.console.print("[dim]⏺ stream cut — salvaging work from the interrupted stream[/dim]")
            tool_calls = [
                {
                    "id": spec["id"] or f"call_{i}",
                    "type": "function",
                    "function": {"name": spec["name"], "arguments": spec["arguments"] or "{}"},
                }
                for i, (_, spec) in enumerate(sorted(fragments.items(), key=lambda kv: kv[0]))
            ]
            return salvaged_text, tool_calls
        text = "".join(parts)
        if (text or think_dots_printed) and not quiet:
            # end the streamed line — also when a tool-call-only turn printed
            # dots but no text (otherwise the ⏺ glue-jumps onto the dot run)
            self.console.print()
        tool_calls = [
            {
                "id": spec["id"] or f"call_{i}",
                "type": "function",
                "function": {"name": spec["name"], "arguments": spec["arguments"] or "{}"},
            }
            for i, (_, spec) in enumerate(sorted(fragments.items(), key=lambda kv: kv[0]))
        ]
        return text, tool_calls

    def _recover_truncated_write(self, raw_args: str) -> dict | None:
        """Best-effort partial write from a tool call whose JSON arguments were
        cut mid-stream: extracts path + the streamed prefix of the content
        string, writes it, and tells the model to extend via edit_file."""
        import re as _re
        path_m = _re.search(r'"path"\s*:\s*"([^"\\]+)"', raw_args)
        if not path_m:
            return None
        rel = path_m.group(1)
        m = _re.search(r'"content"\s*:\s*"', raw_args)
        if not m:
            return None
        partial = raw_args[m.end():]
        nl = partial.rfind("\\n")
        if nl != -1:
            partial = partial[:nl]
        for src, dst in (("\\n", "\n"), ("\\t", "\t"), ('\\"', '"'), ("\\\\", "\\")):
            partial = partial.replace(src, dst)
        from .tools.base import ToolError, truncate
        from .tools.fs import write_file
        try:
            out = write_file(self.workspace, rel, partial, apply=True)
        except ToolError:
            return None
        out["recovered_from"] = ("truncated call: wrote the streamed prefix (%d chars); "
                                 "extend the file with edit_file, using the file's "
                                 "last line as old_string" % len(partial))
        out["action"] = "partially written"
        out["diff"] = truncate(out.get("diff", ""), 20000)
        return out

    # -- tools ----------------------------------------------------------------

    def _execute_tool_call(self, call: dict) -> str:
        fn = call["function"]
        name, raw_args = fn["name"], fn["arguments"]
        # duplicate-execution guard: the exact same call repeated means
        # looping. Destructive scaffolds (create_project) block on the SECOND
        # attempt (running once is enough; a repeat just clutters or fails);
        # other tools block on the third.
        from collections import deque
        key = (name, (raw_args or "").strip())
        self._recent_calls = getattr(self, "_recent_calls", deque(maxlen=12))
        seen = list(self._recent_calls).count(key)
        threshold = 1 if name == "create_project" else 2
        if seen >= threshold:
            self.console.print("[yellow]skipped a repeated tool call — nudging a different approach[/yellow]")
            from .debuglog import dlog
            dlog("tool", "duplicate blocked: %s %s" % (name, truncate(raw_args, 120)))
            if name == "create_project":
                return json.dumps({
                    "error": "create_project with these exact arguments ALREADY ran — the project "
                             "exists. Do not re-create it. Also do NOT create a duplicate project "
                             "under a different folder or the workspace root: list_dir to find the "
                             "existing project, then continue writing the implementation into it "
                             "via write_file/edit_file.",
                })
            return json.dumps({
                "error": "This exact call already ran twice with this result. Do NOT repeat it; "
                         "use a different tool or changed arguments.",
            })
        self._recent_calls.append(key)
        # alias table: models invent tool names ("search", "list_files") —
        # resolve them to real tools instead of a lost turn
        ALIASES = {"search": "grep_search", "list_files": "list_dir",
                   "list": "list_dir", "grep": "grep_search",
                   "read": "read_file", "write": "write_file",
                   "edit": "edit_file"}
        if name in ALIASES and name not in TOOLS_BY_NAME:
            from .debuglog import dlog as _dlog
            _dlog("tool", "alias %s -> %s" % (name, ALIASES[name]))
            name = ALIASES[name]
            fn["name"] = name
            raw_args = raw_args or "{}"
        spec = TOOLS_BY_NAME.get(name)
        self.console.print(f"[bold cyan]⏺[/bold cyan] [cyan]{escape(name)}[/cyan]({escape(self._short_args(raw_args))})")
        if spec is None:
            return json.dumps({"error": f"Unknown tool: {name}. Available: {', '.join(TOOLS_BY_NAME)}"})
        try:
            args = json.loads(raw_args) if raw_args else {}
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except ValueError as exc:
            # truncated call recovery: salvage the streamed partial write_file
            # instead of losing the whole 30-60s generation (the content field
            # streams BEFORE the JSON tail is cut)
            if name == "write_file" and raw_args:
                recovered = self._recover_truncated_write(raw_args)
                if recovered:
                    self.console.print("[yellow]⏻ truncated-call recovery — partial content written[/yellow]")
                    return json.dumps(recovered)
            return json.dumps({"error": f"Malformed tool arguments: {exc}; resend valid JSON arguments "
                                        "with a SHORTER payload (split into parts of ~40 lines)."})

        # tool-shape confusion: weak models graft edit_file's old_string/
        # new_string onto write_file (and write_file's content onto
        # edit_file). Intercept BEFORE the approval flow: the model gets an
        # actionable redirect in one turn, and the user never sees an
        # approval prompt for a call that is doomed anyway.
        _SHAPE = {"write_file": ("old_string", "new_string"), "edit_file": ("content",)}
        intruder = _SHAPE.get(name)
        if intruder and any(k in args for k in intruder):
            from .debuglog import dlog as _dl
            _dl("tool", "shape-confused %s call intercepted (%s)" % (
                name, ",".join(k for k in intruder if k in args)))
            if name == "write_file":
                msg = ("write_file does not take %s — write_file replaces the ENTIRE file: "
                       "write_file(path, content). For a targeted replacement inside an "
                       "existing file use edit_file(path, old_string, new_string)." %
                       " or ".join(k for k in intruder if k in args))
            else:
                msg = ("edit_file does not take `content` — it replaces an exact snippet: "
                       "edit_file(path, old_string, new_string). To rewrite the ENTIRE "
                       "file use write_file(path, content).")
            return json.dumps({"error": msg})

        if spec.name == "run_shell":
            from .tools.shell import read_shortcut_note
            note = read_shortcut_note(json.loads(raw_args or "{}").get("command", ""))
            if note:
                self.console.print("  [yellow]read shortcut redirected to the code tools[/yellow]")
                return json.dumps({"error": note})
        auto_done = False  # /auto outside-write escalation handled this call
        taxonomy = getattr(self, "task_taxonomy", None)
        if taxonomy and spec.name == "write_file":
            # prescribed-taxonomy audit BEFORE any approval/execution: a
            # known GoF pattern in the wrong category is refused outright
            # (never even previews), so the model re-places it.
            viol = _taxonomy_violation(
                taxonomy, str(json.loads(raw_args or "{}").get("path", "")))
            if viol:
                from .debuglog import dlog as _dl
                _dl("agent", "taxonomy violation refused: %s" % viol)
                return json.dumps({"error": viol})
        if spec.name == "run_shell" and self.approval == "auto":
            # nobody previews commands in auto mode — enforce workspace-only
            # writes (in ask mode the user explicitly approves the preview).
            from .tools.shell import ensure_workdir_only
            try:
                ensure_workdir_only(self.workspace, json.loads(raw_args or "{}").get("command", ""))
            except ToolError as exc:
                # The /auto jail stops here: a write that reaches outside the
                # workspace is NEVER silent — neither auto-executed nor
                # auto-refused. It escalates to the real approval prompt
                # every time (user rule: deleting/uninstalling outside the
                # folder must always ask). "always" grants the command at
                # hand only; the next outside write asks again.
                auto_done = True
                self.console.print(
                    "  [yellow]writes outside the workspace — asking[/yellow] "
                    f"[dim]{truncate(str(exc), 160)}[/dim]"
                )
                decision = self._request_approval(spec, args)
                if decision in ("yes", "always"):
                    result = self._call_handler(spec, args)
                else:
                    self.console.print("  [yellow]declined — task paused[/yellow]")
                    result = {
                        "status": "denied",
                        "summary": "The user declined a write outside the workspace."
                        + (f' User instruction instead: "{self._decline_note}"'
                           if self._decline_note else ""),
                    }
                    self._denied = True
            except Exception:
                return json.dumps({"error": "Malformed command for run_shell."})
        if not auto_done:
            if spec.destructive and self.approval == "ask" and not self.trust_session:
                decision = self._request_approval(spec, args)
                if decision == "always":
                    self.trust_session = True
                    self.console.print(
                        "[yellow]Won't ask again this session — [bold]/ask[/bold] resets it.[/yellow]"
                    )
                    result = self._call_handler(spec, args)
                elif decision == "yes":
                    result = self._call_handler(spec, args)
                else:
                    self.console.print("  [yellow]declined — task paused[/yellow]")
                    result = {
                        "status": "denied",
                        "summary": "The user declined this action." + (
                            f' User instruction instead: "{self._decline_note}"'
                            if self._decline_note else ""
                        ),
                    }
                    self._denied = True
            else:
                result = self._call_handler(spec, args)

        if fn.get("name") == "run_shell" and isinstance(result, dict):
            # only BUILD/TEST-shaped run_shell calls satisfy the verify gate
            # (`mkdir -p` exit 0 is NOT a build); command in scope here
            command = str((args or {}).get("command") or "")
            if (result.get("exit_code") == 0
                    and getattr(self, "_wrote_files", False)
                    and _looks_like_build_cmd(command)):
                self._verified_build = True
                from .debuglog import dlog as _dl
                _dl("agent", "verified_build satisfied by: %s" % command[:80])
        # prescribed-taxonomy check stamp (ALL stacks: the note is generic,
        # the audit layer is the only domain-specific part and stays dormant
        # unless the user's taxonomy IS the GoF trio)
        taxonomy = getattr(self, "task_taxonomy", None)
        if (taxonomy and isinstance(result, dict) and "error" not in result
                and spec.name in ("write_file", "edit_file")):
            note = _taxonomy_note(taxonomy, str(result.get("path", "")))
            if note:
                result["taxonomy"] = note
        rendered = json.dumps(result, indent=2, default=str)
        self._print_tool_output(rendered, name=name)
        from .debuglog import dlog
        dlog("tool", "executed %s (%d bytes result)" % (name, len(rendered)))
        return truncate(rendered, self.config.tool_result_history_chars)

    def _request_approval(self, spec, args: dict) -> str:
        """Ask at the prompt; the main thread resolves it from user input."""
        if spec.name == "run_shell":
            from .tools.shell import describe_shell, shell_write_paths
            cmd = str(args.get("command") or "")
            writes = shell_write_paths(cmd)
            from rich.console import Group
            rows = [Text("$ " + cmd[:350], "bold yellow")]
            if writes:
                rows.append(Text("  writes: " + ", ".join(writes), "bold red"))
            self.console.print(Panel(
                Group(Text(describe_shell(cmd), "bold"), *rows),
                title="run_shell — what this does", border_style="yellow",
            ))
        preview = None
        if spec.name in ("edit_file", "write_file"):
            try:
                preview = spec.handler(self.workspace, **{**args, "apply": False}).get("diff")
            except Exception:
                # ToolError (invalid path/content) AND unexpected kwargs — a
                # preview is cosmetic and must never kill the task: a
                # write_file(old_string=…) call used to raise TypeError here
                # and crash the run BEFORE the model even got an error
                # message back (live session 2026-12-25).
                preview = None
        if preview:
            info = self._diff_block(str(preview), self._DIFF_PREVIEW)
            if info["rows"]:
                from rich.console import Group
                self.console.print(Panel(
                    Group(*info["rows"]),
                    title=f"preview: {spec.name} — [green]+{info['added']}[/green] [red]-{info['removed']}[/red]",
                    border_style="yellow",
                ))
            else:
                self.console.print(
                    Panel(escape(str(preview)) if preview else "(no changes)",
                          title=f"preview: {spec.name}", border_style="yellow")
                )
        else:
            shown = spec.preview_arg(args) if spec.preview_arg else json.dumps(args, default=str)
            self.console.print(f"  [yellow]{escape(str(shown)[:400])}[/yellow]")

        self._decline_note = None
        pending = {"answer": None, "instruction": None}
        self._approval_pending = pending
        pending["event"] = threading.Event()
        self.console.print(
            "[magenta]?[/magenta] "
            f"{spec.name} — allow this action?  "
            "[dim](↑/↓ switch in the input field, Enter = Yes, or type an instruction and press Enter)[/dim]"
        )
        pending["event"].wait()
        self._approval_pending = None
        self._decline_note = pending["instruction"]
        return pending["answer"] or "no"

    def resolve_approval(self, line: str) -> bool:
        """Main thread: answer a pending approval prompt. True if resolved."""
        pending = self._approval_pending
        if pending is None:
            return False
        answer = (line or "").strip().lower()
        if answer == "" or answer.startswith("1") or answer in ("y", "yes"):
            pending["answer"] = "yes"          # Enter commits the default: Yes
        elif answer.startswith("2") or answer in ("a", "always"):
            pending["answer"] = "always"
        elif answer.startswith("3") or answer in ("n", "no"):
            pending["answer"] = "no"
        else:
            pending["answer"] = "no"
            pending["instruction"] = line
        self._approval_pending = None
        pending["event"].set()
        return True

    def deny_pending(self) -> None:
        pending = self._approval_pending
        if pending is not None:
            if pending.get("kind") == "apikey":
                pending["key"] = None
                pending["skipped"] = True
            else:
                pending["answer"] = "no"
            pending["event"].set()

    def _call_handler(self, spec, args: dict) -> dict:
        if spec.name == "map_project":
            return self._map_handler(spec, args)
        try:
            return spec.handler(self.workspace, **args)
        except ToolError as exc:
            return {"error": str(exc)}
        except (FileNotFoundError, NotADirectoryError) as exc:
            return {"error": str(exc)}
        except TypeError as exc:
            return {"error": f"Bad arguments for {spec.name}: {exc}"}
        except Exception as exc:  # unexpected; keep the loop alive
            return {"error": f"{type(exc).__name__}: {exc}"}

    def _map_handler(self, spec, args: dict) -> dict:
        """map_project with a repeat guard: the 3k-char map costs context
        every time it runs, and models re-run it to 're-orient' — if the SAME
        map already lives in the history, answer with a stub instead. After a
        compaction drops it, the full map is allowed again."""
        try:
            result = spec.handler(self.workspace, **args)
        except ToolError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
        map_text = str(result.get("map") or "")
        if not map_text:
            return result
        # the printed map (hash fingerprint) survives json.dumps in history
        # verbatim, so a literal substring check is escape-proof
        uid = "mapid:" + hashlib.md5(map_text.encode()).hexdigest()[:10]
        result["map_id"] = uid
        in_history = uid in "".join(str(m.get("content") or "") for m in self.messages
                                    if m.get("role") == "tool")
        if getattr(self, "_last_map_uid", None) == uid and in_history:
            counts = f"{result.get('file_count', 0)} files · {result.get('symbol_count', 0)} symbols"
            return {
                "root": result.get("root"),
                "unchanged_note": "the SAME project map is already in this "
                "conversation's history (earlier map_project result, " + uid + ") — do not "
                "re-map; use that section, then grep/read specific files; (" + counts + ")",
            }
        self._last_map_uid = uid
        return result

    # -- context management ---------------------------------------------------

    def prompt_token_budget(self) -> int:
        """Max prompt tokens: num_ctx minus output headroom and the token
        cost of the tool-schema block in the chat template. Conservative
        char→token ratio (3.2 chars/token) so JSON/code never undercount.
        The floor covers the system prompt + working room: a budget below
        that makes _enforce_budget re-compact every turn (a post-compaction
        system+ledger history is ALWAYS over such a budget), which churns
        the model into an endless compact/fallback loop."""
        headroom = max(256, int(getattr(self.config, "context_output_headroom_tokens", 1024)))
        tools_chars = len(json.dumps(OPENAI_TOOL_SPECS, default=str))
        tools_tokens = tools_chars // 3
        floor = len(self.system_prompt()) * 3 // 8 + 600
        budget_tokens = max(floor, self._effective_num_ctx() - headroom - tools_tokens)
        return budget_tokens

    def _token_budget_chars(self) -> int:
        # 2.6 chars/token is the real density of code/JSON history (chars/3
        # undercounted by ~900 tokens at 18k chars — exactly the zone where
        # requests started overflowing the window despite "fitting the budget")
        return int(self.prompt_token_budget() * 2.6)

    def _compress_tool_results(self, cap: int | None = None) -> None:
        """Shrink old tool results in history; keep statuses/errors/ids."""
        cap = cap or self.config.tool_result_history_chars
        changed = 0
        for m in self.messages:
            if m.get("role") != "tool":
                continue
            raw = str(m.get("content") or "")
            if len(raw) <= cap:
                continue
            marker = '... [+%d chars trimmed from history; full result retained in the debug log]' % (len(raw) - cap)
            m["content"] = raw[:cap - len(marker)] + marker
            changed += 1
        if changed:
            from .debuglog import dlog
            dlog("budget", "compressed %d tool results to %d chars" % (changed, cap))

    def _enforce_budget(self) -> None:
        """Dynamic token budget: compact (summarize) then, if still over,
        drop the oldest turns; never break a tool-call pair or touch the
        system prompt / the current user request."""
        budget = self._token_budget_chars()
        size = self._size()
        if size <= budget:
            return
        from .debuglog import dlog
        dlog("budget", "prompt %d chars > %d budget — compacting" % (size, budget))
        if self.config.auto_compact:
            self.compact()
        self._compress_tool_results()
        size = self._size()
        if size <= budget:
            return
        dlog("budget", "still %d chars after compaction — dropping oldest turns" % size)
        while self._size() > budget and len(self.messages) > 3:
            self.messages.pop(1)  # keep system prompt at index 0
        self._repair_tool_pairs()

    def _trim(self) -> None:
        budget = max(self.config.max_context_chars, self._token_budget_chars())
        while self._size() > budget and len(self.messages) > 3:
            self.messages.pop(1)  # keep system prompt at index 0
        self._repair_tool_pairs()

    def _repair_tool_pairs(self) -> None:
        """Drop tool results whose assistant tool_calls message was trimmed."""
        tool_call_ids = {
            tc["id"]
            for m in self.messages
            if m.get("role") == "assistant"
            for tc in (m.get("tool_calls") or [])
        }
        self.messages = [
            m
            for m in self.messages
            if m.get("role") != "tool"
            or "tool_call_id" not in m
            or m["tool_call_id"] in tool_call_ids
        ]

    def _size(self) -> int:
        return sum(
            len(str(m.get("content") or "")) + len(json.dumps(m.get("tool_calls") or "", default=str))
            for m in self.messages
        )

    # -- CTXL: machine-only conversation ledger -------------------------------
    # History is compressed into dense single-letter records (state, not
    # prose). Output size depends on TASK STATE, not history volume, so it
    # scales to arbitrarily large tasks/codebases: contents are never kept —
    # the ledger stores paths + pointer facts and the agent re-reads files
    # with its tools when detail is needed again.

    _LEDGER_TAGS = tuple("GXNAEKC")

    _LEDGER_PROMPT = (
        "Compress the ENTIRE conversation above into a machine state ledger. "
        "Reply ONLY with ledger records, one per line: tag|data — tags:\n"
        "G|goal (under 40 chars)\n"
        "X|finished step (under 40 chars, verb first)\n"
        "N|next unresolved step (verb first)\n"
        "A|path|fact — a hard fact about a file worth keeping (symbol, key "
        "line, contract); 'A|repo|fact' for a repo-wide fact; path short, "
        "dirs abbreviated (s/t/m.py)\n"
        "E|path|error-token|+ (resolved) or ! (unresolved)\n"
        "K|name=value — a decision, constant or command that still matters\n"
        "C|constraint — a STANDING user instruction or exclusion that must "
        "keep being honored (e.g. 'C|skip=README,CLAUDE.md'). If the user "
        "said do-not/do-not-read anything, it goes here verbatim-terse\n"
        "Rules: NO prose, NO articles, NO code, NO quotes. Abbreviate "
        "ruthlessly; omit anything re-derivable by reading the file or repo; "
        "merge similar facts; total output under 1200 chars. Facts that save "
        "a future re-read of the same file (key symbols/signatures) are the "
        "only A| records worth keeping.\n"
        "If the history contains a map_project (symbol index) output, "
        "DISTILL it into up to 15 A|repo|… records (file → key symbols) so "
        "the map survives compaction — the next context must never need to "
        "re-map what is already mapped. X| records saying the map was taken "
        "must exist.\n"
        "Example:\n"
        "G|wire CTXL compaction\n"
        "X|banner shows turns+ctx\n"
        "X|auto-continue budgets added\n"
        "N|pty-verify ledger compaction\n"
        "A|s/t/a.py@agent|compact() 810;_LEDGER at 830\n"
        "E|tests/t|msg-marker|+\n"
        "K|compact_ledger_chars=1600\n"
        "C|skip=README,CLAUDE"
    )

    _CTX_HEADER = (
        "CTX machine-ledger from prior work (G=goal X=done N=next "
        "A|path|=kept file fact E|path|err|+/!=fixed/unresolved K=name=value "
        "C=standing user constraint; verify file state with tools, re-read "
        "for details):\n"
    )

    @classmethod
    def _ledger_shaped(cls, text: str) -> bool:
        """Heuristic: every line starts 'TAG|' with a known tag."""
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        return (
            len(lines) >= 1
            and all(ln.split("|", 1)[0] in cls._LEDGER_TAGS for ln in lines)
            and any(ln.startswith(("G|", "X|", "N|")) for ln in lines)
        )

    @staticmethod
    def _strip_fences(text: str) -> str:
        t = text.strip()
        if t.startswith("```"):
            t = t.lstrip("`").lstrip(" \t\r\n")
            close = t.rfind("```")
            t = t[:close] if close != -1 else t
        return t.strip()

    def _summarizer_transcript(self, factor: float = 1.0, overhead: int = 0) -> str:
        """The transcript fed to the compactor, capped so the ENTIRE summarize
        request always fits the model's context window. Real token density of
        code/JSON history is ~2.6 chars/token — chars÷4 underestimates, and
        the first version of this cap budgeted only the transcript while the
        ledger prompt + prior ledger rode on top (~+1.1k tokens), which still
        overflowed num_ctx 8192 and returned EMPTY forever
        (run-20261224-091835.log). Cap = (num_ctx − headroom) × 3 × 0.8 ×
        factor − overhead; when over, keep the head (the goal) and the tail
        (the freshest state), drop the middle."""
        parts = [
            f"[{m['role']}]: {truncate(str(m.get('content') or self._call_summary(m)), 800)}"
            for m in self.messages
        ]
        headroom = max(256, int(getattr(self.config, "context_output_headroom_tokens", 1024)))
        total = int((self._effective_num_ctx() - headroom) * 3.0 * 0.8 * factor)
        cap = max(2000, total - max(0, overhead))
        text = "\n".join(parts)
        if len(text) <= cap:
            return text
        head = int(cap * 0.25)
        dropped = len(text) - cap
        return (
            text[:head].rsplit("\n", 1)[0]
            + f"\n…[{dropped:,} chars of history dropped]…\n"
            + text[-(cap - head):].lstrip("\n")
        )

    @classmethod
    def _extract_ledger(cls, text: str) -> str:
        """Weak models often wrap the records in prose ('Sure, here is the'
        state...). Pull every TAG|record line out of any reply; only accept
        when enough real records survive."""
        records = []
        for ln in text.splitlines():
            ln = ln.strip()
            tag = ln.split("|", 1)[0]
            if "|" in ln and tag in cls._LEDGER_TAGS:
                records.append(ln)
        if len(records) >= 2 and any(r.startswith(("G|", "X|", "N|")) for r in records):
            return "\n".join(records)
        return ""

    def _prior_ledger(self) -> str:
        """The CTXL body of the previous compaction, if any. Fed back into the
        summarizer so accumulated project/task facts merge forward instead of
        being rediscovered every compaction round."""
        for m in self.messages:
            content = str(m.get("content") or "")
            if m.get("role") == "user" and self._CTX_HEADER[:12] in content:
                body = content.split(self._CTX_HEADER, 1)[-1]
                return body.rsplit("\n\nContinue", 1)[0].strip()
        return ""

    def _ledger_request(self, repair: bool = False, prior: str = "",
                        transcript: str = "") -> dict:
        nudge = (
            "\nYour previous reply broke the format. Resend it as ledger "
            "records only (tag|data lines, tags G X N A E K), nothing else."
            if repair else ""
        )
        prior_block = (
            "A PRIOR LEDGER follows. Carry its A| (file facts), K| (decisions) "
            "AND C| (user constraints) records forward UNCHANGED; refresh "
            "X|/E|/N| to the current state; add what the new turns learned.\n"
            + prior.strip() + "\n\n"
        ) if prior.strip() else ""
        body = prior_block + self._LEDGER_PROMPT + nudge
        if transcript:
            # the summarize request is a STANDALONE bounded message — the live
            # conversation must never ride along unbounded (it overflowed the
            # model window and the compactor answered empty forever)
            body += "\n\nTRANSCRIPT OF THE CONVERSATION TO COMPRESS:\n" + transcript
        return {"role": "user", "content": body}

    def _fallback_handoff(self, transcript: str) -> str:
        """When the summarizer fails twice, the resume context still needs to
        be actionable. Include facts taca can extract WITHOUT the model: the
        original request, the file trail, and the last activity — a bare
        truncated transcript read as 'no prior context' to the model."""
        first_user = next((str(m.get("content") or "") for m in self.messages
                           if m.get("role") == "user"), "")
        trail: list = []
        for m in self.messages:
            for tc in (m.get("tool_calls") or []):
                fn = tc.get("function", {}).get("name", "?")
                if fn in ("write_file", "edit_file"):
                    try:
                        args = json.loads(tc.get("function", {}).get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    trail.append(f"{fn}({args.get('path', '?')})")
                else:
                    trail.append(fn)
        facts = [
            "FACTS extracted by taca (deterministic, trustworthy):",
            "ORIGINAL TASK: " + truncate(first_user, 300),
            "USER REQUIREMENTS (standing): " + (
                " ; ".join(c[:160] for c in self.user_constraints[-6:])
                if self.user_constraints else "(none captured)"),
            "USER ASKS THIS SESSION: " + (
                " | ".join(p.strip().replace("\n", " ⏎ ")[:100]
                           for p in self.user_prompts[-5:])
                if self.user_prompts else "(none)"),
            "TOOL TRAIL (early→late): " + (" → ".join(trail[:14]) if trail else "(none)"),
        ]
        return "\n".join(facts) + "\nHISTORY EXCERPT:\n" + truncate(transcript, 6000)

    def compact(self, label: str = "Compacting conversation") -> None:
        """Compress history into the CTXL machine ledger (state, not prose),
        bounded by config.compact_ledger_chars so the resumed context is tiny
        no matter how much history there was. Falls back to a plain-truncation
        handoff if the model can't emit the grammar."""
        if len(self.messages) < 2:
            self.console.print("[dim]Nothing to compact.[/dim]")
            return
        self.ensure_system()
        before = self._size()
        # first attempt gets the full transcript; the repair attempt gets a
        # smaller one (the empty-turn nudges grow the request, and a request
        # that just overflowed must shrink, not grow). The request overhead
        # (ledger prompt + prior ledger + nudge slop) rides on top of the
        # transcript, so the transcript budget is window-safe total MINUS it.
        prior = self._prior_ledger()
        # the SYSTEM prompt rides on the compaction wire too — budget it
        request_overhead = len(prior) + len(self._LEDGER_PROMPT) + len(self.system_prompt()) + 400
        for attempt, factor in ((False, 1.0), (True, 0.6)):
            transcript = self._summarizer_transcript(factor, overhead=request_overhead)
            self._compacting = True
            self._compacting_label = label
            self._compacting_started = time.monotonic()
            try:
                ledger, _ = self._chat_stream(
                    tools=None, quiet=True,
                    messages=[
                        {"role": "system", "content": self.system_prompt()},
                        self._ledger_request(repair=attempt, prior=prior, transcript=transcript),
                    ],
                )
            finally:
                self._compacting = False
            ledger = self._strip_fences(ledger)
            if not self._ledger_shaped(ledger):
                # chatty wrapper prose around clean records is common — strip it
                ledger = self._extract_ledger(ledger)
            if self._ledger_shaped(ledger):
                break
        else:
            handoff = self._fallback_handoff(transcript)
            self.messages = [
                {"role": "system", "content": self.system_prompt()},
                {"role": "user", "content": f"Earlier work summary:\n{handoff}\n\nContinue from here."},
            ]
            self.console.print(
                f"[dim]compacted {before:,} → {len(handoff):,} chars (prose fallback)[/dim]"
            )
            return
        cap = max(300, int(getattr(self.config, "compact_ledger_chars", 1600) or 1600))
        # session memory survives EVERY compaction deterministically — the
        # summarizer never decides its fate (user: "the whole context of each
        # prompt must be remembered"): every standing requirement as C|, and
        # every user ask of the session as a P| digest. /clear releases all.
        extra: list[str] = []
        missing = [c for c in self.user_constraints
                   if c[:60].lower() not in ledger.lower()]
        for c in missing[-8:]:
            extra.append("C|user-requirement: " + c[:160])
        budget = cap // 2 - sum(len(x) + 1 for x in extra)
        for p in reversed(getattr(self, "user_prompts", [])[-10:]):
            line = "P|user-ask: " + p.strip().replace("\n", " ⏎ ")[:150]
            if line[:38].lower() in ledger.lower():
                continue
            if len(line) + 1 > budget:
                break
            budget -= len(line) + 1
            extra.append(line)
        if extra:
            ledger = truncate(ledger, max(300, cap - sum(len(x) + 1 for x in extra))
                              ).rstrip("\n") + "\n" + "\n".join(extra)
        ledger = ledger.strip()
        self.messages = [
            {"role": "system", "content": self.system_prompt()},
            {"role": "user", "content": self._CTX_HEADER + ledger + "\n\nContinue the task."},
        ]
        from .debuglog import dlog
        dlog("compact", "ledger %d chars" % len(ledger))
        self.console.print(f"[dim]compacted {before:,} → {len(ledger):,} chars (CTX ledger)[/dim]")

    @staticmethod
    def _call_summary(message: dict) -> str:
        calls = message.get("tool_calls") or []
        return (
            f"tool_use({', '.join(c.get('function', {}).get('name', '?') for c in calls)})"
            if calls
            else ""
        )

    # -- queued input ---------------------------------------------------------

    def queue_input(self, text: str) -> None:
        self._queue.append(text)

    def pop_queued(self) -> str | None:
        return self._queue.popleft() if self._queue else None

    _QUESTION_STOP_RE = re.compile(
        r"\b(wrote|written|created|fixed|added|updated|implemented|completed"
        r"|passed|done|found|deleted|removed|replaced|verified)\b", re.I)

    def ended_with_question(self) -> bool:
        """True when the LAST assistant turn is a question-only reply: the
        model stepped back to ask the user (run_task_chain stops before it
        so the answer lands first). Conservative: no tool calls this turn,
        short, ends with '?', and carries no completed-work narrative — a
        status summary that happens to end with a question keeps the chain
        running."""
        for m in reversed(self.messages):
            if m.get("role") == "assistant":
                content = str(m.get("content") or "").strip()
                if not content or m.get("tool_calls") or len(content) > 500 \
                        or not content.endswith("?"):
                    return False
                return not self._QUESTION_STOP_RE.search(content)
        return False

    def _absorb_queued(self) -> None:
        """Drain plain-text queued items INTO the live context between turns
        (user rule 2026-12-28: input typed while working is not a queue — it
        joins the running task directly, the model reads it on its next
        turn). Slash commands stay queued; the chain executes them after the
        task ends. Questions ride the question framing, everything else the
        part-of-the-effort framing — same rules as combined tasks."""
        requeued = []
        absorbed = 0
        while True:
            try:
                item = self._queue.popleft()
            except IndexError:
                break
            if item.startswith("/"):
                requeued.append(item)
                continue
            if _is_informational_question(item):
                content = self._QUESTION_COMBINED_NOTE.format(text=item)
            else:
                content = self._COMBINED_NOTE.format(text=item)
            self.messages.append({"role": "user", "content": content})
            self._absorb_user_constraints(item)
            self.user_prompts.append(item.strip()[:4000])
            if len(self.user_prompts) > 20:
                self.user_prompts.pop(0)
            absorbed += 1
        if requeued:
            self._queue.extendleft(reversed(requeued))  # keep insertion order
        if absorbed:
            self.console.print(
                f"[dim]↳ {absorbed} queued input(s) added to the running task's context[/dim]")

    def _ledger_pin(self) -> str | None:
        """A short reminder with the critical ledger state, appended to the
        END of each request. Small models lose track of mid-prompt content
        ('lost in the middle'); goal + user constraints + next steps belong
        at the attention edge, not drifting into the middle over turns.
        The USER'S OWN standing requirements ride the pin ONLY when the
        retained history no longer carries them verbatim (turn-budget trims,
        hard truncation drop old user messages): with the full conversation
        still present, re-stating them every request just duplicates the
        transcript. After a compaction, the G|/C|/N| ledger tags still ride
        the pin whenever a CTX ledger is the live carrier of the goal.
        Transient: appended per request, removed right after."""
        pins: list = []
        reqs = []
        if getattr(self, "user_constraints", [])[-6:]:
            visible = "\n".join(
                str(m.get("content") or "") for m in self.messages
                if m.get("role") in ("user", "tool")
            ).lower()
            reqs = [c[:120] for c in self.user_constraints[-6:]
                    if c[:60].lower() not in visible]
        if reqs:
            pins.append("USER REQUIREMENTS from the original ask (STILL BINDING): "
                        + " ; ".join(reqs))
        ledger_msg = None
        for m in self.messages:
            if m.get("role") == "user" and "CTX machine-ledger" in str(m.get("content") or ""):
                ledger_msg = m  # keep the LAST one
        if ledger_msg is not None:
            for ln in str(ledger_msg.get("content") or "").splitlines():
                tag = ln.strip()[:2]
                if tag.startswith(("G|", "C|", "N|")):
                    pins.append(ln.strip())
        if not pins:
            return None
        return "(standing task state, remember) " + ("; ".join(pins))[:900]

    def _append_ledger_pin(self) -> int | None:
        pin = self._ledger_pin()
        if not pin:
            return None
        self.messages.append({"role": "user", "content": pin})
        return len(self.messages) - 1

    def _remove_ledger_pin(self, idx: int | None) -> None:
        if idx is not None and idx < len(self.messages):
            self.messages.pop(idx)

    # -- model / session management -------------------------------------------

    def system_prompt(self) -> str:
        prompt = SYSTEM_PROMPT_TEMPLATE.format(workspace=self.workspace, code_namespace=_code_namespace())
        if self.config.system_prompt:
            prompt += "\n- " + self.config.system_prompt
        notes = self._taca_md_notes()
        if notes:
            prompt += (
                "\n\nProject notes (TACA.md — auto-loaded at boot, "
                "written by /init or edited by hand):\n" + notes
            )
        return prompt

    def _taca_md_notes(self) -> str:
        """Workspace TACA.md, bounded; mtime-tracked so /init's write is
        picked up without a restart."""
        path = Path(self.workspace) / "TACA.md"
        try:
            mtime = path.stat().st_mtime if path.is_file() else 0.0
        except OSError:
            mtime = 0.0
        cached = getattr(self, "_taca_md_cache", None)
        if cached and cached[0] == mtime:
            return cached[1]
        text = ""
        if mtime:
            try:
                text = truncate(path.read_text(encoding="utf-8", errors="replace").strip(), 4000)
            except OSError:
                text = ""
        self._taca_md_cache = (mtime, text)
        return text

    def ensure_system(self) -> None:
        if not any(m.get("role") == "system" for m in self.messages):
            self.messages.insert(0, {"role": "system", "content": self.system_prompt()})

    def clear(self) -> None:
        self.messages.clear()
        self.user_constraints = []  # a wiped conversation carries no standing asks
        self.user_prompts = []      # /clear releases the prompt memory too
        self.ensure_system()
        self.awaiting_continue = False
        self._denied = False
        self.console.print("[green]Conversation cleared.[/green]")

    def resume(self) -> None:
        """Re-run the paused task after a declined action (/continue)."""
        if not self.awaiting_continue:
            self.console.print("[dim]Nothing to continue — no paused task.[/dim]")
            return
        self.awaiting_continue = False
        self.run("Continue the paused task from where it stopped.")

    def _keep_alive_watch(self) -> None:
        """Unload the model after config.keep_alive_seconds idle (0 = never).
        More granular than unload-on-idle: consecutive tasks stay warm."""
        import threading as _t
        def watch():
            while True:
                time.sleep(15)
                try:
                    limit = self.config.keep_alive_seconds
                    if limit <= 0 or self.busy or self._approval_pending is not None:
                        continue
                    if time.monotonic() - max(getattr(self, "_last_activity", time.monotonic()), 0) > limit:
                        if self._api_model_loaded():
                            from .debuglog import dlog
                            dlog("idle", "unload after %d idle seconds" % limit)
                            self.unload_model()
                except Exception:
                    pass
        t = _t.Thread(target=watch, daemon=True)
        t.start()

    def _api_model_loaded(self) -> bool:
        try:
            base = self.config.base_url.rstrip("/")
            if base.endswith("/v1"):
                base = base[: -len("/v1")]
            with urllib.request.urlopen(base + "/api/ps", timeout=5) as r:
                for m in json.load(r).get("models", []):
                    if str(m.get("name", "")).startswith(self.model.split(":")[0]):
                        return True
        except Exception:
            return False
        return False

    def set_context(self, num_ctx: int) -> None:
        """Change the served context window (applies on the next request)."""
        num_ctx = int(num_ctx)
        if num_ctx < 1024:
            self.console.print("[red]Context must be at least 1024 tokens.[/red]")
            return
        old = self.config.num_ctx
        self.config.num_ctx = num_ctx
        self._ctx_ensured = False  # re-ensure on the next request
        self.console.print(
            f"[green]Context set to {num_ctx} tokens ({num_ctx // 1024}k) — was {old}. "
            "Applies on the next request; larger windows cost more RAM.[/green]"
        )
        from .debuglog import dlog
        dlog("context", f"num_ctx {old} -> {num_ctx}")

    def unload_model(self) -> None:
        self._ctx_ensured = False
        self._ctx_ensuring = False
        self._compacting = False
        self._compacting_label = ""
        self._compacting_started = 0.0
        """Ask an Ollama server to release the model from RAM right away.

        Sends the documented unload call (keep_alive: 0) against the native API.
        Non-Ollama servers (LM Studio, vLLM) 404 this path and are ignored.
        """
        base = self.config.base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        try:
            req = urllib.request.Request(
                base + "/api/generate",
                data=json.dumps({"model": self.model, "keep_alive": 0}).encode(),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass  # unload is best-effort; never disturb the session

    def list_models(self) -> list[str]:
        """Query /v1/models on the configured base_url."""
        try:
            return [m.id for m in self.client.models.list().data]
        except (APIConnectionError, APIStatusError, APITimeoutError) as exc:
            self.console.print(
                "[red]Cannot list models (base_url [cyan]"
                + escape(str(self.config.base_url))
                + "[/cyan]): [dim]"
                + escape(truncate(str(exc), 300))
                + "[/dim] — switch with [cyan]/base-url <url>[/cyan][/red]"
            )
            return []

    def set_model(self, model: str | None) -> None:
        if not model:
            models = self.list_models()
            self.console.print(f"Current model: [cyan]{self.model}[/cyan]. Available: {models or '(server unreachable)'}")
            return
        models = self.list_models()
        if models and not any(m == model for m in models):
            partial = ", ".join(m for m in models if model.lower() in m.lower()) or "(no similar)"
            self.console.print(
                f"[yellow]{model!r} not listed by the server; closest: {partial}. Using it anyway.[/yellow]"
            )
        # cloud model on a cloud base_url with no usable key: ask NOW at the
        # prompt (worker thread blocks on the pending-approval machinery)
        if self._is_cloud_url() and not self._api_key_usable():
            key = self._ask_api_key(model)
            if key:
                self.config.api_key = key
                self._rebuild_client()
                self.console.print(
                    f"[green]API key ({self._masked_key()}) saved for this model[/green]"
                )
            else:
                self.console.print(
                    "[yellow]Skipped — without a key cloud calls may be "
                    "rejected. Set one later with /api <key>.[/yellow]"
                )
        self.model = model
        # persist: the configured model wins over a session's saved model at
        # the next boot (sessions only record what was used, not what to use)
        self.config.model = model
        self.config.save()
        self.console.print(f"[green]Model set to {self.model}[/green]")

    # -- connection settings (cloud models) -------------------------------------

    def _rebuild_client(self) -> None:
        """Re-create the OpenAI-compatible client from the current config —
        used after /url, /api or /reset change base_url or api_key mid-run."""
        self.client = OpenAI(base_url=self.config.base_url,
                             api_key=self.config.api_key, timeout=90)

    def _base_url_host(self) -> str:
        try:
            from urllib.parse import urlparse
            return (urlparse(str(self.config.base_url or "")).hostname or "").lower()
        except ValueError:
            return ""

    def _is_cloud_url(self) -> bool:
        """A non-local base_url (api.openai.com, …) needs a real API key.
        Local model servers (localhost, 127.x, 0.0.0.0, ::1, no host) don't."""
        host = self._base_url_host()
        return bool(host) and host not in ("localhost", "0.0.0.0", "::1") \
            and not host.startswith("127.")

    def _api_key_usable(self) -> bool:
        key = str(self.config.api_key or "").strip()
        return bool(key) and key != "not-needed"

    def _masked_key(self) -> str:
        key = str(self.config.api_key or "").strip()
        if not key or key == "not-needed":
            return "(not set)"
        return (key[:4] + "…" + key[-4:]) if len(key) > 10 else "●" * len(key)

    def _cloud_key_hint(self) -> str:
        if self._is_cloud_url() and not self._api_key_usable():
            return ("\n[yellow]This base_url is a cloud API and no API key is "
                    "saved yet — set one with /api <key>.[/yellow]")
        return ""

    def set_base_url(self, url: str) -> None:
        url = (url or "").strip()
        if not url:
            self.console.print(
                f"[cyan]current base_url:[/cyan] {str(self.config.base_url)} · "
                f"api_key: {self._masked_key()} — change with /url <url> and /api <key>"
            )
            return
        if "://" not in url:
            url = "http://" + url
        # a full INVOKE URL pasted instead of a base URL: taca appends the
        # resource itself, so the request would double up and 404 (Vultr
        # paste 2026-12-27: ".../v1/chat/completions"). Strip the resource.
        for suf in ("/chat/completions", "/completions", "/embeddings",
                    "/models", "/responses"):
            if url.lower().endswith(suf):
                url = url[:-len(suf)].rstrip("/")
        # a bare trailing slash keeps "//path" doubling away — drop it
        if url.count("/") > 2:
            url = url.rstrip("/")
        self.config.base_url = url
        self._rebuild_client()
        self.config.save()
        models = self.list_models()
        self.console.print(
            f"[green]base_url set to {escape(str(url))}[/green]"
            + ("" if models else "\n[yellow]Server didn't answer at the new "
               "base_url — check the URL (saved anyway).[/yellow]")
            + self._cloud_key_hint()
        )

    def set_api_key(self, key: str) -> None:
        key = (key or "").strip()
        if not key:
            self.console.print(
                f"[yellow]Usage: /api <key> — current key: [cyan]{self._masked_key()}[/cyan][/yellow]"
            )
            return
        self.config.api_key = key
        self._rebuild_client()
        self.config.save()
        self.console.print(
            f"[green]API key saved ({self._masked_key()}) — kept in "
            "~/.taca/config.json[/green]"
        )
        # honest check right away: an expired/typo'd key should fail HERE,
        # not 5 minutes into a task (list_models hits the server with it)
        models = self.list_models()
        if not models:
            self.console.print(
                "[yellow]The server rejected this key or is unreachable — "
                "if it's expired, paste a new one with /api <key>.[/yellow]"
            )

    def reset_settings(self) -> None:
        """Every setting back to default (model, base_url, api_key included);
        the SAME config object is mutated in place — callers hold references
        to it (worker thread, watchdog) and must keep seeing the reset."""
        from dataclasses import fields as dc_fields
        from .config import TacaConfig
        defaults = TacaConfig()
        for f in dc_fields(TacaConfig):
            setattr(self.config, f.name, getattr(defaults, f.name))
        self.config.save()
        self.model = self.config.model
        self.approval = self.config.approval_mode
        self._ctx_effective = 0
        self._ctx_ensured = False
        self._rebuild_client()
        self.console.print(
            "[green]Settings reset to defaults — model [cyan]"
            f"{self.model}[/cyan] · base_url [cyan]{self.config.base_url}"
            f"[/cyan] · api_key [cyan]{self._masked_key()}[/cyan][/green]"
        )

    def _ask_api_key(self, model: str) -> "str | None":
        """/model on a cloud model with no usable key: block until the user
        pastes one (or Enter skips). Same worker→UI pending machinery as
        approvals — the input thread resolves it via resolve_api_key."""
        pending: dict = {"kind": "apikey", "key": None, "skipped": False}
        self._approval_pending = pending
        pending["event"] = threading.Event()
        self.console.print(
            "[magenta]?[/magenta] [cyan]%s[/cyan] is a cloud model and no API "
            "key is saved. Paste the API key and press Enter (it is saved to "
            "~/.taca/config.json), or press Enter to skip." % model
        )
        pending["event"].wait()
        self._approval_pending = None
        return pending.get("key") or None

    def resolve_api_key(self, line: str) -> bool:
        """Main thread: enter a pending API-key prompt. True if resolved."""
        pending = self._approval_pending
        if pending is None or pending.get("kind") != "apikey":
            return False
        key = (line or "").strip()
        pending["key"] = key or None
        pending["skipped"] = not key
        self._approval_pending = None
        pending["event"].set()
        return True

    # -- diff rendering --------------------------------------------------------
    # Claude-CLI-style colored diffs: added lines on a green background,
    # removed lines on a red background, context dim.

    _DIFF_SHOWN = 60     # rows shown in tool output
    _DIFF_PREVIEW = 150  # rows shown in the approval preview panel

    @classmethod
    def _diff_block(cls, diff: str, max_lines: int) -> dict:
        """Diff rows with per-line numbers for changes: removed lines carry
        their OLD-file number (-14), added lines the NEW-file number (+8),
        tracked from @@ hunk headers; new-file bodies number from 1."""
        rows: list = []
        added = removed = hidden = 0
        if not diff or not diff.strip():
            return {"rows": rows, "added": 0, "removed": 0, "hidden": 0}
        new_file = not (diff.lstrip().startswith("---") or "@@" in diff[:2000])
        old_no = 0
        new_no = 1 if new_file else 0  # new-file bodies number from 1
        for ln in diff.splitlines():
            if not ln.strip():
                continue
            if ln.startswith("@@"):
                m = re.match(r"@@\s*-(\d+)(?:,\d+)?\s*\+(\d+)(?:,\d+)?", ln)
                if m:
                    old_no, new_no = int(m.group(1)), int(m.group(2))
                else:
                    old_no = new_no = 1
                rows.append(Text(" " + ln[:240], "dim"))
                continue
            if len(rows) >= max_lines:
                hidden += 1
                continue
            if ln.startswith(("---", "+++")) or (new_file and ln.startswith("(")):
                rows.append(Text(" " + ln[:240], "dim"))
            elif not new_file and ln.startswith("-"):
                removed += 1
                rows.append(Text(f"-{old_no} {ln[1:][:236]}", "white on red"))
                old_no += 1
            elif not new_file and ln.startswith("+"):
                added += 1
                rows.append(Text(f"+{new_no} {ln[1:][:236]}", "black on green"))
                new_no += 1
            else:
                if new_file:
                    # new-file bodies have no +/- marker: number each line
                    # as an addition, using the FULL line (ln[1:] would eat
                    # the first real character — "Microsoft" → "icrosoft")
                    added += 1
                    rows.append(Text(f"+{new_no} {ln[:236]}", "dim"))
                    new_no += 1
                else:
                    rows.append(Text(f" {old_no} {ln[:238]}", "dim"))
                    old_no += 1
                    new_no += 1
        return {"rows": rows, "added": added, "removed": removed, "hidden": hidden}

    def _print_file_change(self, data: dict) -> None:
        """⏺ tool summary plus the Claude-style colored diff."""
        from rich.console import Group
        info = self._diff_block(str(data.get("diff") or ""), self._DIFF_SHOWN)
        counts = f"[green]+{info['added']}[/green] [red]-{info['removed']}[/red]"
        self.console.print(f"  ⏺ [cyan]{escape(str(data.get('path') or ''))}[/cyan] "
                           f"[dim]{data.get('action', 'updated')}[/dim] · {counts}")
        if not info["rows"]:
            return
        parts = list(info["rows"])
        if info["hidden"]:
            parts.append(Text(f"  … +{info['hidden']} more lines — full result went to the model", "dim"))
        self.console.print(Group(*parts))

    def _print_tool_output(self, rendered: str, name: str = "") -> None:
        try:
            data = json.loads(rendered)
        except ValueError:
            data = None
        if isinstance(data, dict) and str(data.get("diff") or "").strip():
            self._print_file_change(data)
            return
        if isinstance(data, dict) and "command" in data and "exit_code" in data:
            # run_shell result: human description + exit, no raw JSON
            from .tools.shell import describe_shell
            self.console.print(
                f"  ⏺ run_shell — {escape(describe_shell(str(data.get('command') or '')))}"
                f" · exit [bold]{data.get('exit_code')}[/bold]"
                + ("[dim] (timed out)[/dim]" if data.get("timed_out") else "")
            )
            return
        if isinstance(data, dict) and str(data.get("map") or "").strip():
            info = data
            counts = f"{info.get('file_count', 0)} files · {info.get('symbol_count', 0)} symbols"
            self.console.print(
                f"  ⏺ map {escape(str(info.get('root') or '.'))} — [cyan]{counts}[/cyan]"
                + ("[dim] · truncated[/dim]" if info.get("files_truncated") else "")
            )
            from rich.console import Group
            rows = [Text(" " + ln, "bright_black" if not ln.startswith("  ") and ln and not ln.endswith(":")
                         else "white" if ln.endswith(":") else "bright_blue")
                    for ln in str(info["map"]).splitlines()]
            self.console.print(Group(*rows))
            return
        if isinstance(data, dict) and "error" in data:
            # tool failure: the reason, in one red line — never a JSON dump
            self.console.print(
                f"  [red]⏺ error[/red] — "
                f"{escape(truncate(str(data['error']), 200))}"
            )
            return
        if isinstance(data, dict) and "matches" in data:
            # grep_search — summary at every size; the raw JSON shows nothing
            # the call line doesn't (and the model often drops the pattern
            # from the echoed args, so count it here)
            self.console.print(
                f"  ⏺ [dim]{data.get('match_count', 0)} matches in "
                f"{data.get('file_count', 0)} files"
                + (" · truncated" if data.get("truncated") else "")
                + " — full result went to the model[/dim]"
            )
            return
        if isinstance(data, dict) and "entries" in data:
            # list_dir — summary + first entries, at every size
            entries = data.get("entries") or []
            shown = ", ".join(str(e).rstrip("/") for e in entries[:6])
            self.console.print(
                f"  ⏺ [cyan]{escape(str(data.get('path') or '.'))}[/cyan]"
                f"[dim] · {len(entries)} entries"
                + ("[dim] · truncated[/dim]" if data.get("truncated") else "")
                + f"[/dim]\n      [dim]{escape(truncate(shown, 200))}[/dim]"
            )
            return
        if (isinstance(data, dict) and "content" in data
                and "total_lines" in data):
            # read_file — short result: the raw numbered lines, dimmed, no
            # JSON wrapper; long result: one summary line
            content = str(data.get("content") or "")
            if len(content) > 460:
                self.console.print(
                    f"  ⏺ [cyan]{escape(str(data.get('path') or ''))}[/cyan]"
                    f"[dim] · lines {data.get('start_line', 1)}–{data.get('end_line', '?')}"
                    f" of {data.get('total_lines', '?')}"
                    + (" · truncated" if data.get("truncated") else "")
                    + " — full result went to the model[/dim]"
                )
            else:
                for ln in content.splitlines():
                    self.console.print(f"  [dim]{escape(ln[:240])}[/dim]")
            return
        lines = rendered.splitlines()
        if len(rendered) > 600:
            # long unknown-shape result: first meaningful line instead of the
            # old "N lines; }" tail (the last line of a JSON dump is just })
            gist = next((ln for ln in lines
                         if ln.strip() not in ("{", "[", "]", "}", "],")),
                        "")
            self.console.print(
                f"  [dim]⏺ {len(lines)} lines — [dim]"
                f"{escape(truncate(gist.strip(), 160)) or 'full result went to the model'}[/dim]"
            )
        else:
            for line in lines:
                self.console.print(f"  [dim]{escape(line[:240])}[/dim]")

    @staticmethod
    def _short_args(raw_args: str) -> str:
        try:
            args = json.loads(raw_args or "{}")
            if isinstance(args, dict):
                return ", ".join(
                    f"{k}={truncate(str(v).replace(chr(10), ' '), 60)!r}"
                    for k, v in list(args.items())[:3]
                )
        except ValueError:
            pass
        return truncate(raw_args or "", 80)
