"""H1 工具层：read_file 分页、读写状态跟踪、edit_file、grep/glob、todo_write。"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent import search_tools
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.session import SessionStore
from xsgent.agent.todo import TodoItem, TodoWriteArgs, render_todos
from xsgent.agent.tools import ToolError, build_default_registry


def _registry(root: Path) -> Any:
    return build_default_registry(root)


async def _call(registry: Any, name: str, **args: Any) -> str:
    return await registry.execute(name, json.dumps(args))


# ---------- read_file ----------


async def test_read_file_pages_large_file(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("\n".join(f"line {i}" for i in range(1, 5001)), "utf-8")
    registry = _registry(tmp_path)

    first = await _call(registry, "read_file", path="big.txt")
    assert first.startswith("     1\tline 1\n")
    assert "  2000\tline 2000" in first
    assert "line 2001" not in first
    assert "offset=2001" in first

    page = await _call(registry, "read_file", path="big.txt", offset=4999, limit=10)
    assert page == "  4999\tline 4999\n  5000\tline 5000"


async def test_read_file_offset_out_of_range_and_empty(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\n", "utf-8")
    (tmp_path / "empty.txt").write_text("", "utf-8")
    registry = _registry(tmp_path)
    with pytest.raises(ToolError, match="超出文件总行数 2"):
        await _call(registry, "read_file", path="a.txt", offset=3)
    assert await _call(registry, "read_file", path="empty.txt") == "（空文件）"


async def test_read_file_truncates_very_long_lines(tmp_path: Path) -> None:
    (tmp_path / "min.js").write_text("x" * 5000, "utf-8")
    result = await _call(_registry(tmp_path), "read_file", path="min.js")
    assert "本行共 5000 字符" in result
    assert len(result) < 2200


# ---------- 读写状态跟踪 ----------


async def test_overwrite_existing_file_requires_read(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("old", "utf-8")
    registry = _registry(tmp_path)
    with pytest.raises(ToolError, match="还没有读过"):
        await _call(registry, "write_file", path="a.txt", content="new")
    await _call(registry, "read_file", path="a.txt")
    await _call(registry, "write_file", path="a.txt", content="new")
    assert (tmp_path / "a.txt").read_text("utf-8") == "new"
    # 自己写过的文件可以继续写，不用重读
    await _call(registry, "write_file", path="a.txt", content="newer")


async def test_new_file_does_not_require_read(tmp_path: Path) -> None:
    await _call(_registry(tmp_path), "write_file", path="fresh.txt", content="x")
    assert (tmp_path / "fresh.txt").read_text("utf-8") == "x"


async def test_external_modification_blocks_edit(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("hello world", "utf-8")
    registry = _registry(tmp_path)
    await _call(registry, "read_file", path="a.txt")
    target.write_text("hello there, world", "utf-8")  # 外部修改（大小变化）
    with pytest.raises(ToolError, match="被修改过"):
        await _call(registry, "edit_file", path="a.txt", old_string="world", new_string="moon")
    await _call(registry, "read_file", path="a.txt")
    await _call(registry, "edit_file", path="a.txt", old_string="world", new_string="moon")
    assert target.read_text("utf-8") == "hello there, moon"


# ---------- edit_file ----------


async def test_edit_file_unique_replace_returns_diff(tmp_path: Path) -> None:
    target = tmp_path / "m.py"
    target.write_text("def f():\n    return 1\n", "utf-8")
    registry = _registry(tmp_path)
    await _call(registry, "read_file", path="m.py")
    result = await _call(
        registry, "edit_file", path="m.py", old_string="return 1", new_string="return 2"
    )
    assert target.read_text("utf-8") == "def f():\n    return 2\n"
    assert result.startswith("已编辑 m.py（替换 1 处）")
    assert "-    return 1" in result and "+    return 2" in result


async def test_edit_file_errors(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("x = 1\nx = 1\n", "utf-8")
    registry = _registry(tmp_path)
    await _call(registry, "read_file", path="a.txt")
    with pytest.raises(ToolError, match="匹配到 2 处"):
        await _call(registry, "edit_file", path="a.txt", old_string="x = 1", new_string="x = 2")
    with pytest.raises(ToolError, match="没有找到"):
        await _call(registry, "edit_file", path="a.txt", old_string="y", new_string="z")
    with pytest.raises(ToolError, match="相同"):
        await _call(registry, "edit_file", path="a.txt", old_string="x", new_string="x")
    with pytest.raises(ToolError, match="文件不存在"):
        await _call(registry, "edit_file", path="nope.txt", old_string="a", new_string="b")
    result = await _call(
        registry,
        "edit_file",
        path="a.txt",
        old_string="x = 1",
        new_string="x = 2",
        replace_all=True,
    )
    assert "替换 2 处" in result
    assert target.read_text("utf-8") == "x = 2\nx = 2\n"


async def test_edit_file_preserves_crlf(tmp_path: Path) -> None:
    target = tmp_path / "w.txt"
    target.write_bytes(b"a\r\nb\r\nc\r\n")
    registry = _registry(tmp_path)
    await _call(registry, "read_file", path="w.txt")
    await _call(registry, "edit_file", path="w.txt", old_string="a\nb", new_string="A\nB")
    assert target.read_bytes() == b"A\r\nB\r\nc\r\n"


async def test_edit_file_read_only_denied(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", "utf-8")
    registry = _registry(tmp_path)
    await _call(registry, "read_file", path="a.txt")
    policy = SandboxExecutionPolicy(mode=SandboxMode.READ_ONLY, workspace_root=tmp_path)
    with pytest.raises(ToolError, match="read-only"):
        await registry.execute(
            "edit_file",
            json.dumps({"path": "a.txt", "old_string": "x", "new_string": "y"}),
            policy=policy,
        )


# ---------- grep / glob ----------


def _make_tree(root: Path) -> None:
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("import os\nTODO = 1\nprint('x')\n", "utf-8")
    (root / "src" / "b.txt").write_text("todo later\n", "utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "dep.py").write_text("TODO = 2\n", "utf-8")
    (root / "bin.dat").write_bytes(b"TODO\0\0\0")


@pytest.fixture(params=["rg", "python"])
def search_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "rg":
        if shutil.which("rg") is None:
            pytest.skip("没有安装 ripgrep")
    else:
        monkeypatch.setattr(search_tools, "_ripgrep", lambda: None)
    return str(request.param)


async def test_grep_modes(tmp_path: Path, search_mode: str) -> None:
    _make_tree(tmp_path)
    if search_mode == "rg":  # rg 默认不跳过 node_modules（无 .gitignore），给它一个
        (tmp_path / ".gitignore").write_text("node_modules/\n", "utf-8")
    registry = _registry(tmp_path)

    files = await _call(registry, "grep", pattern="TODO")
    assert files.splitlines() == ["src/a.py"]

    ci = await _call(registry, "grep", pattern="todo", ignore_case=True, glob="*.txt")
    assert ci.splitlines() == ["src/b.txt"]

    content = await _call(registry, "grep", pattern="TODO", output_mode="content")
    assert content.splitlines() == ["src/a.py:2:TODO = 1"]

    ctx = await _call(registry, "grep", pattern="TODO", output_mode="content", context=1)
    assert "src/a.py-1-import os" in ctx and "src/a.py-3-print('x')" in ctx

    count = await _call(registry, "grep", pattern="o", output_mode="count", path="src/b.txt")
    assert count.strip().endswith("1")

    assert await _call(registry, "grep", pattern="nothing-here") == "没有匹配。"


async def test_grep_rejects_outside_and_bad_regex(tmp_path: Path, search_mode: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("x\n", "utf-8")
    registry = _registry(ws)
    with pytest.raises(ToolError, match="越界"):
        await _call(registry, "grep", pattern="x", path="..")
    with pytest.raises(ToolError):
        await _call(registry, "grep", pattern="(unclosed")


async def test_grep_head_limit(tmp_path: Path, search_mode: str) -> None:
    (tmp_path / "many.txt").write_text("hit\n" * 50, "utf-8")
    result = await _call(
        _registry(tmp_path), "grep", pattern="hit", output_mode="content", head_limit=5
    )
    lines = result.splitlines()
    assert len(lines) == 6 and lines[:5] == [f"many.txt:{i}:hit" for i in range(1, 6)]
    assert "还有更多结果未显示" in lines[-1]


async def test_glob_lists_recent_first_and_skips_deps(tmp_path: Path) -> None:
    _make_tree(tmp_path)
    old = tmp_path / "src" / "a.py"
    os.utime(old, (1, 1))
    (tmp_path / "src" / "pkg").mkdir()
    (tmp_path / "src" / "pkg" / "c.py").write_text("", "utf-8")
    registry = _registry(tmp_path)

    result = await _call(registry, "glob", pattern="**/*.py")
    assert result.splitlines() == ["src/pkg/c.py", "src/a.py"]
    assert await _call(registry, "glob", pattern="*.py", path="src") == "src/a.py"
    assert await _call(registry, "glob", pattern="*.rs") == "没有匹配的文件。"


# ---------- todo_write ----------


def test_todo_validation_and_render() -> None:
    args = TodoWriteArgs.model_validate(
        {
            "todos": [
                {"content": "写测试", "status": "completed"},
                {"content": "  实现  功能 ", "status": "in_progress"},
                {"content": "更新文档", "status": "pending"},
            ]
        }
    )
    assert args.todos[1].content == "实现 功能"
    assert render_todos(args.todos) == (
        "任务清单（1/3 已完成）：\n[x] 写测试\n[~] 实现 功能\n[ ] 更新文档"
    )
    # 并行推进多子代理波次时允许同时有多条 in_progress
    parallel = TodoWriteArgs.model_validate(
        {
            "todos": [
                {"content": "子任务 A", "status": "in_progress"},
                {"content": "子任务 B", "status": "in_progress"},
            ]
        }
    )
    assert [t.status for t in parallel.todos] == ["in_progress", "in_progress"]
    with pytest.raises(ValueError, match="空"):
        TodoWriteArgs.model_validate({"todos": [{"content": "   ", "status": "pending"}]})


def test_todos_persist_across_resume(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    session.set_todos([TodoItem(content="第一步", status="in_progress")])
    session.set_todos(
        [
            TodoItem(content="第一步", status="completed"),
            TodoItem(content="第二步", status="pending"),
        ]
    )
    loaded = store.load(session.id)
    assert [(item.content, item.status) for item in loaded.todos] == [
        ("第一步", "completed"),
        ("第二步", "pending"),
    ]


# ---------- TUI 辅助 ----------


def test_split_numbered_lines_and_edit_change(tmp_path: Path) -> None:
    from xsgent.llm import ToolCall
    from xsgent.tui.formatting import split_numbered_lines, write_file_change

    assert split_numbered_lines("    10\ta\n    11\tb\n...[文件共 99 行]") == ("", "a\nb", 10)
    assert split_numbered_lines("a.py:3-4 function f\n     3\tx\n     4\ty") == (
        "a.py:3-4 function f",
        "x\ny",
        3,
    )
    assert split_numbered_lines("plain text") is None

    (tmp_path / "a.py").write_text("x = 1\ny = 2\n", "utf-8")
    call = ToolCall(
        id="c1",
        name="edit_file",
        arguments=json.dumps({"path": "a.py", "old_string": "y = 2", "new_string": "y = 3"}),
    )
    change = write_file_change(call, tmp_path)
    assert change is not None
    assert (change.added, change.removed, change.new_file) == (1, 1, False)


async def test_agent_todo_write_updates_session(tmp_path: Path) -> None:
    from typing import cast

    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.loop import Agent
    from xsgent.agent.session import Session
    from xsgent.llm import LLM, AssistantTurn, ToolCall, TurnComplete

    class Scripted:
        def __init__(self, turns: list[AssistantTurn]) -> None:
            self.turns = turns
            self.requests: list[Any] = []

        async def stream_turn(self, messages: Any, tools: Any = None) -> Any:
            self.requests.append(list(messages))
            yield TurnComplete(self.turns.pop(0), usage=None)

    good = ToolCall(
        id="t1",
        name="todo_write",
        arguments=json.dumps({"todos": [{"content": "做一件事", "status": "in_progress"}]}),
    )
    bad = ToolCall(id="t2", name="todo_write", arguments=json.dumps({"todos": [{"x": 1}]}))
    llm = Scripted(
        [
            AssistantTurn(content="", tool_calls=[good]),
            AssistantTurn(content="", tool_calls=[bad]),
            AssistantTurn(content="好了", tool_calls=[]),
        ]
    )
    session = Session(id="s", created_at="2026-12-21T00:00:00+08:00", cwd=str(tmp_path))
    agent = Agent(
        llm=cast(LLM, llm),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
    )
    assert await agent.run(session, "开始") == "好了"
    assert [(t.content, t.status) for t in session.todos] == [("做一件事", "in_progress")]
    assert llm.requests[1][-1]["content"].startswith("任务清单（0/1 已完成）")
    assert "[效率提示]" in llm.requests[1][-1]["content"]
    assert llm.requests[2][-1]["content"].startswith("错误：todo_write 的参数不合法")


async def test_todo_write_only_nudge_fires_once_and_skips_batched_calls(tmp_path: Path) -> None:
    """单独调用 todo_write 每回合仅提醒一次；与实际工具同批发出时不提醒。"""
    from typing import cast

    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.loop import Agent
    from xsgent.agent.session import Session
    from xsgent.llm import LLM, AssistantTurn, ToolCall, TurnComplete

    class Scripted:
        def __init__(self, turns: list[AssistantTurn]) -> None:
            self.turns = turns
            self.requests: list[Any] = []

        async def stream_turn(self, messages: Any, tools: Any = None) -> Any:
            self.requests.append(list(messages))
            yield TurnComplete(self.turns.pop(0), usage=None)

    todo_1 = ToolCall(
        id="t1",
        name="todo_write",
        arguments=json.dumps({"todos": [{"content": "看目录", "status": "in_progress"}]}),
    )
    todo_2 = ToolCall(
        id="t2",
        name="todo_write",
        arguments=json.dumps({"todos": [{"content": "看目录", "status": "completed"}]}),
    )
    ls = ToolCall(id="l1", name="list_dir", arguments="{}")

    # 1) 连续两次单独 todo_write，只提醒第一次
    llm_solo = Scripted(
        [
            AssistantTurn(content="", tool_calls=[todo_1]),
            AssistantTurn(content="", tool_calls=[todo_2]),
            AssistantTurn(content="完成", tool_calls=[]),
        ]
    )
    s1 = Session(id="s1", created_at="2026-12-24T00:00:00+08:00", cwd=str(tmp_path))
    agent1 = Agent(
        llm=cast(LLM, llm_solo),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(s1, []),
    )
    assert await agent1.run(s1, "开始") == "完成"
    assert "[效率提示]" in llm_solo.requests[1][-1]["content"]
    assert "[效率提示]" not in llm_solo.requests[2][-1]["content"]

    # 2) 与 list_dir 同批发出，不触发效率提示
    llm_batch = Scripted(
        [
            AssistantTurn(content="", tool_calls=[todo_1, ls]),
            AssistantTurn(content="完成", tool_calls=[]),
        ]
    )
    s2 = Session(id="s2", created_at="2026-12-24T00:00:00+08:00", cwd=str(tmp_path))
    agent2 = Agent(
        llm=cast(LLM, llm_batch),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(s2, []),
    )
    assert await agent2.run(s2, "开始") == "完成"
    assert all("[效率提示]" not in str(m.get("content", "")) for m in llm_batch.requests[1])
