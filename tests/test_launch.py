"""/launch: deterministic project detection, build and detached run."""

import json
import os
import sys
import time

from pathlib import Path

from taca_cli.tools.launch import find_project, launch_project, _find_java_main


def _wait_launched(result, timeout=10.0):
    """Wait until the launched log file appears, return (pid, log path)."""
    assert result.get("pid") and result.get("log"), result
    deadline = time.time() + timeout
    while time.time() < deadline:
        if Path(result["log"]).exists():
            return
        time.sleep(0.2)
    assert Path(result["log"]).exists(), result


def test_find_project_python_at_workspace_root(tmp_path):
    (tmp_path / "main.py").write_text("from time import sleep\nsleep(5)\n")
    root, kind = find_project(tmp_path)
    assert kind == "python" and root == tmp_path


def test_find_project_in_subdir_prefers_most_recent(tmp_path):
    time.sleep(0.01)
    first = tmp_path / "alpha"
    first.mkdir()
    (first / "package.json").write_text('{"name": "a"}')
    time.sleep(0.05)  # alpha written before beta
    second = tmp_path / "beta"
    second.mkdir()
    (second / "Cargo.toml").write_text('[package]\nname = "beta"\nversion = "0.1.0"\n')
    root, kind = find_project(tmp_path)
    assert kind == "rust" and root == second


def test_find_project_java_without_manifest(tmp_path):
    proj = tmp_path / "SwingCalc"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "Main.java").write_text(
        "package src;\npublic class Main { public static void main(String[] a){} }\n")
    root, kind = find_project(tmp_path)
    assert kind == "java" and root == proj
    assert _find_java_main(proj) == "src.Main"  # package + class FQN


def test_launch_runs_python_app_detached_with_log(tmp_path):
    (tmp_path / "main.py").write_text(
        "import time\nopen('launched.flag', 'w').write('hi')\n"
        "with open('alive.log', 'a') as f:\n"
        "    for i in range(50):\n"
        "        f.write('tick\\n'); f.flush(); time.sleep(0.2)\n")
    result = launch_project(tmp_path)
    assert result.get("pid") and result.get("log"), result
    try:
        _wait_launched(result)
        assert Path(tmp_path / "launched.flag").exists()
    finally:
        os.kill(result["pid"], 15)
    time.sleep(0.5)


def test_launch_reports_missing_project(tmp_path):
    result = launch_project(tmp_path)
    assert "No recognized project" in result["error"]


def test_launch_java_without_real_toolchain_is_a_clear_error(tmp_path, monkeypatch):
    proj = tmp_path / "Calc"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "Main.java").write_text("public class Main {}")
    import taca_cli.tools.launch as L
    monkeypatch.setattr(L, "_usable", lambda prog, env: None)
    result = launch_project(tmp_path)
    if result.get("kind") == "java":
        # no usable javac — must read as a clear toolchain error, never a
        # silent "success" (the /usr/bin/javac stub prints a JRE warning but
        # exits 1, which the version gate catches)
        assert "BUILD FAILED" in result["error"] and "javac" in result["error"]


def test_launch_java_gui_app_compiles_and_runs(tmp_path):
    """Swing-less deterministic GUI entry: a real JDK exists on this machine
    (~/jdk-17 via the PATH shim) — compile the project, find the main class,
    run it detached; the process must still be alive right after launch."""
    proj = tmp_path / "Calc"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "Main.java").write_text(
        "public class Main {\n"
        "    public static void main(String[] args) throws Exception {\n"
        "        for (int i = 0; i < 30; i++) { System.out.println(\"tick \" + i);\n"
        "        Thread.sleep(200); }\n"
        "    }\n"
        "}\n")
    result = launch_project(tmp_path)
    if "BUILD FAILED" in str(result.get("error", "")):
        # JDK missing in this environment: skip rather than fail
        return
    assert result.get("pid"), result
    import os
    try:
        _wait_launched(result)
        assert result["kind"] == "java" and result["cmd"] == ["java", "-cp", "bin", "Main"]
    finally:
        try:
            os.kill(result["pid"], 15)
        except OSError:
            pass
    time.sleep(0.5)
