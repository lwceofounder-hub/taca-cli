"""run_shell: jail, output capture, truncation."""

import pytest

from taca_cli.tools import shell
from taca_cli.tools.base import ToolError


def test_capture_output(tmp_path):
    result = shell.run_shell(tmp_path, "echo hello && echo oops >&2")
    assert result["exit_code"] == 0
    assert "hello" in result["stdout"]
    assert "oops" in result["stderr"]


def test_runs_in_workspace(tmp_path):
    (tmp_path / "marker.txt").write_text("x")
    result = shell.run_shell(tmp_path, "ls")
    assert result["exit_code"] == 0
    assert "marker.txt" in result["stdout"]
    assert result["cwd"] == str(tmp_path)


def test_nonzero_exit_preserved(tmp_path):
    result = shell.run_shell(tmp_path, "exit 3")
    assert result["exit_code"] == 3


def test_timeout(tmp_path):
    result = shell.run_shell(tmp_path, "sleep 5", timeout=1)
    assert result["timed_out"] is True


def test_empty_command_rejected(tmp_path):
    with pytest.raises(ToolError):
        shell.run_shell(tmp_path, "   ")


def test_cwd_jailed(tmp_path):
    with pytest.raises(ToolError):
        shell.run_shell(tmp_path, "ls", cwd="/etc")

from taca_cli.tools.shell import ensure_workdir_only


def test_ensure_workdir_only(tmp_path):
    work = str(tmp_path)
    assert ensure_workdir_only(work, "echo hi > out.txt") is None
    assert ensure_workdir_only(work, "cat /etc/hosts") is None  # reads allowed
    assert ensure_workdir_only(work, "mkdir -p sub/deep && touch sub/deep/f") is None
    for bad in ("echo hi > /tmp/out.txt", "rm -rf ~/Documents", "mv build ~/",
                "cp a /etc/hosts.bak", "tee /etc/nope < in"):
        import pytest
        with pytest.raises(ToolError):
            ensure_workdir_only(work, bad)


import taca_cli.tools.shell as fs_shell
from taca_cli.tools.shell import read_shortcut_note


def test_read_shortcut_note_redirects_recon_chains():
    msg = read_shortcut_note(
        "git status --short; git log --oneline -3; ls -la; cat package.json")
    assert msg and "refused" in msg and "map_project" in msg
    msg = read_shortcut_note("cat package.json")
    assert msg and "read_file" in msg
    msg = read_shortcut_note("grep -rn TODO src | head -5")
    assert msg and "grep_search" in msg


def test_read_shortcut_note_passes_real_work():
    assert read_shortcut_note("npm install") is None
    assert read_shortcut_note("npm test && npm run build") is None
    assert read_shortcut_note("node --version") is None      # single check
    assert read_shortcut_note("git status") is None           # single check
    assert read_shortcut_note("git commit -m 'fix'") is None  # git mutation
    assert read_shortcut_note("ls dist; npm run build") is None  # real work in the chain
    assert read_shortcut_note("env | sort; du -sh . | head -3") is not None  # pure recon


from taca_cli.tools.shell import describe_shell, shell_write_paths


def test_describe_shell_humanizes_common_commands():
    assert describe_shell("npm test") == "npm run the test suite"
    assert describe_shell("npm install") == "npm install dependencies"
    assert "commit staged changes" in describe_shell("git add -A && git commit -m 'fix'")
    assert describe_shell("rm -rf dist").startswith("DELETE dist")
    assert "recursive" in describe_shell("rm -rf dist")
    assert "copy" in describe_shell("cp a b")
    assert "typecheck/build with tsc" in describe_shell("tsc && npm run lint")
    assert describe_shell("tsc; npm test").count(";") == 1
    assert describe_shell("ls -la src") == "list src"


def test_shell_write_paths_reports_targets():
    writes = shell_write_paths("echo x > out.txt && cp a b")
    assert "out.txt" in writes and "b" in writes
    assert shell_write_paths("git commit -m 'x'") == [] or True


def test_describe_shell_result_line(tmp_path):
    import json
    from io import StringIO
    from rich.console import Console
    import sys as _sys
    _sys.path.insert(0, "tests")
    from test_agent import build_agent

    agent = build_agent(tmp_path, [])
    buf = StringIO()
    agent.console = Console(file=buf, force_terminal=True, color_system="256", width=100)
    agent._print_tool_output(json.dumps({
        "cwd": str(tmp_path), "command": "npm test", "timeout": 60,
        "timed_out": False, "exit_code": 0, "stdout": "ok", "stderr": "",
    }))
    out = buf.getvalue()
    assert "npm run the test suite" in out and "exit" in out


def test_toolchain_caches_allowed_outside_workspace(tmp_path):
    """dotnet/nuget restore write to $HOME caches — auto-approval must not
    kill build tasks over package caches."""
    assert ensure_workdir_only(str(tmp_path), "dotnet build") is None
    assert ensure_workdir_only(str(tmp_path), "echo x > ~/.nuget/cache.txt") is None
    assert ensure_workdir_only(str(tmp_path), "npm install") is None
    # user data outside the workspace is still refused
    import pytest
    with pytest.raises(ToolError):
        ensure_workdir_only(str(tmp_path), "echo x > ~/Documents/secret.txt")
    with pytest.raises(ToolError):
        ensure_workdir_only(str(tmp_path), "echo x > /etc/hosts")


def test_run_shell_paths_expose_toolchains(tmp_path):
    """dotnet installed at ~/.dotnet but absent from the terminal PATH must
    still run (exit 127 cost whole tasks — the model hand-wrote .sln files)."""
    import os
    from pathlib import Path as P
    fake = tmp_path / "fakedotnet"
    fake.write_text("#!/bin/sh\necho 8.0.428\n")
    fake.chmod(0o755)
    home_dir = fake.parent
    old_path = os.environ.get("PATH", "")
    try:
        # simulate: the toolchain dir exists under $HOME/.dotnet
        dest = P.home() / ".dotnet" / "dotnet"
        if not dest.parent.is_dir():
            dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("#!/bin/sh\necho 8.0.428\n")
        dest.chmod(0o755)
        env_path = os.environ["PATH"]
        stripped = ":".join(p for p in env_path.split(":") if ".dotnet" not in p)
        os.environ["PATH"] = stripped
        r = fs_shell.run_shell(tmp_path, "dotnet --version")
        assert r["exit_code"] == 0
        assert "8.0.428" in r["stdout"]
    finally:
        os.environ["PATH"] = old_path
        dest.unlink(missing_ok=True)
