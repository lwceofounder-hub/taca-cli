"""Project scaffolding tool: create ready-to-code starter projects."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .base import ToolError, rel_to_workspace, resolve_path

TEMPLATES = ("python-cli", "fastapi", "node-ts", "rust", "java", "csharp", "csharp-lib", "csharp-xunit")

_PYCLINI = {
    "pyproject.toml": """\
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "{name}"
version = "0.1.0"
requires-python = ">=3.11"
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
    ".gitignore": "__pycache__/\n*.egg-info/\n.venv/\ndist/\n.pytest_cache/\n",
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
    ".gitignore": "__pycache__/\n*.egg-info/\n.venv/\n.pytest_cache/\n",
}

_NODE_TS = {
    "package.json": """\
{{
  "name": "{name}",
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
    ".gitignore": "node_modules/\ndist/\n",
}

_RUST = {
    "Cargo.toml": """\
[package]
name = "{name}"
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
    ".gitignore": "/target\n",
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
  </PropertyGroup>

</Project>
""",
    "Program.cs": '''\
namespace {name};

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
    ".gitignore": "bin\nobj\n",
}

_CSHARP_LIB = {
    "%s.csproj": """\
<Project Sdk="Microsoft.NET.Sdk">

  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <GenerateDocumentationFile>true</GenerateDocumentationFile>
  </PropertyGroup>

</Project>
""",
    "README.md": """\
# {name}

C# .NET 8 class library (domain/application layer). Build: `dotnet build`.
""",
    ".gitignore": "bin\nobj\n",
}

_CSHARP_XUNIT = {
    "%s.csproj": """\
<Project Sdk="Microsoft.NET.Sdk">

  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <IsPackable>false</IsPackable>
  </PropertyGroup>

  <ItemGroup>
    <PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.8.0" />
    <PackageReference Include="xunit" Version="2.6.2" />
    <PackageReference Include="xunit.runner.visualstudio" Version="2.5.6" />
  </ItemGroup>

</Project>
""",
    "SampleTests.cs": '''\
namespace {name};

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
    ".gitignore": "bin\nobj\n",
}

_JAVA = {
    "src/Main.java": '''\
public class Main {{
    public static void main(String[] args) {{
        System.out.println("Hello, World!");
    }}
}}
''',
    "README.md": """\
# {name}

Java starter. Build and run:

```bash
javac -d bin src/Main.java
java -cp bin Main
```
""",
    ".gitignore": "bin/\n*.class\n",
}

_STEPS = {
    "python-cli": _PYCLINI,
    "fastapi": _FASTAPI,
    "node-ts": _NODE_TS,
    "rust": _RUST,
    "java": _JAVA,
    "csharp": _CSHARP,
    "csharp-lib": _CSHARP_LIB,
    "csharp-xunit": _CSHARP_XUNIT,
}

# Per-template guidance returned to the model on create_project — the Java
# CalculatorSwing hit (2026-12-25) showed an agent improvising when javac was
# absent: it pasted the build commands into Main.java and left the entry
# class unimplemented. The note points it at the supported verify path.
_TEMPLATE_NOTES: dict[str, str] = {
    "java": (
        "Java scaffold ready. VERIFY with scan_errors — it compiles every .java "
        "source with javac automatically. If javac is missing, STOP and tell the "
        "user to install a JDK; never write build/run shell commands into .java "
        "files (commands belong in run_shell or the README). Implement the entry "
        "class in src/ before finishing."
    ),
}


def create_project(
    workspace: str | Path,
    name: str,
    template: str,
    target_dir: str | None = None,
) -> dict:
    """Scaffold *template* project *name*, then `git init` it."""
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
        raise ToolError(f"Target directory not empty: {rel_to_workspace(workspace, target)}")

    files: list[str] = []
    for rel, content in _STEPS[template].items():
        relpath = rel % pkg if "%s" in rel else rel
        out = target / relpath
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content.format(name=name, pkg=pkg), encoding="utf-8")
        files.append(relpath)

    git_initialized = False
    if shutil.which("git"):
        proc = subprocess.run(
            ["git", "init", "-q"],
            cwd=str(target),
            capture_output=True,
            text=True,
            timeout=30,
        )
        git_initialized = proc.returncode == 0

    return {
        "project": name,
        "template": template,
        "path": rel_to_workspace(workspace, target),
        "files_created": files,
        "git_initialized": git_initialized,
        **({"note": _TEMPLATE_NOTES[template]} if template in _TEMPLATE_NOTES else {}),
    }
