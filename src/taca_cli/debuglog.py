"""Per-run diagnostic log (one text file per taca run), meant for testing.

Everything debug-worthy — mouse events, selection copies, task failures,
give-ups, boot info — is appended to a single file under ~/.taca/logs/ so a
whole test session can be inspected afterwards. Disable it later via
`debug_log: false` in ~/.taca/config.json (or TACA_DEBUG=0).
"""

import json
import os
import time
from datetime import datetime

_ENABLED = True
_PATH = None  # set once per process: ~/.taca/logs/run-<timestamp>.log


def set_enabled(flag: bool) -> None:
    global _ENABLED
    _ENABLED = bool(flag)


def _logs_dir() -> str:
    base = os.path.expanduser(
        os.environ.get("TACA_HOME", str(os.path.join(os.path.expanduser("~"), ".taca")))
    )
    d = os.path.join(base, "logs")
    os.makedirs(d, exist_ok=True)
    return d


def _file() -> str:
    global _PATH
    if _PATH is None:
        _PATH = os.path.join(_logs_dir(), "run-%s.log" % datetime.now().strftime("%Y%m%d-%H%M%S"))
    return _PATH


def dump_json(name: str, payload) -> str:
    """Best-effort JSON dump beside the run log (e.g. a failing request for
    post-mortem analysis). Returns the path written or empty string."""
    try:
        path = os.path.join(_logs_dir(), name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, ensure_ascii=False, default=str)
        return path
    except Exception:
        return ""


def dlog(category: str, message: str) -> None:
    """Append one line to this run's debug file (cheap, best-effort)."""
    if not _ENABLED:
        return
    try:
        with open(_file(), "a", encoding="utf-8") as f:
            f.write("%s [%s] %s\n" % (datetime.now().strftime("%H:%M:%S.%f")[:-3], category, message))
    except Exception:
        pass


def boot_info(**fields) -> None:
    dlog("boot", " ".join("%s=%s" % kv for kv in sorted(fields.items())))


def shutdown_info(**fields) -> None:
    dlog("exit", " ".join("%s=%s" % kv for kv in sorted(fields.items())))
