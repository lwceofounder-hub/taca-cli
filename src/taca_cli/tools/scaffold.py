"""Project scaffolding tool: create ready-to-code starter projects."""

from __future__ import annotations

import getpass
import os
import re
from pathlib import Path

from .base import ToolError, rel_to_workspace, resolve_path

TEMPLATES = ("python-cli", "fastapi", "node-ts", "rust", "java", "csharp", "csharp-lib", "csharp-xunit")


def _sanitize_ns(raw: str) -> str:
    ns = (raw or "").strip().lower().replace(" ", "-")
    ns = re.sub(r"[^a-z0-9_.-]", "-", ns).strip(".-")
    return ns or "localhost"


def code_namespace() -> str:
    """The reverse-domain source namespace every coding project uses,
    e.g. `io.github.<username>` — mirrored by folders
    `src/io/github/<username>/`. The user's standing convention
    (2026-12-27). Override with the TACA_CODE_NAMESPACE env var.
    """
    override = os.environ.get("TACA_CODE_NAMESPACE", "")
    if override.strip():
        return _sanitize_ns(override)
    try:
        user = getpass.getuser()
    except OSError:
        user = "localhost"
    return _sanitize_ns("io.github." + user)


def code_author() -> str:
    """The user's handle for author metadata / npm scopes: the namespace's
    own suffix (io.github.<handle>) — `ayechanaungthwin` by default."""
    ns = code_namespace()
    return _sanitize_ns(ns.split("io.github.", 1)[-1]) if "io.github." in ns \
        else _sanitize_ns(ns)


def npm_name(raw: str) -> str:
    """npm-valid, lowercase project name (scoped packages must be lowercase)."""
    name = re.sub(r"[^a-z0-9._-]", "-", (raw or "").strip().lower()).strip("-")
    return name or "project"


# .gitignore is written by create_project itself (pre-creation), covering the
# FULL project structure: OS/editor junk, env/log files, dependency caches and
# the stack's own build artifacts — one curated source instead of the model
# improvising an incomplete one after the fact.
_GITIGNORE_CORE = """\
# --- OS / editor junk (every project) ---
.DS_Store
Thumbs.db
desktop.ini
*.swp
*~
.idea/
*.iml
.vscode/

# --- local env & logs (never commit) ---
.env
.env.*
!.env.example
*.log
logs/
"""

_GITIGNORE_STACKS = {
    "python": """\
# --- Python artifacts ---
__pycache__/
*.pyc
.venv/
venv/
.pytest_cache/
*.egg-info/
dist/
build/
.mypy_cache/
.ruff_cache/
htmlcov/
.coverage
""",
    "java": """\
# --- Java artifacts ---
bin/
out/
build/
.gradle/
target/
*.class
.settings/
.classpath
.project
""",
    "node": """\
# --- Node / TS / Vue artifacts ---
node_modules/
dist/
.cache/
.parcel-cache/
*.tsbuildinfo
""",
    "rust": """\
# --- Rust artifacts ---
/target
""",
    "csharp": """\
# --- C#/.NET artifacts ---
bin/
obj/
.vs/
TestResults/
*.user
*.suo
""",
    "go": """\
# --- Go artifacts ---
/bin/
/vendor/
*.test
coverage.out
""",
    "ruby": """\
# --- Ruby artifacts ---
.bundle/
vendor/bundle/
Gemfile.lock.rubygems/
.rspec
coverage/
*.gem
""",
    "arduino": """\
# --- Arduino artifacts ---
build/
*.d
*.o
"""
}


def _gitignore_section(template: str) -> str:
    return _GITIGNORE_STACKS.get({
        "python-cli": "python", "fastapi": "python",
        "node-ts": "node", "go": "go", "ruby": "ruby",
        "arduino": "arduino", "csharp": "csharp",
        "csharp-lib": "csharp", "csharp-xunit": "csharp",
    }.get(template, template), "")


def _gitignore_content(template: str) -> str:
    return _GITIGNORE_CORE + _gitignore_section(template)


def _java_steps(name: str) -> dict:
    """Java template with the code_namespace baked in: Main.java lives at
    src/io/github/<user>/Main.java, carries the matching package, and
    documents its build/run command as a `// TACA says:` comment. Its steps
    skip create_project's .format pass, so the name resolves HERE."""
    ns = code_namespace()
    dirs = ns.replace(".", "/")
    main_rel = f"src/{dirs}/Main.java"
    run_cmd = f"javac -d bin {main_rel} && java -cp bin {ns}.Main"
    main_src = (
        f"package {ns};\n"
        "\n"
        f"// TACA says: {run_cmd}\n"
        "\n"
        "public class Main {\n"
        "    public static void main(String[] args) {\n"
        "        System.out.println(\"Hello, World!\");\n"
        "    }\n"
        "}\n"
    )
    readme = (
        f"# {name}\n\n"
        "Java starter. Build and run:\n\n"
        "```bash\n"
        "javac -d bin " + main_rel + "\n"
        "java -cp bin " + ns + ".Main\n"
        "```\n"
    )
    return {main_rel: main_src, "README.md": readme}

_PYCLINI = {
    "pyproject.toml": """\
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "{name}"
version = "0.1.0"
requires-python = ">=3.11"
authors = [{{ name = "{author}" }}]
dependencies = []

[project.scripts]
{name} = "{pkg}.main":main

[tool.setuptools.packages.find]
where = ["src"]

[project.optional-dependencies]
dev = ["pytest>=8.0"]
""",
    "src/%s/__init__.py": '"""{name} package."""\n\n__version__ = "0.1.0"\n',    "src/%s/main.py": '''\
"""{name} CLI entry point."""

import argparse


def main() -> int:
    parser = argparse.ArgumentParser(prog="{name}")
    parser.add_argument("--name", default="world", help="Who to greet.")
    args = parser.parse_args()
    print(f"Hello, {{args.name}}!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
''',
    "tests/test_main.py": '''\
import {pkg}


def test_greeting(capsys):
    {pkg}.main()
    captured = capsys.readouterr()
    assert "Hello" in captured.out
''',
    "README.md": "# {name}\n\nA new Python CLI project.\n",
}

_FASTAPI = {
    "pyproject.toml": """\
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "{name}"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["fastapi>=0.110", "uvicorn[standard]>=0.29"]

[project.optional-dependencies]
dev = ["pytest>=8.0", "httpx>=0.27"]

[tool.setuptools.packages.find]
where = ["src"]
""",
    "src/app/main.py": '''\
"""{name} HTTP API."""

from fastapi import FastAPI

app = FastAPI(title="{name}")


@app.get("/health")
def health() -> dict:
    return {{"status": "ok"}}
''',
    "src/app/__init__.py": '"""{name} API package."""\n',
    "tests/test_api.py": '''\
from fastapi.testclient import TestClient

from app.main import app


def test_health():
    client = TestClient(app)
    assert client.get("/health").json() == {{"status": "ok"}}
''',
    "README.md": f"# {{name}}\n\nFastAPI service. Run with `uvicorn app.main:app --reload`.\n",
}

_NODE_TS = {
    "package.json": """\
{{
  "name": "@{author}/{npmname}",
  "author": "{author}",
  "version": "0.1.0",
  "type": "module",
  "scripts": {{
    "build": "tsc --noEmit && tsc",
    "test": "echo \\"(add vitest)\\" && exit 0",
    "start": "node dist/index.js"
  }},
  "dependencies": {{}},
  "devDependencies": {{
    "typescript": "^5.4.0",
    "@types/node": "^20.0.0"
  }}
}}
""",
    "tsconfig.json": """\
{{
  "compilerOptions": {{
    "target": "ES2022",
    "module": "ES2022",
    "moduleResolution": "bundler",
    "outDir": "dist",
    "strict": true,
    "esModuleInterop": true,
    "skipLibCheck": true
  }},
  "include": ["src"]
}}
""",
    "src/index.ts": '''\
export function main(argv: string[] = process.argv.slice(2)): void {{
  console.log(`Hello, ${{argv[0] ?? "world"}}!`);
}}

main();
''',
    "README.md": "# {name}\n\nTypeScript starter. `npm install && npm run build`.\n",
}

_RUST = {
    "Cargo.toml": """\
[package]
name = "{name}"
authors = ["{author}"]
version = "0.1.0"
edition = "2021"

[dependencies]
""",
    "src/main.rs": '''\
fn main() {{
    let args: Vec<String> = std::env::args().skip(1).collect();
    let who = args.first().map(String::as_str).unwrap_or("world");
    println!("Hello, {{who}}!");
}}
''',
    "README.md": "# {name}\n\nRust starter. `cargo run`.\n",
}

_CSHARP = {
    "%s.csproj": """\
<Project Sdk="Microsoft.NET.Sdk">

  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <GenerateDocumentationFile>true</GenerateDocumentationFile>
    <RootNamespace>{ns}.{pkg}</RootNamespace>
  </PropertyGroup>

</Project>
""",
    "Program.cs": '''\
namespace {ns}.{pkg};

public static class Program
{{
    public static void Main(string[] args)
    {{
        Console.WriteLine("Hello, World!");
    }}
}}
''',
    "README.md": """\
# {name}

C# .NET 8 console project. Build and test with the dotnet CLI:

```bash
dotnet build
dotnet run
```
""",
}

_CSHARP_LIB = {
    "%s.csproj": """\
<Project Sdk="Microsoft.NET.Sdk">

  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <GenerateDocumentationFile>true</GenerateDocumentationFile>
    <RootNamespace>{ns}.{pkg}</RootNamespace>
  </PropertyGroup>

</Project>
""",
    "README.md": """\
# {name}

C# .NET 8 class library (domain/application layer). Build: `dotnet build`.
""",
}

_CSHARP_XUNIT = {
    "%s.csproj": """\
<Project Sdk="Microsoft.NET.Sdk">

  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <IsPackable>false</IsPackable>
    <RootNamespace>{ns}.{pkg}</RootNamespace>
  </PropertyGroup>

  <ItemGroup>
    <PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.8.0" />
    <PackageReference Include="xunit" Version="2.6.2" />
    <PackageReference Include="xunit.runner.visualstudio" Version="2.5.6" />
  </ItemGroup>

</Project>
""",
    "SampleTests.cs": '''\
namespace {ns}.{pkg};

using Xunit;

public class SampleTests
{{
    [Fact]
    public void Placeholder() => Assert.True(true);
}}
''',
    "README.md": """\
# {name}

xUnit test project. Run: `dotnet test`.
""",
}

_STEPS = {
    "python-cli": _PYCLINI,
    "fastapi": _FASTAPI,
    "node-ts": _NODE_TS,
    "rust": _RUST,
    # "java" is built by _java_steps() — its src tree must mirror
    # code_namespace(), which is not knowable at import time
    "java": None,
    "csharp": _CSHARP,
    "csharp-lib": _CSHARP_LIB,
    "csharp-xunit": _CSHARP_XUNIT,
}


def create_project(
    workspace: str | Path,
    name: str,
    template: str,
    target_dir: str | None = None,
) -> dict:
    """Scaffold *template* project *name* with a complete .gitignore.

    Deliberately does NOT `git init` — the user drives git themselves;
    the .gitignore simply sits ready in case they do.
    """
    template = (template or "").strip()
    if template not in TEMPLATES:
        raise ToolError(f"Unknown template {template!r}. Available: {', '.join(TEMPLATES)}")
    if not name or "/" in name or name.startswith("."):
        raise ToolError(f"Invalid project name: {name!r}")

    pkg = name.replace("-", "_")
    parent = resolve_path(workspace, target_dir or ".")
    if not parent.is_dir():
        raise ToolError(f"target_dir is not a directory: {target_dir or '.'}")
    target = parent / name
    if target.exists() and any(target.iterdir()):
        raise ToolError(f"Target directory not empty: {rel_to_workspace(workspace, target)}. "
                        "The project ALREADY EXISTS — do not scaffold it again. Continue it: "
                        "read its files and write/extend the implementation with write_file/"
                        "edit_file inside it.")

    files: list[str] = []
    ns = code_namespace()
    steps: dict = _java_steps(name) if template == "java" else _STEPS[template]
    for rel, content in steps.items():
        relpath = rel % pkg if "%s" in rel else rel
        out = target / relpath
        out.parent.mkdir(parents=True, exist_ok=True)
        # java steps are built dynamically (namespaced) — no .format, their
        # raw Java {} braces would trip str.format
        if template != "java":
            content = content.format(name=name, pkg=pkg, ns=ns,
                                     author=code_author(), npmname=npm_name(name))
        out.write_text(content, encoding="utf-8")
        files.append(relpath)

    # every project carries a COMPLETE .gitignore from birth — OS/editor
    # junk, env/log files, dependency caches and this stack's build artifacts.
    (target / ".gitignore").write_text(_gitignore_content(template), encoding="utf-8")
    if ".gitignore" not in files:
        files.append(".gitignore")
    # We deliberately do NOT run `git init` — the user decides whether and
    # when git enters their project; the .gitignore is simply ready for them.
    rel = rel_to_workspace(workspace, target)
    return {
        "project": name,
        "template": template,
        "path": rel,
        "files_created": files,
        "note": (
            "Scaffolded (NO .git — never run git init; the user drives git "
            "themselves; only the .gitignore is pre-written). ALL tool paths "
            f"stay WORKSPACE-relative — tools never 'move into' the project. "
            f"For every file and shell command of this "
            f"project, prefix the path with '{rel}/' "
            f"(write_file('{rel}/src/...'), run_shell('cd {rel} && ...')). "
            "A bare 'src/...' path creates stray folders in the workspace ROOT "
            "(bug). write_file/edit_file make parent directories themselves — "
            f"do NOT run mkdir -p for source folders. Source code lives under "
            f"the namespace {ns} (Java mirrors its package as folders: "
            f"'src/{ns.replace('.', '/')}/...'); EVERY comment in code files "
            "is a 'TACA says:' comment (// TACA says: / /* TACA says: ... */)."
        ),
    }
