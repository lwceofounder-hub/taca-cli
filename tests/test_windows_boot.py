"""Windows-boot tripwire (live crash 2026-12-28: `taca` died in main() on
Windows with AttributeError: module 'signal' has no attribute 'SIGHUP').

Nothing that runs during cli.main()'s boot path may reference POSIX-only
platform features unguarded. The suite runs on the 3.9 Mac, so these are
cheap source probes for the exact failure patterns — they keep the fix in
place and catch reintroductions.
"""

import signal
from pathlib import Path

import pytest

import taca_cli.watchdog as watchdog
from taca_cli.agent import Agent


def test_no_bare_posix_signal_in_boot():
    cli = Path(watchdog.__file__).with_name("cli.py").read_text()
    # the tuple-eval crash: `for sig in (signal.SIGTERM, signal.SIGHUP)` was
    # fatal because the tuple was built BEFORE the try could catch it
    assert "(signal.SIGTERM, signal.SIGHUP)" not in cli
    assert "getattr(signal, name, None)" in cli


def test_watchdog_spawn_and_liveness_are_platform_gated():
    cli = Path(watchdog.__file__).with_name("cli.py").read_text()
    assert 'os.name == "nt"' in cli  # no unconditional start_new_session
    wd = Path(watchdog.__file__).read_text()
    assert 'os.name == "nt"' in wd  # no unconditional os.kill(pid, 0)


def test_death_handlers_install_cleanly_here(monkeypatch):
    """Sanity on this platform: registering the handlers must not raise."""
    monkeypatch.setattr(Agent, "unload_model", lambda self: None)
    agent = Agent.__new__(Agent)
    agent.unload_model = lambda: None
    from taca_cli import cli as cli_mod
    cli_mod._install_death_handlers(agent)  # must survive SIGHUP-less platforms
    # restore defaults so pytest's own signal state isn't disturbed
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, signal.SIG_DFL)


def test_watchdog_liveness_refuses_nonexistent_pid():
    # on macOS/Linux: an unallocated high pid is never alive
    assert watchdog._parent_alive(2 ** 22) is False
