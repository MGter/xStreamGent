"""grep 多路径（GrepArgs.paths）：兼容单路径、冲突、去重、总 head_limit 与 rg / Python 回退。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent import search_tools
from xsgent.agent.telemetry import ToolExecMeta
from xsgent.agent.tools import ToolError, build_default_registry


def _registry(root: Path) -> Any:
    return build_default_registry(root)


async def _call(registry: Any, name: str, **args: Any) -> str:
    return await registry.execute(name, json.dumps(args))


@pytest.fixture(params=["rg", "python"])
def search_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """两种搜索引擎都跑一遍：有 rg 用 rg，python 模式强制走回退实现。"""
    if request.param == "rg":
        if shutil.which("rg") is None:
            pytest.skip("没有安装 ripgrep")
    else:
        monkeypatch.setattr(search_tools, "_ripgrep", lambda: None)
    return str(request.param)


def _make_tree(root: Path) -> None:
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("import os\nTODO = 1\nprint('x')\n", "utf-8")
    (root / "src" / "b.txt").write_text("todo later\nTODO 2\n", "utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "note.md").write_text("TODO doc\n", "utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "t.py").write_text("TODO test\n", "utf-8")
    (root / "my file.txt").write_text("TODO spaced\n", "utf-8")


async def test_grep_paths_single_path_compat(tmp_path: Path, search_mode: str) -> None:
    """paths 只给一个路径时与原 path 行为一致。"""
    _make_tree(tmp_path)
    registry = _registry(tmp_path)
    via_path = await _call(registry, "grep", pattern="TODO", path="src/a.py")
    via_paths = await _call(registry, "grep", pattern="TODO", paths=["src/a.py"])
    assert via_paths == via_path
    assert via_paths.splitlines() == ["src/a.py"]


async def test_grep_paths_files_sorted_and_deduped(tmp_path: Path, search_mode: str) -> None:
    """多路径 files 模式合并排序，重复路径与嵌套路径不产生重复结果。"""
    _make_tree(tmp_path)
    registry = _registry(tmp_path)
    result = await _call(
        registry,
        "grep",
        pattern="TODO",
        paths=["docs", "src/a.py", "docs", "src", "src/a.py", "./docs/"],
    )
    assert result.splitlines() == ["docs/note.md", "src/a.py", "src/b.txt"]


async def test_grep_paths_content_and_count(tmp_path: Path, search_mode: str) -> None:
    """多路径 content / count 模式与 glob / ignore_case 组合。"""
    _make_tree(tmp_path)
    registry = _registry(tmp_path)
    content = await _call(
        registry,
        "grep",
        pattern="TODO",
        paths=["src/a.py", "docs", "tests"],
        output_mode="content",
    )
    # rg 多路径并行遍历，输出顺序不固定；按行排序后比较内容
    assert sorted(content.splitlines()) == [
        "docs/note.md:1:TODO doc",
        "src/a.py:2:TODO = 1",
        "tests/t.py:1:TODO test",
    ]
    count = await _call(
        registry,
        "grep",
        pattern="todo",
        paths=["src", "my file.txt"],
        ignore_case=True,
        output_mode="count",
    )
    assert sorted(count.splitlines()) == ["my file.txt:1", "src/a.py:1", "src/b.txt:2"]
    globbed = await _call(
        registry, "grep", pattern="TODO", paths=["src", "docs", "tests"], glob="*.py"
    )
    assert globbed.splitlines() == ["src/a.py", "tests/t.py"]


async def test_grep_paths_keeps_spaces_in_filenames(tmp_path: Path, search_mode: str) -> None:
    """含空格的路径按原样解析，不按空格拆分。"""
    _make_tree(tmp_path)
    registry = _registry(tmp_path)
    result = await _call(registry, "grep", pattern="TODO", paths=["my file.txt"])
    assert result.splitlines() == ["my file.txt"]
    content = await _call(
        registry, "grep", pattern="TODO", paths=["my file.txt"], output_mode="content"
    )
    # 单文件时 rg 不带文件名、Python 回退带相对路径；两者都必须保留完整文件名（未被空格拆分）
    assert "1:TODO spaced" in content
    if search_mode == "python":
        assert content.splitlines() == ["my file.txt:1:TODO spaced"]


async def test_grep_paths_head_limit_is_shared(tmp_path: Path, search_mode: str) -> None:
    """总 head_limit 跨所有路径生效，而不是每条路径各自限制。"""
    (tmp_path / "one.txt").write_text("hit\n" * 4, "utf-8")
    (tmp_path / "two.txt").write_text("hit\n" * 4, "utf-8")
    registry = _registry(tmp_path)
    result = await _call(
        registry,
        "grep",
        pattern="hit",
        paths=["two.txt", "one.txt"],
        output_mode="count",
        head_limit=1,
    )
    lines = result.splitlines()
    assert len(lines) == 2
    assert lines[0] in {"two.txt:4", "one.txt:4"}
    assert "还有更多结果未显示" in lines[1]


async def test_grep_paths_root_covers_others(tmp_path: Path, search_mode: str) -> None:
    """paths 含工作区根时由根覆盖其余路径，等价于搜索整个工作区。"""
    _make_tree(tmp_path)
    registry = _registry(tmp_path)
    with_root = await _call(registry, "grep", pattern="TODO", paths=[".", "src/a.py"])
    plain = await _call(registry, "grep", pattern="TODO")
    assert with_root == plain
    assert with_root.splitlines() == [
        "docs/note.md",
        "my file.txt",
        "src/a.py",
        "src/b.txt",
        "tests/t.py",
    ]


async def test_grep_paths_conflict_with_path(tmp_path: Path, search_mode: str) -> None:
    """paths 与显式非默认 path 冲突报错；path 保持默认 '.' 时忽略它。"""
    _make_tree(tmp_path)
    registry = _registry(tmp_path)
    with pytest.raises(ToolError, match="不能同时提供"):
        await _call(registry, "grep", pattern="TODO", path="src", paths=["docs"])
    ok = await _call(registry, "grep", pattern="TODO", path=".", paths=["docs"])
    assert ok.splitlines() == ["docs/note.md"]


async def test_grep_paths_empty_and_missing_rejected(tmp_path: Path, search_mode: str) -> None:
    """空 paths 校验失败；任一不存在或越界的路径都要报错并带原路径。"""
    _make_tree(tmp_path)
    registry = _registry(tmp_path)
    with pytest.raises(ToolError, match="paths"):
        await _call(registry, "grep", pattern="TODO", paths=[])
    with pytest.raises(ToolError, match=r"路径不存在：missing\.txt"):
        await _call(registry, "grep", pattern="TODO", paths=["src", "missing.txt"])
    with pytest.raises(ToolError, match="越界"):
        await _call(registry, "grep", pattern="TODO", paths=["src", "../outside"])


async def test_grep_paths_records_telemetry(tmp_path: Path, search_mode: str) -> None:
    """多路径里的单个文件目标都记入 telemetry.target_paths。"""
    _make_tree(tmp_path)
    registry = _registry(tmp_path)
    meta = ToolExecMeta()
    await registry.execute(
        "grep",
        json.dumps({"pattern": "TODO", "paths": ["src/a.py", "my file.txt", "docs"]}),
        telemetry=meta,
    )
    assert meta.target_paths == ["src/a.py", "my file.txt"]
