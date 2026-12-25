"""scan_errors: line parsers and the normalized output shape."""

import pytest

from taca_cli.tools import errors
from taca_cli.tools.errors import parse_cargo_short, parse_go_vet, parse_mypy, parse_ruff, parse_tsc, scan_errors


def test_parse_ruff():
    diags = parse_ruff(
        "src/main.py:1:1: F401 `json` imported but unused\n"
        "app/x.py:22:9: E501 Line too long (81 > 88)\n"
    )
    assert [d.tool for d in diags] == ["ruff", "ruff"]
    assert diags[0].file == "src/main.py"
    assert diags[0].line == 1 and diags[0].col == 1
    assert diags[0].code == "F401"
    assert diags[1].line == 22 and diags[1].col == 9
    assert "Line too long" in diags[1].message


def test_parse_tsc():
    diags = parse_tsc(
        "src/index.ts:3:14 - error TS2339: Property 'x' does not exist.\n"
        "src/other.ts:1:1 - warning TS6032: blah\n"
    )
    assert diags[0].code == "TS2339"
    assert diags[0].line == 3 and diags[0].col == 14
    assert diags[0].severity == "error"
    assert diags[1].severity == "warning" and diags[1].code == "TS6032"


def test_parse_cargo_short():
    diags = parse_cargo_short(
        "src/main.rs:2:15: error[E0308]: mismatched types\n"
        "src/lib.rs:7:1: warning: unused variable: `q`\n"
    )
    assert diags[0].file == "src/main.rs"
    assert diags[0].code == "E0308"
    assert diags[0].message == "mismatched types"
    assert diags[1].severity == "warning"


def test_parse_go_vet():
    diags = parse_go_vet("main.go:12:2: unreachable code\nother.go:4: missing package comment\n")
    assert diags[0].line == 12 and diags[0].col == 2
    assert diags[0].message == "unreachable code"


def test_parse_mypy():
    diags = parse_mypy(
        "app/util.py:14: error: Function is missing a return type annotation  [no-any-return]\n"
        "app/util.py:20:4: note: local variable 'q'\n"
    )
    assert diags[0].severity == "error"
    assert diags[0].code == "no-any-return"
    assert "[no-any-return]" not in diags[0].message
    assert diags[1].severity == "warning"


def test_parsers_ignore_noise():
    assert parse_ruff("warning: something odd happened") == []
    assert parse_tsc("Build finished in 1.2s") == []
    assert parse_cargo_short("Finished dev [unoptimized + debuginfo]") == []


@pytest.fixture
def bad_project(tmp_path, monkeypatch):
    # Force the python-compile path instead of ruff being "installed"
    monkeypatch.setattr(errors.shutil, "which", lambda name: None)
    (tmp_path / "broken.py").write_text("def f():\n    return (unclosed\n")
    (tmp_path / "fine.py").write_text("x = 1\n")
    return tmp_path


def test_scan_errors_finds_python_syntax_error(bad_project):
    result = scan_errors(bad_project)
    assert "python-compile" in result["tools_run"]
    assert result["error_count"] >= 1
    diag = next(d for d in result["diagnostics"] if d["file"] == "broken.py")
    assert diag["tool"] == "python-compile"
    assert diag["severity"] == "error"
    assert "SyntaxError" in diag["code"] or "syntax" in diag["message"].lower()


def test_scan_errors_clean_project(tmp_path, monkeypatch):
    monkeypatch.setattr(errors.shutil, "which", lambda name: None)
    (tmp_path / "ok.py").write_text("y = 2\n")
    result = scan_errors(tmp_path)
    assert result["error_count"] == 0

def test_scan_errors_missing_root(tmp_path):
    with pytest.raises(FileNotFoundError):
        scan_errors(tmp_path, root="does_not_exist")


