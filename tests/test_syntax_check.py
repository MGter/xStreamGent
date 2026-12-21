"""H10.1 编辑后语法检查。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from xsgent.agent.syntax_check import check_syntax
from xsgent.agent.tools import build_default_registry

needs_cpp = pytest.mark.skipif(
    importlib.util.find_spec("tree_sitter_cpp") is None, reason="未安装 xsgent[cpp]"
)


def test_python_json_toml() -> None:
    assert check_syntax(Path("a.py"), "def f():\n    return 1\n") is None
    assert "第 2 行" in (check_syntax(Path("a.py"), "x = 1\ndef f(:\n") or "")
    assert "第 1 行" in (check_syntax(Path("a.json"), '{"a": }') or "")
    assert check_syntax(Path("a.toml"), "a = 1\n") is None
    assert check_syntax(Path("a.toml"), "a = = 1\n") is not None
    assert check_syntax(Path("a.txt"), "anything (") is None


@needs_cpp
def test_cpp_error_located() -> None:
    assert check_syntax(Path("a.cpp"), "int main() { return 0; }\n") is None
    problem = check_syntax(Path("a.cpp"), "int main() {\n  int x = ;\n  return 0;\n}\n")
    assert problem is not None and "第 2 行" in problem


async def test_edit_file_reports_syntax_error(tmp_path: Path) -> None:
    target = tmp_path / "m.py"
    target.write_text("def f():\n    return 1\n", encoding="utf-8")
    registry = build_default_registry(tmp_path)
    await registry.execute("read_file", json.dumps({"path": "m.py"}))
    result = await registry.execute(
        "edit_file",
        json.dumps({"path": "m.py", "old_string": "return 1", "new_string": "return (1"}),
    )
    assert "语法检查" in result
    ok = await registry.execute(
        "edit_file",
        json.dumps({"path": "m.py", "old_string": "return (1", "new_string": "return (1)"}),
    )
    assert "语法检查" not in ok
