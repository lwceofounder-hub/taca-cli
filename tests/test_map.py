"""Project symbol map: extraction, workspace jail, caps, build-tree skip."""

import pytest

from taca_cli.tools.base import ToolError
from taca_cli.tools.map import MAX_SYMBOLS_PER_FILE, _scan_text, project_map


def test_map_extracts_python_and_ts(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "scene.tsx").write_text(
        "import {foo} from './x'\n"
        "export interface IfcEntity { id: string }\n"
        "export function loadIfc(f: string) {\n"
        "  return f\n"
        "}\n"
        "export const useScene = (path: string) => null\n"
        "export class BimRender { }\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "parser.py").write_text(
        "class Parser:\n"
        "    def parse(self, text):\n"
        "        return text\n"
        "\n"
        "def tokenize(text):\n"
        "    return []\n",
        encoding="utf-8",
    )
    # build tree noise must never appear
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.js").write_text("function sneaky() {}\n", encoding="utf-8")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "bundle.js").write_text("function bundled() {}\n", encoding="utf-8")

    out = project_map(tmp_path, path="")
    assert out["file_count"] == 2 and out["symbol_count"] == 7
    map_text = out["map"]
    for sig in ("class Parser", "def parse", "def tokenize",
                "type IfcEntity", "fn loadIfc", "class BimRender"):
        assert sig in map_text
    assert "node_modules" not in map_text and "dist" not in map_text
    # arrow-const form
    assert "fn useScene" in map_text


def test_map_single_file(tmp_path):
    f = tmp_path / "only.py"
    f.write_text("def a():\n    pass\n\n\ndef b():\n    pass\n", encoding="utf-8")
    out = project_map(tmp_path, path="only.py")
    assert out["file_count"] == 1
    assert out["map"].splitlines()[0].endswith("only.py:")


def test_map_jailed(tmp_path):
    with pytest.raises(ToolError):
        project_map(tmp_path, path="../outside")


def test_map_missing_dir(tmp_path):
    with pytest.raises(ToolError):
        project_map(tmp_path, path="nope/")


def test_map_symbols_capped_per_file(tmp_path):
    body = "\n".join(f"def fn_{i}():\n    pass" for i in range(40))
    sigs = _scan_text(body)
    assert len(sigs) == MAX_SYMBOLS_PER_FILE
    assert sigs[0] == "def fn_0"


def test_map_go_and_java(tmp_path):
    (tmp_path / "m.go").write_text(
        "package m\nfunc Load(x string) string {\n  return x\n}\n"
        "func (s *Store) Get(k string) string { return k }\n",
        encoding="utf-8",
    )
    (tmp_path / "Main.java").write_text(
        "public class Main {\n"
        "    public static void main(String[] args) {}\n"
        "}\n",
        encoding="utf-8",
    )
    out = project_map(tmp_path, path="")
    text = out["map"]
    assert "func Load" in text
    assert "func Get" in text  # receiver methods on other lines hit the go rule
    assert "class Main" in text
    assert "fn main" in text
