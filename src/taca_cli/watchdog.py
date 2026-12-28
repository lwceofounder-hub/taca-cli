"""Companion process: frees the model when the taca CLI dies.

Spawned by cli.main() with the taca PID, model, and base_url. It polls the
parent PID; when taca disappears for any reason (normal exit, crash, SIGKILL,
terminal close, kill -9), it asks the server to unload the model — unless
another taca instance is still running.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

POLL_SECONDS = 1.0


def _parent_alive(pid: int) -> bool:
    if os.name == "nt":
        # TACA says: os.kill(pid, 0) is not a documented existence probe on
        # Windows — OpenProcess + GetExitCodeProcess is unambiguous and runs
        # the same poll loop without touching the parent process.
        import ctypes

        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, 0, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value != 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True  # exists, but not ours
    except OSError:
        return False


def _other_taca_alive() -> bool:
    """Best-effort check via pgrep so one taca doesn't evict another's model."""
    try:
        import subprocess

        out = subprocess.run(
            ["pgrep", "-f", "bin/taca"], capture_output=True, text=True, timeout=5
        )
        return any(
            int(x) != os.getpid() for x in out.stdout.split()
        )
    except Exception:
        return False


def unload_model(model: str, base_url: str) -> None:
    base = base_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    req = urllib.request.Request(
        base + "/api/generate",
        data=json.dumps({"model": model, "keep_alive": 0}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass  # best-effort; non-Ollama servers simply 404


def main() -> int:
    if len(sys.argv) != 4:
        return 2
    pid, model, base_url = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    while _parent_alive(pid):
        time.sleep(POLL_SECONDS)
    if not _other_taca_alive():
        unload_model(model, base_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
