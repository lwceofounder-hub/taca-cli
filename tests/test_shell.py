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
