"""create_project scaffolding behavior."""

import shutil

import pytest

from taca_cli.tools import scaffold
from taca_cli.tools.base import ToolError


@pytest.mark.parametrize(
    ("template", "must_exist"),
    [
        ("python-cli", ["pyproject.toml", "src/my_app/main.py", "README.md"]),
        ("fastapi", ["src/app/main.py", "pyproject.toml"]),
        ("node-ts", ["package.json", "tsconfig.json", "src/index.ts"]),
        ("rust", ["Cargo.toml", "src/main.rs"]),
        ("java", ["src/Main.java", "README.md"]),
    ],
)
def test_scaffold_creates_files(tmp_path, template, must_exist):
    result = scaffold.create_project(tmp_path, "my-app", template)
    assert result["template"] == template
    for rel in must_exist:
        assert (tmp_path / "my-app" / rel).is_file(), rel


def test_python_cli_content_is_valid(tmp_path):
    scaffold.create_project(tmp_path, "my-app", "python-cli")
    main = (tmp_path / "my-app" / "src" / "my_app" / "main.py").read_text()
    compile(main, "main.py", "exec")  # parses
    pyproject = (tmp_path / "my-app" / "pyproject.toml").read_text()
    assert 'name = "my-app"' in pyproject


def test_builtins_and_formatting_survive(tmp_path):
    scaffold.create_project(tmp_path, "rusty", "rust")
    main_rs = (tmp_path / "rusty" / "src" / "main.rs").read_text()
    assert "{who}" in main_rs  # braces preserved by str.format


def test_java_project_is_nested_in_named_folder_and_compiles(tmp_path):
    import shutil
    import subprocess as sp

    result = scaffold.create_project(tmp_path, "hello-java", "java")
    assert result["path"] == "hello-java"
    project = tmp_path / "hello-java"
    assert (project / "src" / "Main.java").is_file()

    if not shutil.which("javac"):
        return
    # macOS ships a javac stub that fails when no real JDK is installed.
    probe = sp.run(["javac", "-version"], capture_output=True, text=True)
    if probe.returncode != 0 or "unable to locate" in (probe.stderr + probe.stdout).lower():
        return
    sp.run(["javac", "-d", str(project / "bin"), str(project / "src" / "Main.java")],
           check=True, capture_output=True, text=True)
    out = sp.run(["java", "-cp", str(project / "bin"), "Main"],
                 capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "Hello, World!"


def test_refuses_existing_non_empty_dir(tmp_path):
    (tmp_path / "my-app").mkdir()
    (tmp_path / "my-app" / "occupied.txt").write_text("!")
    with pytest.raises(ToolError, match="not empty"):
        scaffold.create_project(tmp_path, "my-app", "rust")


def test_unknown_template(tmp_path):
    with pytest.raises(ToolError, match="Unknown template"):
        scaffold.create_project(tmp_path, "x", "django")


@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_git_init(tmp_path):
    result = scaffold.create_project(tmp_path, "my-app", "python-cli")
    assert result["git_initialized"] is True
    assert (tmp_path / "my-app" / ".git").is_dir()


def test_java_scaffold_result_carries_verify_note(tmp_path):
    result = scaffold.create_project(tmp_path, "my-app", "java")
    assert "scan_errors" in result.get("note", "")
    assert "install a JDK" in result.get("note", "")


def test_other_templates_have_no_note(tmp_path):
    result = scaffold.create_project(tmp_path, "my-app", "rust")
    assert "note" not in result
