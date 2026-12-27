"""create_project scaffolding behavior."""

import shutil

import pytest

from taca_cli.tools import scaffold
from taca_cli.tools.base import ToolError


_NS = scaffold.code_namespace()
_NS_DIRS = _NS.replace(".", "/")
_JAVA_MAIN = f"src/{_NS_DIRS}/Main.java"
_HANDLE = scaffold.code_author()


@pytest.mark.parametrize(
    ("template", "must_exist"),
    [
        ("python-cli", ["pyproject.toml", "src/my_app/main.py", "README.md"]),
        ("fastapi", ["src/app/main.py", "pyproject.toml"]),
        ("node-ts", ["package.json", "tsconfig.json", "src/index.ts"]),
        ("rust", ["Cargo.toml", "src/main.rs"]),
        ("java", [_JAVA_MAIN, "README.md"]),
    ],
)
def test_scaffold_creates_files(tmp_path, template, must_exist):
    result = scaffold.create_project(tmp_path, "my-app", template)
    assert result["template"] == template
    for rel in must_exist:
        assert (tmp_path / "my-app" / rel).is_file(), rel


def test_java_main_lives_in_code_namespace_with_package(tmp_path):
    """The user's standing convention: source lives under the reverse-domain
    namespace (src/io/github/<user>/...), and the Main carries the matching
    package + the build command as a `// TACA says:` comment."""
    result = scaffold.create_project(tmp_path, "myapp", "java")
    main_rel = result["files_created"][0]
    assert main_rel == _JAVA_MAIN
    main_src = (tmp_path / "myapp" / main_rel).read_text()
    lines = main_src.splitlines()
    assert lines[0] == f"package {_NS};"        # package decl is the full namespace
    assert any(l.startswith("// TACA says: javac -d bin ") for l in lines)
    readme = (tmp_path / "myapp" / "README.md").read_text()
    assert readme.startswith(f"# myapp")
    assert f"java -cp bin {_NS}.Main" in readme


def test_node_package_uses_scoped_name(tmp_path):
    """Node/TS (and Vue, same npm conventions) get the user's namespace
    identity as an npm scope: @<handle>/<project>, author metadata too."""
    result = scaffold.create_project(tmp_path, "myapp", "node-ts")
    pkg = (tmp_path / "myapp" / "package.json").read_text()
    assert f'"@{_HANDLE}/myapp"' in pkg
    assert f'"author": "{_HANDLE}"' in pkg


def test_rust_crate_carries_author_metadata(tmp_path):
    scaffold.create_project(tmp_path, "myapp", "rust")
    cargo = (tmp_path / "myapp" / "Cargo.toml").read_text()
    assert f'authors = ["{_HANDLE}"]' in cargo


def test_python_pyproject_carries_author_metadata(tmp_path):
    scaffold.create_project(tmp_path, "myapp", "python-cli")
    pyproject = (tmp_path / "myapp" / "pyproject.toml").read_text()
    assert f'name = "{_HANDLE}"' in pyproject


def test_gitignore_covers_full_structure(tmp_path):
    """create_project writes the COMPLETE .gitignore up front: OS/editor
    junk, env/log files, dependency caches plus the stack's own artifacts."""
    scaffold.create_project(tmp_path, "japp", "java")
    gi = (tmp_path / "japp" / ".gitignore").read_text()
    # OS/editor junk — every project
    for entry in (".DS_Store", ".idea/", "*.swp"):
        assert entry in gi
    # env & logs
    for entry in (".env", "!.env.example", "*.log"):
        assert entry in gi
    # java-specific artifacts
    for entry in ("bin/", "*.class", ".gradle/"):
        assert entry in gi
    # node project keeps node_modules/, python keeps its caches
    scaffold.create_project(tmp_path, "napp", "node-ts")
    ngi = (tmp_path / "napp" / ".gitignore").read_text()
    assert "node_modules/" in ngi and "dist/" in ngi
    scaffold.create_project(tmp_path, "papp", "python-cli")
    pgi = (tmp_path / "papp" / ".gitignore").read_text()
    assert "__pycache__/" in pgi and ".ruff_cache/" in pgi


def test_code_namespace_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_CODE_NAMESPACE", "io.github.someoneelse")
    assert scaffold.code_namespace() == "io.github.someoneelse"
    result = scaffold.create_project(tmp_path, "myapp", "java")
    main = tmp_path / "myapp" / "src" / "io" / "github" / "someoneelse" / "Main.java"
    assert "package io.github.someoneelse;" in main.read_text()


def test_csharp_templates_carry_the_namespace(tmp_path):
    result = scaffold.create_project(tmp_path, "myapp", "csharp")
    program = (tmp_path / "myapp" / "Program.cs").read_text()
    assert f"namespace {_NS}.myapp;" in program
    csproj = next((tmp_path / "myapp").glob("*.csproj")).read_text()
    assert f"<RootNamespace>{_NS}.myapp</RootNamespace>" in csproj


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
    assert (project / _JAVA_MAIN).is_file()

    if not shutil.which("javac"):
        return
    # macOS ships a javac stub that fails when no real JDK is installed.
    probe = sp.run(["javac", "-version"], capture_output=True, text=True)
    if probe.returncode != 0 or "unable to locate" in (probe.stderr + probe.stdout).lower():
        return
    sp.run(["javac", "-d", str(project / "bin"), str(project / _JAVA_MAIN)],
           check=True, capture_output=True, text=True)
    out = sp.run(["java", "-cp", str(project / "bin"), f"{_NS}.Main"],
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
def test_no_git_dir_is_created(tmp_path):
    """The user drives git themselves: create_project must NOT run
    `git init` — only the .gitignore sits ready in case they do."""
    result = scaffold.create_project(tmp_path, "my-app", "python-cli")
    assert (tmp_path / "my-app" / ".git").exists() is False
    assert "git_initialized" not in result
    assert (tmp_path / "my-app" / ".gitignore").is_file()


def test_result_note_anchors_path_to_project_prefix(tmp_path):
    """A model reading ONLY this result must see that every later path needs
    the project-folder prefix (a bare 'src/...' used to litter the workspace
    root with stray folders) and that mkdir -p is unnecessary."""
    result = scaffold.create_project(tmp_path, "my-app", "java")
    note = result["note"]
    assert "my-app/" in note          # the path prefix to use
    assert "WORKSPACE-relative" in note
    assert "mkdir" in note            # write_file makes parents itself

