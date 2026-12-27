"""Path sandboxing and fs tool behavior."""

import pytest

from taca_cli.tools import fs
from taca_cli.tools.base import ToolError


@pytest.fixture
def ws(tmp_path):
    return tmp_path


class TestPathJail:
    def test_relative_ok(self, tmp_path):
        p = fs.resolve_path(tmp_path, "src/main.py")
        assert p == tmp_path / "src" / "main.py"

    def test_absolute_inside_ok(self, tmp_path):
        p = fs.resolve_path(tmp_path, str(tmp_path / "a.txt"))
        assert p == tmp_path / "a.txt"

    def test_traversal_rejected(self, tmp_path):
        with pytest.raises(ToolError, match="escapes the workspace"):
            fs.resolve_path(tmp_path, "../../etc/passwd")

    def test_absolute_outside_rejected(self, tmp_path):
        with pytest.raises(ToolError, match="escapes the workspace"):
            fs.resolve_path(tmp_path, "/etc/passwd")

    def test_symlink_escape_rejected(self, tmp_path):
        outside = tmp_path.parent / f"outside-{tmp_path.name}"
        outside.mkdir(exist_ok=True)
        leak = tmp_path / "leaky"
        leak.symlink_to(outside)
        with pytest.raises(ToolError, match="escapes the workspace"):
            fs.resolve_path(tmp_path, "leaky/secret.txt")

    def test_write_rejects_escape(self, tmp_path):
        with pytest.raises(ToolError):
            fs.write_file(tmp_path, "../evil.txt", "no")

    def test_edit_rejects_escape(self, tmp_path):
        with pytest.raises(ToolError):
            fs.edit_file(tmp_path, "../evil.txt", "a", "b")


class TestReadWrite:
    def test_write_creates_parents(self, tmp_path):
        result = fs.write_file(tmp_path, "a/b/c.txt", "hi\n")
        assert (tmp_path / "a" / "b" / "c.txt").read_text() == "hi\n"
        assert result["action"] == "created"

    def test_write_unchanged(self, tmp_path):
        fs.write_file(tmp_path, "x.txt", "same")
        assert fs.write_file(tmp_path, "x.txt", "same")["action"] == "unchanged"

    def test_read_numbered_lines_with_range(self, tmp_path):
        fs.write_file(tmp_path, "f.txt", "l1\nl2\nl3\n")
        result = fs.read_file(tmp_path, "f.txt", start_line=2, end_line=3)
        assert result["total_lines"] == 3
        assert "l2" in result["content"] and "l3" in result["content"] and "|      1 |" not in result["content"]

    def test_read_missing_raises(self, tmp_path):
        with pytest.raises(ToolError, match="not found"):
            fs.read_file(tmp_path, "nope.txt")

    def test_update_shows_diff(self, tmp_path):
        fs.write_file(tmp_path, "g.txt", "one\ntwo\n")
        result = fs.write_file(tmp_path, "g.txt", "one\nTWO\n")
        assert result["action"] == "updated"
        assert "-two" in result["diff"] and "+TWO" in result["diff"]


class TestEditFile:
    def test_edit_applies_and_returns_diff(self, tmp_path):
        fs.write_file(tmp_path, "code.py", "a = 1\nb = 2\n")
        result = fs.edit_file(tmp_path, "code.py", "b = 2", "b = 3")
        assert (tmp_path / "code.py").read_text() == "a = 1\nb = 3\n"
        assert "-b = 2" in result["diff"]
        assert "+b = 3" in result["diff"]

    def test_dry_run_does_not_write(self, tmp_path):
        fs.write_file(tmp_path, "f.txt", "alpha\n")
        result = fs.edit_file(tmp_path, "f.txt", "alpha", "beta", apply=False)
        assert (tmp_path / "f.txt").read_text() == "alpha\n"
        assert "+beta" in result["diff"]

    def test_ambiguous_edit_rejected(self, tmp_path):
        fs.write_file(tmp_path, "dup.txt", "x\nx\n")
        with pytest.raises(ToolError, match="occurs 2 times"):
            fs.edit_file(tmp_path, "dup.txt", "x", "y")

    def test_replace_all(self, tmp_path):
        fs.write_file(tmp_path, "dup.txt", "x\nx\n")
        result = fs.edit_file(tmp_path, "dup.txt", "x", "y", replace_all=True)
        assert result["replacements"] == 2
        assert (tmp_path / "dup.txt").read_text() == "y\ny\n"

    def test_missing_string_message(self, tmp_path):
        fs.write_file(tmp_path, "f.txt", "hello\n")
        with pytest.raises(ToolError, match="old_string not found"):
            fs.edit_file(tmp_path, "f.txt", "world", "!")


class TestGrep:
    def test_regex_and_glob(self, tmp_path):
        fs.write_file(tmp_path, "a.py", "def alpha(): pass\n")
        fs.write_file(tmp_path, "b.md", "alpha beta\n")
        result = fs.grep_search(tmp_path, r"alpha\(\)", glob="*.py")
        assert result["match_count"] == 1
        assert result["matches"][0]["file"] == "a.py"

    def test_skips_ignored_dirs(self, tmp_path):
        fs.write_file(tmp_path, "node_modules/pkg/index.js", "needle\n")
        with pytest.raises(ToolError, match="No matches"):
            fs.grep_search(tmp_path, "needle")

    def test_invalid_regex(self, tmp_path):
        with pytest.raises(ToolError, match="Invalid regex"):
            fs.grep_search(tmp_path, "([")


class TestListDir:
    def test_dirs_listed_first(self, tmp_path):
        (tmp_path / "sub").mkdir()
        fs.write_file(tmp_path, "top.txt", "x")
        result = fs.list_dir(tmp_path)
        assert result["entries"] == ["sub/", "top.txt"]


from taca_cli.tools.fs import edit_file


def test_edit_rescue_escaped_newline(tmp_path):
    f = tmp_path / "prog.cs"
    f.write_text("int A;\nint B;\nint C;\n", encoding="utf-8")
    result = edit_file(
        tmp_path, "prog.cs",
        old_string="int B;\\nint C;",
        new_string="int B2;//\nint C;",
    )
    assert result["occurrences"] == 1
    text = f.read_text(encoding="utf-8")
    assert "int B2;//\nint C;\n" in text


def test_write_rejects_shell_commands_as_java_code(tmp_path):
    with pytest.raises(ToolError, match="shell commands"):
        fs.write_file(tmp_path, "CalculatorSwing/src/Main.java",
                      "javac CalculatorSwing/src/Main.java\njava -cp CalculatorSwing/src Main\n")


def test_write_real_java_code_still_passes_guard(tmp_path):
    p = fs.write_file(tmp_path, "src/Main.java",
                      "public class Main {\n    public static void main(String[] args) {\n        System.out.println(\"java\");\n    }\n}\n")
    assert p["action"] == "created"
    assert (tmp_path / "src" / "Main.java").read_text().startswith("public class Main")


def test_shell_guard_ignores_readme_and_short_files(tmp_path):
    fs.write_file(tmp_path, "README.md", "javac -d bin src/Main.java\n")
    assert (tmp_path / "README.md").is_file()


def test_placeholder_document_refused(tmp_path):
    """User hit 2026-12-27: '500-word Korean essay in GeneralAungSan.txt'
    produced a one-line DESCRIPTION of the essay. The stub must be refused
    so the model composes the real content instead."""
    with pytest.raises(ToolError, match="PLACEHOLDER"):
        fs.write_file(tmp_path, "GeneralAungSan.txt",
                      "(Essay content in Korean, approximately 500 words, "
                      "about General Aung San)")
    # the same shape with different phrasing
    with pytest.raises(ToolError, match="PLACEHOLDER"):
        fs.write_file(tmp_path, "report.txt",
                      "placeholder for the quarterly report, approximately "
                      "300 words to follow later")
    # empty document content is refused too
    with pytest.raises(ToolError, match="EMPTY document"):
        fs.write_file(tmp_path, "empty.txt", "  \n \n")


def test_real_document_content_still_writes(tmp_path):
    ok = fs.write_file(tmp_path, "essay.txt",
                       "에세이 시작\n\n" + "문장입니다. " * 60)
    assert ok["action"] == "created"


def test_binary_document_formats_refused(tmp_path):
    with pytest.raises(ToolError, match="BINARY document"):
        fs.write_file(tmp_path, "essay.doc", "text essay content")
    with pytest.raises(ToolError, match="BINARY document"):
        fs.write_file(tmp_path, "essay.docx", "text essay content")
