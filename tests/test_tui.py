"""TUI 测试：无头运行 Textual App，验证输入、流式渲染、审批弹窗、斜杠命令、取消与恢复。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from pydantic import SecretStr
from rich.console import Console, Group
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from textual import events
from textual.color import Color
from textual.widgets import Button, Input, OptionList, SelectionList, Static, TabbedContent

from xsgent import __version__
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import AskOption, AskOutcome, AskRequest, AskResponse
from xsgent.agent.ask_tool import ASK_TOOL_NAME, format_ask_result
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session, SessionStore, create_child_session
from xsgent.app import zmodem
from xsgent.app.zmodem import TransferResult
from xsgent.config import ModelOption, Settings
from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import StatusActivity, StatusPhase, StatusSnapshot
from xsgent.tui import app as tui_app
from xsgent.tui import explorer as explorer_module
from xsgent.tui.app import XsgentApp
from xsgent.tui.explorer import Explorer, FileSearch
from xsgent.tui.hints import HintScreen, hint_labels
from xsgent.tui.preferences import (
    WorkspaceState,
    last_session,
    load_collapsed_workspaces,
    load_theme,
    load_tui_settings,
    load_workspace_order,
    merge_workspace_order,
    move_workspace_order,
    order_workspaces,
    save_workspace_order,
)
from xsgent.tui.provider_settings import ProvidersEditor
from xsgent.tui.screens import (
    ApprovalScreen,
    AskScreen,
    HelpScreen,
    MessageMenu,
    RenameScreen,
    SettingsScreen,
    SubagentDetailScreen,
    ThemeScreen,
)
from xsgent.tui.theme import THEMES, XSGENT_DARK_THEME, ThemePalette
from xsgent.tui.widgets import (
    WORKSPACE_OPTION_PREFIX,
    ActivityBar,
    AssistantMessage,
    GoalBar,
    PromptInput,
    ResizeHandle,
    SlashMenu,
    SubagentPanel,
    SubagentRow,
    SystemLine,
    ToolResultBlock,
    UsageFooter,
    UserMessage,
    WelcomeBanner,
)


def _settings() -> Settings:
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


def _make_app(
    monkeypatch: Any, tmp_path: Path, *, resumed: bool = False
) -> tuple[XsgentApp, Session]:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    store = SessionStore()
    session = store.create(tmp_path)
    app = XsgentApp(
        settings=_settings(),
        root=tmp_path,
        store=store,
        session=session,
        resumed=resumed,
        provider=None,
    )
    return app, session


def _panel_text(panel: SubagentPanel) -> str:
    return "\n".join(_plain(widget) for widget in panel.query(Static))


async def test_subagent_panel(monkeypatch: Any, tmp_path: Path) -> None:
    app, session = _make_app(monkeypatch, tmp_path)
    async with app.run_test() as pilot:
        panel = app.query_one(SubagentPanel)
        await pilot.press("alt+a")
        assert panel.display and panel.has_focus
        assert "暂无" in _panel_text(panel)
        session.record_subagent_started(child_id="a", label="worker", description="检查日志")
        session.subagents["a"].update(phase=StatusPhase.TOOL_RUNNING, detail="read_file")
        await pilot.pause(0.2)
        assert "调用工具 read_file" in _panel_text(panel)
        session.record_subagent_result(
            child_id="a",
            label="worker",
            description="检查日志",
            status="failed",
            usage=TokenUsage(total_tokens=33),
            error="测试失败",
        )
        await pilot.pause(0.2)
        assert "测试失败" in _panel_text(panel) and "33 tokens" in _panel_text(panel)
        await pilot.press("alt+e")
        assert panel.display and app.query_one("#files").display
        await pilot.click("#agents-toggle")
        assert panel.display and panel.has_focus
        await pilot.click("#agents-toggle")
        assert not panel.display and app.query_one("#files").display
        await pilot.press("alt+a", "escape")
        assert not panel.display and app.query_one(PromptInput).has_focus
        session.record_subagent_started(child_id="b", label="other", description="中断")
        restored = SessionStore().load(session.id)
        assert restored.subagents["a"]["status"] == "failed"
        assert restored.subagents["b"]["status"] == "unknown"


async def test_subagent_detail(monkeypatch: Any, tmp_path: Path) -> None:
    app, session = _make_app(monkeypatch, tmp_path)
    child = create_child_session(session, label="subagent-1")
    session.subagent_sessions[child.id] = child
    session.record_subagent_started(child_id=child.id, label="subagent-1", description="查日志")
    child.append_message({"role": "user", "content": "读一下 app.log"})
    child.append_message(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "app.log"}'},
                }
            ],
        }
    )
    async with app.run_test() as pilot:
        panel = app.query_one(SubagentPanel)
        await pilot.press("alt+a")
        await pilot.pause(0.2)
        await pilot.press("down", "enter")
        await pilot.pause(0.2)
        screen = app.screen
        assert isinstance(screen, SubagentDetailScreen)
        assert any("读一下 app.log" in _plain(w) for w in screen.query(UserMessage))
        (call,) = screen.query(ToolResultBlock)
        assert "◐" in _plain(call)  # 运行中、还没有结果
        child.append_message({"role": "tool", "tool_call_id": "c1", "content": "ERROR boom"})
        record = session.subagents[child.id]
        record["stream"] = (len(child.messages), "日志里")  # 正在逐字生成
        await pilot.pause(0.3)
        assert "ERROR boom" in _plain(call)
        (draft,) = screen.query(AssistantMessage)
        assert "日志里" in draft.markdown.source
        record["stream"] = (len(child.messages), "日志里有 boom")
        await pilot.pause(0.3)
        assert draft.markdown.source == "日志里有 boom"
        child.append_message({"role": "assistant", "content": "日志里有 boom 错误"})
        await pilot.pause(0.3)
        (final,) = screen.query(AssistantMessage)  # 落入子会话后草稿被正式消息替换
        assert final is not draft and final.markdown.source == "日志里有 boom 错误"
        await pilot.press("escape")
        assert not app.screen.is_modal and panel.display

        # 历史会话：内存里没有子会话对象时从磁盘加载
        session.record_subagent_result(
            child_id=child.id,
            label="subagent-1",
            description="查日志",
            status="completed",
            usage=TokenUsage(total_tokens=5),
        )
        session.subagent_sessions.clear()
        await pilot.pause(0.2)
        panel.query_one(SubagentRow).action_open()
        await pilot.pause(0.2)
        assert isinstance(app.screen, SubagentDetailScreen)
        assert "ERROR boom" in _plain(app.screen.query_one(ToolResultBlock))


async def test_explorer(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.md").write_text("# 示例", encoding="utf8")
    (folder / "b.py").write_text("print(1)")
    async with app.run_test() as pilot:
        panel = app.query_one("#files", Explorer)
        assert not panel.display
        await pilot.press("x")
        await pilot.click("#files-toggle")
        await pilot.pause()
        assert panel.options.has_focus and app.query_one("#files-toggle").has_class("active")
        await pilot.press("enter", "down", "enter")
        await pilot.pause()
        assert panel.mode == "preview"
        assert panel.preview.kind == "markdown"
        assert not app.screen.is_modal and panel.has_focus_within
        await pilot.press("escape", "down", "enter")
        await pilot.pause()
        assert panel.mode == "preview"
        assert panel.preview.kind == "code"
        await pilot.press("escape", "alt+e")
        assert not panel.display and app.query_one(PromptInput).value == "x"


async def test_explorer_single_click_moves_double_click_opens(
    monkeypatch: Any, tmp_path: Path
) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("# 示例", encoding="utf8")
    async with app.run_test() as pilot:
        panel = app.query_one("#files", Explorer)
        await pilot.press("alt+e")
        await pilot.pause()
        index = next(i for i, (p, _) in enumerate(panel.items) if p.name == "docs")
        panel.options.highlighted = None

        def click(chain: int) -> None:
            # 真实终端的点击事件带 option 元数据；pilot.click 不带，这里手动构造
            style = Style(meta={"option": index})
            event = events.Click(
                panel.options, 2, index, 0, 0, 1, False, False, False, style=style, chain=chain
            )
            panel.options.post_message(event)

        click(1)
        await pilot.pause()
        assert panel.options.highlighted == index and panel.folder == tmp_path.resolve()
        click(2)
        await pilot.pause()
        assert panel.folder == (tmp_path / "docs").resolve()
        # ← 返回上一层；到了工作区根目录再按 ← 不动，也不离开面板
        panel.options.focus()
        await pilot.press("left")
        await pilot.pause()
        assert panel.folder == tmp_path.resolve()
        await pilot.press("left", "backspace", "h")
        await pilot.pause()
        assert panel.folder == tmp_path.resolve() and panel.options.has_focus
        await pilot.press("escape")  # Esc 仍回到输入框
        assert not panel.has_focus_within


async def test_file_search_is_recursive(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    deep = tmp_path / "src" / "pkg" / "inner"
    deep.mkdir(parents=True)
    (deep / "target_file.py").write_text("x = 1", encoding="utf8")
    (tmp_path / "src" / "other.py").write_text("y = 2", encoding="utf8")
    (tmp_path / ".gitignore").write_text("ignored/\n", encoding="utf8")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "target_skip.py").write_text("", encoding="utf8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    async with app.run_test() as pilot:
        panel = app.query_one("#files", Explorer)
        await pilot.press("alt+e")
        await pilot.pause()
        await pilot.press("slash")
        await pilot.pause()
        search = app.screen
        assert isinstance(search, FileSearch)
        found = await search._filter_folder("target")  # pyright: ignore[reportPrivateUsage]
        assert [path for path, _ in found] == [deep / "target_file.py"]  # 跨多层，且遵循 .gitignore
        # 空格 = 多个条件同时满足（逐层收窄），!词 = 排除
        found = await search._filter_folder("src py")  # pyright: ignore[reportPrivateUsage]
        assert {path for path, _ in found} == {deep / "target_file.py", tmp_path / "src/other.py"}
        found = await search._filter_folder("src py !inner")  # pyright: ignore[reportPrivateUsage]
        assert [path for path, _ in found] == [tmp_path / "src/other.py"]
        found = await search._filter_folder("pkg target")  # pyright: ignore[reportPrivateUsage]
        assert [path for path, _ in found] == [deep / "target_file.py"]
        assert await search._filter_folder("!x") != []  # pyright: ignore[reportPrivateUsage]
        found = await search._filter_folder("inner")  # pyright: ignore[reportPrivateUsage]
        assert found[0] == (deep, "目录")
        search.results = found
        search._open(0)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        assert panel.folder == deep and panel.mode == "list"


async def test_file_view_and_editor_stay_inside_panel(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    target = tmp_path / "demo.py"
    target.write_text("x = 1\n", encoding="utf8")
    async with app.run_test(size=(160, 42)) as pilot:
        await pilot.press("alt+s", "alt+e", "alt+g", "alt+a")
        await asyncio.sleep(0.15)
        await pilot.pause()
        panel = app.query_one("#files", Explorer)
        panel.options.focus()
        panel.options.highlighted = panel.items.index((target, False))
        await pilot.pause()
        original_size = panel.size
        await pilot.press("enter")
        await asyncio.sleep(0.1)
        await pilot.pause()
        assert panel.mode == "preview"
        assert panel.preview.kind == "code"
        assert not app.screen.is_modal
        assert panel.size == original_size
        for selector in ("#session-pane", "#chat", "#git", "#agents"):
            assert app.query_one(selector).display

        # v：挂起 TUI，调用外部编辑器（$VISUAL/$EDITOR，默认 vim）编辑文件
        calls: list[list[str]] = []

        def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
            calls.append(command)
            Path(command[-1]).write_text("x = 2\n", encoding="utf8")
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(explorer_module.subprocess, "run", fake_run)
        monkeypatch.setattr(explorer_module, "_editor_command", lambda: ["vim"])
        monkeypatch.setattr(app, "suspend", contextlib.nullcontext)
        await pilot.press("v")
        await asyncio.sleep(0.1)
        await pilot.pause()
        assert calls == [["vim", str(target.resolve())]]
        assert panel.mode == "preview" and "x = 2" in panel.preview.plain_text()
        await pilot.press("escape")
        await pilot.pause()
        assert panel.mode == "list" and panel.options.display
        assert app.query_one("#git").display and app.query_one("#agents").display


async def test_git_panel(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    path = tmp_path / "example.txt"
    path.write_text("old\n")
    subprocess.run(["git", "add", "example.txt"], cwd=tmp_path, check=True)
    path.write_text("new\n")
    async with app.run_test() as pilot:
        panel = app.query_one("#git", Explorer)
        await pilot.press("alt+e", "alt+g")
        await pilot.pause()
        assert panel.display and app.query_one("#files").display
        panel.options.highlighted = panel.items.index((path, False))
        await pilot.press("enter")
        await pilot.pause()
        assert panel.mode == "preview" and "+new" in panel.preview.plain_text()
        await pilot.press("escape", "s")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert panel.mode == "preview" and "+old" in panel.preview.plain_text()
        await pilot.press("escape")
        await pilot.click("#git-toggle")
        assert not panel.display and app.query_one("#files").display


async def test_git_panel_branch_and_history(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("one\n")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-qm", "first commit"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("two\n")
    subprocess.run([*git, "commit", "-qam", "second commit"], cwd=tmp_path, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "--short=7", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    async with app.run_test() as pilot:
        panel = app.query_one("#git", Explorer)
        await pilot.press("alt+g")
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert f"main@{head}" in str(panel.border_title)
        await pilot.press("L")
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert panel.history and "提交历史（业务分支）" in str(panel.border_title)
        assert next(sha for sha in panel.commits if sha) == head
        await pilot.press("f")
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert panel.history_scope == "head" and "当前分支" in str(panel.border_title)
        await pilot.press("f")
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert panel.history_scope == "all" and "全部（含快照）" in str(panel.border_title)
        await pilot.press("f")
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert panel.history_scope == "clean"
        await pilot.press("enter")
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert panel.mode == "preview" and panel.view_commit == head
        text = panel.preview.plain_text()
        assert "second commit" in text and "+two" in text
        await pilot.press("escape")
        await pilot.pause()
        assert panel.mode == "list" and panel.history
        await pilot.press("escape")
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert not panel.history and "未暂存" in str(panel.border_title)


def test_parse_branch_and_log() -> None:
    from xsgent.tui.explorer import _parse_branch, _parse_log

    raw = (
        b"# branch.oid bade6b1efec66b977fedab37b63f1fac5e9e06b4\0"
        b"# branch.head master\0# branch.upstream origin/master\0# branch.ab +2 -1\0"
    )
    assert _parse_branch(raw) == "master@bade6b1 ↑2↓1"
    assert _parse_branch(b"# branch.oid (initial)\0# branch.head main\0") == "main@无提交"
    assert _parse_branch(b"# branch.oid abcdef0123\0# branch.head (detached)\0") == (
        "(detached)@abcdef0"
    )
    rows = _parse_log(b"* \x1fabc1234\x1fHEAD -> main\x1fmsg\n|\\  \n")
    assert rows == [("* ", "abc1234", "HEAD -> main", "msg"), ("|\\  ", None, "", "")]


async def test_session_controls_new_archive_restore_sort_and_workspace(
    monkeypatch: Any, tmp_path: Path
) -> None:
    root = tmp_path / "ws-a"
    other_root = tmp_path / "ws-b"
    root.mkdir()
    other_root.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    store = SessionStore()
    first = store.create(root)
    other = store.create(other_root)
    app = XsgentApp(
        settings=_settings(),
        root=root,
        store=store,
        session=first,
        provider=None,
    )

    async def wait_for(predicate: Callable[[], bool]) -> None:
        for _ in range(150):
            await pilot.pause(0.02)
            if predicate():
                return
        raise AssertionError("等待会话面板更新超时")

    async with app.run_test(size=(150, 42)) as pilot:
        await pilot.press("alt+s")
        await asyncio.sleep(0.1)
        await pilot.pause()
        listing = app.query_one("#sessions", OptionList)
        old_id = app.session.id
        await pilot.click("#new-session")
        await wait_for(lambda: app.session.id != old_id)
        new_id = app.session.id
        await wait_for(lambda: any(opt.id == new_id for opt in listing.options if opt.id))
        listing.highlighted = listing.get_option_index(new_id)
        await pilot.click("#archive-action")
        await wait_for(lambda: store.load(new_id).archived)
        await wait_for(
            lambda: all(
                listing.get_option_at_index(index).id != new_id
                for index in range(listing.option_count)
            )
        )
        await pilot.click("#archive-view")
        await wait_for(lambda: app._show_archived)  # pyright: ignore[reportPrivateUsage]
        await wait_for(lambda: any(opt.id == new_id for opt in listing.options if opt.id))
        assert _plain(app.query_one("#archive-view", Static)).split() == ["t", "看活动"]
        listing.highlighted = listing.get_option_index(new_id)
        await pilot.click("#archive-action")
        await wait_for(lambda: not store.load(new_id).archived)
        await wait_for(
            lambda: all(
                listing.get_option_at_index(index).id != new_id
                for index in range(listing.option_count)
            )
        )
        await pilot.click("#archive-view")
        await wait_for(lambda: not app._show_archived)  # pyright: ignore[reportPrivateUsage]
        # 默认按工作区分组：点一次切到按时间，再点切回按工作区
        assert app._session_sort == "workspace"  # pyright: ignore[reportPrivateUsage]
        assert _plain(app.query_one("#session-sort", Static)).split() == ["o", "按工作区"]
        await pilot.click("#session-sort")
        await wait_for(lambda: app._session_sort == "time")  # pyright: ignore[reportPrivateUsage]
        assert _plain(app.query_one("#session-sort", Static)).split() == ["o", "按时间"]
        await pilot.click("#session-sort")
        await wait_for(lambda: app._session_sort == "workspace")  # pyright: ignore[reportPrivateUsage]
        assert _plain(app.query_one("#session-sort", Static)).split() == ["o", "按工作区"]
        first_header = listing.get_option_at_index(0).id or ""
        assert first_header.startswith(WORKSPACE_OPTION_PREFIX)
        first_cwd = first_header.removeprefix(WORKSPACE_OPTION_PREFIX)
        size = listing.option_count
        # 工作区标题：左键折叠、右键展开
        await pilot.click("#sessions", offset=(2, 0))
        await wait_for(lambda: listing.option_count < size)
        assert first_cwd in app._collapsed_workspaces  # pyright: ignore[reportPrivateUsage]
        assert "▸" in str(listing.get_option_at_index(0).prompt)
        assert load_collapsed_workspaces() == {first_cwd}  # 重启后仍保持折叠
        await pilot.click("#sessions", offset=(2, 0), button=3)
        await wait_for(lambda: listing.option_count == size)
        assert load_collapsed_workspaces() == set()
        # 键盘：← 折叠、→ 展开当前高亮所在的工作区
        listing.focus()
        listing.highlighted = 1
        await pilot.press("left")
        await wait_for(lambda: listing.option_count < size)
        assert listing.highlighted == 0
        await pilot.press("right")
        await wait_for(lambda: listing.option_count == size)
        listing.highlighted = listing.get_option_index(other.id)
        await pilot.press("enter")
        await wait_for(lambda: app.session.id == other.id)
        assert app._root == other_root.resolve()  # pyright: ignore[reportPrivateUsage]
        assert app.query_one("#files", Explorer).root == other_root.resolve()


def test_workspace_order_helpers_preserve_hidden_items(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """工作区顺序工具应去重持久化、未记录项按名称排在后面，并保留不可见项原槽位。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    assert load_workspace_order() == []
    assert order_workspaces(["c", "a", "b"], []) == ["a", "b", "c"]
    save_workspace_order(["b", "a", "b", ""])
    assert load_workspace_order() == ["b", "a"]
    assert order_workspaces(["c", "a", "b"], ["b", "a"]) == ["b", "a", "c"]
    # b 不在当前可见列表中，重排 [a, c] 时 b 仍留在原槽位
    assert merge_workspace_order(["a", "b", "c"], ["c", "a"]) == ["c", "b", "a"]
    assert move_workspace_order(["a", "b", "c"], ["a", "c"], "c", -1) == ["c", "b", "a"]
    assert move_workspace_order(["a", "b", "c"], ["a", "c"], "a", -1) is None
    assert move_workspace_order(["a", "b", "c"], ["a", "c"], "c", 1) is None
    assert move_workspace_order(["a", "b", "c"], ["a", "c"], "missing", 1) is None


async def test_tui_workspace_reorder_persists_and_follows_highlight(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """TUI 按工作区分组时可用 K/J、Shift+↑/↓ 和按钮上移/下移项目，并记住顺序。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_c = tmp_path / "ws-c"
    for folder in (ws_a, ws_b, ws_c):
        folder.mkdir()
    store = SessionStore()
    s_a = store.create(ws_a)
    store.create(ws_b)
    s_c = store.create(ws_c)
    # 即使 ws-c 会话更新时间最新，按工作区排序也不跳到最前面
    s_c.append_message({"role": "user", "content": "最新任务"})
    key_a, key_b, key_c = str(ws_a.resolve()), str(ws_b.resolve()), str(ws_c.resolve())

    def headers(listing: OptionList) -> list[str]:
        return [
            (opt.id or "").removeprefix(WORKSPACE_OPTION_PREFIX)
            for opt in listing.options
            if (opt.id or "").startswith(WORKSPACE_OPTION_PREFIX)
        ]

    async def wait_for(pilot: Any, predicate: Callable[[], bool]) -> None:
        for _ in range(150):
            await pilot.pause(0.02)
            if predicate():
                return
        raise AssertionError("等待工作区重排更新超时")

    app = XsgentApp(settings=_settings(), root=ws_a, store=store, session=s_a, provider=None)
    async with app.run_test(size=(150, 42)) as pilot:
        await pilot.press("alt+s")
        listing = app.query_one("#sessions", OptionList)
        await wait_for(pilot, lambda: headers(listing) == [key_a, key_b, key_c])
        assert app.query_one("#workspace-move-row").display is True
        listing.focus()
        # 光标停在 ws-c 的标题上，按 K 上移一次，再按 shift+up 上移到首位
        listing.highlighted = listing.get_option_index(f"{WORKSPACE_OPTION_PREFIX}{key_c}")
        await pilot.press("K")
        await wait_for(pilot, lambda: headers(listing) == [key_a, key_c, key_b])
        assert listing.get_option_at_index(listing.highlighted or 0).id == (
            f"{WORKSPACE_OPTION_PREFIX}{key_c}"
        )
        await pilot.press("shift+up")
        await wait_for(pilot, lambda: headers(listing) == [key_c, key_a, key_b])
        assert load_workspace_order() == [key_c, key_a, key_b]
        # 通过按钮下移回中间
        await pilot.click("#workspace-down")
        await wait_for(pilot, lambda: headers(listing) == [key_a, key_c, key_b])
        assert load_workspace_order() == [key_a, key_c, key_b]
        # 切到按时间模式时隐藏移动行
        await pilot.click("#session-sort")
        await wait_for(pilot, lambda: not app.query_one("#workspace-move-row").display)
        # 切回按工作区仍然保持保存的顺序
        await pilot.click("#session-sort")
        await wait_for(pilot, lambda: headers(listing) == [key_a, key_c, key_b])

    # 重启应用后仍记住之前的项目顺序
    app2 = XsgentApp(settings=_settings(), root=ws_a, store=store, session=s_a, provider=None)
    async with app2.run_test(size=(150, 42)) as pilot:
        await pilot.press("alt+s")
        listing2 = app2.query_one("#sessions", OptionList)
        await wait_for(pilot, lambda: headers(listing2) == [key_a, key_c, key_b])


async def test_independent_panels_and_sessions(monkeypatch: Any, tmp_path: Path) -> None:
    app, first = _make_app(monkeypatch, tmp_path)
    other = SessionStore().create(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.press("x", "alt+e", "alt+g", "alt+a", "alt+s")
        await pilot.pause()
        listing = app.query_one("#sessions", OptionList)
        chat = app.query_one("#chat")
        assert listing.region.right <= chat.region.x
        assert chat.query_one(PromptInput) and chat.query_one("#transcript")
        for name in ("files", "git", "agents"):
            pane = app.query_one(f"#{name}")
            assert pane.display and pane.region.x >= chat.region.right and pane.size.height > 0
        for target in (other, first):
            listing.focus()
            listing.highlighted = listing.get_option_index(target.id)
            await pilot.press("enter")
            await pilot.pause()
            assert app.session.id == target.id
            assert app.query_one(PromptInput).value == ("x" if target is first else "")
        await pilot.press("alt+g", "alt+g", "alt+s", "alt+s")
        assert not app.query_one("#session-pane").display and not app.query_one("#git").display
        assert app.query_one("#files").display and app.query_one("#agents").display


async def test_panel_order_chat_toggle_and_bottom_info(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(150, 42)) as pilot:
        await pilot.pause()
        toggles = list(app.query(".panel-toggle"))
        assert [widget.id for widget in toggles] == [
            "sessions-toggle",
            "chat-toggle",
            "files-toggle",
            "git-toggle",
            "agents-toggle",
            "settings",
            "terminal-toggle",
        ]
        labels = ["".join(_plain(cast(Static, widget)).split()) for widget in toggles]
        assert labels == [
            "S会话",
            "I对话",
            "E目录",
            "GGit",
            "A子代理",
            "P设置",
            "J终端",
        ]
        chat = app.query_one("#chat")
        assert chat.display and chat.border_title == "Alt+I 对话"
        assert app.query_one("#chat-toggle").has_class("active")
        assert app.query_one(PromptInput).has_focus

        await pilot.press("alt+s", "alt+e", "alt+g", "alt+a")
        await pilot.pause()
        session = app.query_one("#session-pane")
        right = app.query_one("#right")
        files = app.query_one("#files")
        git = app.query_one("#git")
        agents = app.query_one("#agents")
        assert session.region.right <= chat.region.x < chat.region.right <= right.region.x
        assert files.region.y < git.region.y < agents.region.y
        assert app.query_one("#topbar").children
        assert all(child.id != "status" for child in app.query_one("#topbar").children)
        main = app.query_one("#main")
        status = cast(Static, app.query_one("#status"))
        hint = cast(Static, app.query_one("#hint"))
        assert status.region.y >= main.region.bottom
        assert hint.region.y >= status.region.bottom
        assert "新会话" in _plain(status)
        assert "/model 切换模型" in _plain(hint)
        topbar_rgb = app.query_one("#topbar").styles.background.rgb
        assert max(topbar_rgb) - min(topbar_rgb) <= 4
        assert app.query_one("#status").styles.background.rgb == (0, 0, 0)

        await pilot.press("alt+i")
        await pilot.pause()
        assert chat.display and app.query_one(PromptInput).has_focus
        assert app.query_one("#chat-toggle").has_class("active")
        await pilot.press("alt+i")
        await pilot.pause()
        assert not chat.display
        assert not app.query_one("#chat-toggle").has_class("active")
        assert right.display
        await pilot.press("alt+i")
        await pilot.pause()
        assert chat.display and app.query_one("#chat-toggle").has_class("active")
        assert app.query_one(PromptInput).has_focus


async def test_function_key_first_focuses_then_toggles(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        chat = app.query_one("#chat")
        assert chat.display and app.query_one(PromptInput).has_focus
        await pilot.press("alt+i")
        await pilot.pause()
        assert chat.display and app.query_one(PromptInput).has_focus
        await pilot.press("alt+i")
        await pilot.pause()
        assert not chat.display
        await pilot.press("alt+i")
        await pilot.pause()
        assert chat.display and app.query_one(PromptInput).has_focus
        await pilot.press("alt+i")
        await pilot.pause()
        assert not chat.display

        # 左侧会话栏默认展开（类比反重力）：先按 alt+s 聚焦，再按收起，再按展开
        sessions = app.query_one("#session-pane")
        assert sessions.display
        await pilot.press("alt+s")
        await pilot.pause()
        assert sessions.display and sessions.has_focus_within
        await pilot.press("alt+s")
        await pilot.pause()
        assert not sessions.display

        targets = [
            ("alt+s", "#session-pane"),
            ("alt+e", "#files"),
            ("alt+g", "#git"),
            ("alt+a", "#agents"),
        ]
        for key, selector in targets:
            panel = app.query_one(selector)
            assert not panel.display
            await pilot.press(key)
            await pilot.pause()
            assert panel.display
            assert panel.has_focus or panel.has_focus_within
            await pilot.press(key)
            await pilot.pause()
            assert not panel.display
            await pilot.press(key)
            await pilot.pause()
            assert panel.display and (panel.has_focus or panel.has_focus_within)


async def test_right_sidebar_expand_and_collapse(monkeypatch: Any, tmp_path: Path) -> None:
    """右侧栏支持一键展开/收起并恢复上次打开的工具面板。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(150, 42)) as pilot:
        await pilot.pause()
        assert app.query_one("#session-pane").display
        assert not app.query_one("#right").display
        await pilot.click("#right-toggle")
        await pilot.pause()
        assert app.query_one("#right").display
        assert app.query_one("#files").display
        await pilot.click("#rtab-git")
        await pilot.pause()
        assert app.query_one("#git").display
        await pilot.click("#right-collapse")
        await pilot.pause()
        assert not app.query_one("#right").display
        await pilot.click("#right-toggle")
        await pilot.pause()
        assert app.query_one("#right").display
        assert app.query_one("#git").display


async def test_clicking_panels_and_topbar_focuses_then_toggles(
    monkeypatch: Any, tmp_path: Path
) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(150, 42)) as pilot:
        await pilot.press("alt+s", "alt+e", "alt+g", "alt+a")
        await asyncio.sleep(0.1)
        await pilot.pause()
        targets = [
            ("#session-pane", "sessions"),
            ("#chat", "chat"),
            ("#files", "files"),
            ("#git", "git"),
            ("#agents", "agents"),
        ]
        for selector, view in targets:
            await pilot.click(selector, offset=(2, 0))
            await pilot.pause()
            panel = app.query_one(selector)
            assert panel.has_focus or panel.has_focus_within
            assert app._armed_panel == view  # pyright: ignore[reportPrivateUsage]

        await pilot.click("#files-toggle")
        await pilot.pause()
        assert app.query_one("#files").display
        await pilot.click("#files-toggle")
        await pilot.pause()
        assert not app.query_one("#files").display
        await pilot.click("#files-toggle")
        await pilot.pause()
        files = app.query_one("#files")
        assert files.display and files.has_focus_within


async def test_resize_handle_keeps_right_panels_docked(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.press("alt+s", "alt+e", "alt+g", "alt+a")
        await pilot.pause()
        main = app.query_one("#main")
        session = app.query_one("#session-pane")
        chat = app.query_one("#chat")
        right = app.query_one("#right")
        right_handle = app.query_one("#handle-right", ResizeHandle)
        left_handle = app.query_one("#handle-left", ResizeHandle)

        right_handle.resize_to(100)
        await pilot.pause()
        assert right.region.right == main.region.right
        assert chat.region.right + 1 == right.region.x
        assert right.region.width == main.region.right - 101
        assert chat.size.width >= 24

        left_handle.resize_to(40)
        await pilot.pause()
        assert session.region.width == 40
        assert right.region.right == main.region.right
        assert chat.region.right + 1 == right.region.x

        right_handle.resize_to(main.region.right - 1)
        await pilot.pause()
        assert right.region.width >= 18
        assert right.region.right == main.region.right

        await pilot.press("alt+i")
        await pilot.pause()
        assert app.query_one("#right").region.right == main.region.right
        await pilot.press("alt+i")
        await pilot.pause()
        assert app.query_one("#right").region.right == main.region.right


def test_dark_theme_is_brighter_and_readable() -> None:
    theme = XSGENT_DARK_THEME
    background = theme.background
    surface = theme.surface
    panel = theme.panel
    boost = theme.boost
    foreground = theme.foreground
    assert background and surface and panel and boost and foreground

    def brightness(value: str) -> float:
        red, green, blue = (int(value[index : index + 2], 16) for index in (1, 3, 5))
        return (0.2126 * red + 0.7152 * green + 0.0722 * blue) / 255

    def channels(value: str) -> tuple[int, int, int]:
        red, green, blue = (int(value[index : index + 2], 16) for index in (1, 3, 5))
        return red, green, blue

    assert background == "#000000"
    assert max(channels(surface)) - min(channels(surface)) <= 4
    assert max(channels(boost)) - min(channels(boost)) <= 8
    assert max(channels(panel)) - min(channels(panel)) >= 20
    assert brightness(panel) >= 0.19
    assert brightness(surface) > brightness(background)
    assert brightness(foreground) - brightness(panel) >= 0.6


def test_every_theme_is_readable_and_dark_ones_are_black() -> None:
    """每套配色的文字色对底色都达到 WCAG AA（4.5:1）；深色一律纯黑底。"""

    def luminance(value: str) -> float:
        parts = [channel / 255 for channel in Color.parse(value).rgb]
        red, green, blue = (
            part / 12.92 if part <= 0.04045 else ((part + 0.055) / 1.055) ** 2.4 for part in parts
        )
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    def ratio(one: str, two: str) -> float:
        low, high = sorted((luminance(one), luminance(two)))
        return (high + 0.05) / (low + 0.05)

    assert len({theme.name for theme in THEMES}) == len(THEMES) >= 15
    for theme in THEMES:
        background = theme.background
        assert background is not None
        if theme.dark:
            assert background == "#000000", theme.name
        for role in ("foreground", "primary", "secondary", "accent", "success", "warning", "error"):
            value = getattr(theme, role)
            assert ratio(value, background) >= 4.5, (theme.name, role, ratio(value, background))


def test_theme_palette_maps_colors_by_role() -> None:
    """写死的默认配色按角色换成当前主题的颜色；别的颜色（代码高亮等）保持原样。"""
    dracula = next(theme for theme in THEMES if theme.name == "dracula")
    segments = [
        Segment("ok", Style.parse("bold #3fb950")),
        Segment("code", Style.parse("#123456")),
        Segment("plain"),
    ]
    mapped = ThemePalette(dracula).apply(segments, Color.parse("#000000"))
    assert mapped[0].style == Style.parse("bold #50fa7b")
    assert mapped[1:] == segments[1:]


async def test_theme_picker_previews_restores_and_remembers(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """配色选择：移动即预览，Esc 还原且不保存，Enter 选定并在下次启动沿用。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        await pilot.press("alt+t")
        await pilot.pause()
        assert isinstance(app.screen, ThemeScreen)
        assert app.screen.styles.background.a == 0  # 底下的界面可见，才谈得上预览
        await pilot.press("down", "down")
        await pilot.pause()
        assert app.theme == THEMES[2].name
        await pilot.press("escape")
        await pilot.pause()
        assert app.theme == "xsgent-dark" and load_theme() in (None, "xsgent-dark")

        await pilot.click("#theme-button")
        await pilot.pause()
        await pilot.press("down", "down", "down", "enter")
        await pilot.pause()
        assert app.theme == THEMES[3].name == load_theme()
    again, _ = _make_app(monkeypatch, tmp_path)
    assert again.theme == THEMES[3].name


async def test_escape_f_shows_letter_hints(monkeypatch: Any, tmp_path: Path) -> None:
    """Esc 离开输入框，f 贴字母：面板用 Alt 键位的字母，列表项也能跳；i 回到输入框。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    (tmp_path / "hello.txt").write_text("hi", encoding="utf8")
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one(PromptInput)
        files = app.query_one("#files", Explorer)
        await pilot.press("f")
        assert prompt.value == "f"  # 在输入框里就是普通字符
        await pilot.press("escape", "f")
        await pilot.pause()
        assert isinstance(app.screen, HintScreen) and not prompt.has_focus
        assert {"s", "i", "e", "g", "a", "p", "j", "h", "t"} <= set(app.screen.labels)
        for _ in range(2):  # 已经打开的面板：跳过去，不会关掉
            if not isinstance(app.screen, HintScreen):
                await pilot.press("f")
                await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            assert files.display and files.has_focus_within
        await _until(pilot, lambda: files.options.option_count > 0)
        await pilot.press("f")
        await pilot.pause()
        screen = cast(HintScreen, app.screen)
        names = [str(option.prompt) for option in files.options.options]
        row = files.options.region.y + names.index("hello.txt")
        label = next(
            k
            for k, i in screen.labels.items()
            if screen._targets[i].at.y == row  # pyright: ignore[reportPrivateUsage]
            and screen._targets[i].at.x >= files.options.region.x  # pyright: ignore[reportPrivateUsage]
        )
        await pilot.press(*label)
        await _until(pilot, lambda: files.mode == "preview")
        await pilot.press("f")
        await pilot.pause()
        await pilot.press("escape")  # 取消，不触发任何东西
        await pilot.pause()
        assert not isinstance(app.screen, HintScreen) and files.mode == "preview"
        await pilot.press("i")
        assert prompt.has_focus and prompt.value == "f"
        await pilot.press("escape", "alt+i")
        assert app.query_one("#chat").display and prompt.has_focus


async def test_escape_f_works_from_any_panel_and_when_typed_fast(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """目录面板里 Esc 会回到输入框，紧接的 f 仍贴标签；连得太快变成 Ctrl+→ 也认。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one(PromptInput)
        for keys in (("alt+e", "escape", "f"), ("alt+s", "escape", "f"), ("alt+i", "ctrl+right")):
            await pilot.press(*keys)
            await pilot.pause()
            assert isinstance(app.screen, HintScreen), keys
            assert prompt.value == ""
            await pilot.press("escape")
            await pilot.pause()
        await pilot.press("i")
        prompt.value = "one two"
        prompt.cursor_position = 0
        await pilot.press("ctrl+right")  # 后面还有字：照常按词移动
        await pilot.pause()
        assert not isinstance(app.screen, HintScreen) and prompt.cursor_position > 0
        await pilot.press("f")
        assert "f" in prompt.value


def test_hint_labels_are_prefix_free() -> None:
    """标签互不为前缀；目标多时改用两个字母，固定字母保留。"""
    assert hint_labels(["s", None, "s"])[0] == "s"
    labels = hint_labels(["s", "e", *[None] * 200])
    assert labels[:2] == ["s", "e"] and len(set(labels)) == len(labels) and all(labels)
    assert not any(a != b and b.startswith(a) for a in labels for b in labels)


async def test_topbar_popups_close_on_second_click(monkeypatch: Any, tmp_path: Path) -> None:
    """配色与帮助按钮：点一下展开，再点一下（或点弹窗外面）收起；点弹窗里面不关。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        for selector, screen in (("#theme-button", ThemeScreen), ("#help-button", HelpScreen)):
            region = app.query_one(selector).region
            for _ in range(2):
                await pilot.click(selector)
                await pilot.pause()
                assert isinstance(app.screen, screen)
                await pilot.click(offset=region.offset)  # 弹窗盖在按钮上面，按坐标点
                await pilot.pause()
                assert not isinstance(app.screen, screen)
        await pilot.click("#help-button")
        await pilot.pause()
        await pilot.click("#help-card")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)


async def test_file_panel_zmodem_transfer_buttons(monkeypatch: Any, tmp_path: Path) -> None:
    """目录面板的上传 / 下载走带看门狗的 ZMODEM 传输；目录先打成 zip，“..” 没有可下的。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    (tmp_path / "a.txt").write_text("hello", encoding="utf8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# guide\n", encoding="utf8")
    calls: list[tuple[str, str, Any]] = []

    def fake_send(path: Path, **_: Any) -> TransferResult:
        names = None
        if path.suffix == ".zip":  # 临时压缩包发完就删：趁还在记下里面有什么
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
        calls.append(("send", path.name, names if names is not None else path.parent))
        return TransferResult(True, "下载完成")

    def fake_receive(folder: Path, **_: Any) -> TransferResult:
        calls.append(("receive", folder.name, folder))
        return TransferResult(False, "终端在 20 秒内没有响应 ZMODEM", "no-reply")

    monkeypatch.setattr(zmodem, "send", fake_send)
    monkeypatch.setattr(zmodem, "receive", fake_receive)
    monkeypatch.setattr(app, "suspend", contextlib.nullcontext)
    notices: list[str] = []
    async with app.run_test() as pilot:
        await pilot.press("alt+e")
        await pilot.pause()
        panel = app.query_one("#files", Explorer)
        monkeypatch.setattr(panel, "notify", lambda text, **_: notices.append(text))
        bar = app.query_one("#transfer-bar")

        def select(name: str) -> None:
            panel.options.highlighted = next(
                index for index, (path, _) in enumerate(panel.items) if path.name == name
            )

        select("a.txt")
        await pilot.pause()
        assert bar.display
        await pilot.click("#download-button")
        await pilot.pause()
        assert calls[-1] == ("send", "a.txt", tmp_path)
        await pilot.click("#upload-button")
        await pilot.pause()
        assert calls[-1] == ("receive", tmp_path.name, tmp_path)
        assert notices[-2:] == ["下载完成", "终端在 20 秒内没有响应 ZMODEM"]

        select("docs")
        await pilot.pause()
        assert bar.display
        await pilot.click("#download-button")
        await pilot.pause()
        assert calls[-1] == ("send", "docs.zip", ["docs/guide.md"])

        panel._navigate(tmp_path / "docs")
        await pilot.pause()
        panel.options.highlighted = 0  # “..”
        await pilot.pause()
        assert not bar.display


async def test_download_command_lists_mentions_and_sends(monkeypatch: Any, tmp_path: Path) -> None:
    """/download：不带参数列出对话里提到的文件；带序号或路径时让出终端并用 sz 发送。"""
    app, session = _make_app(monkeypatch, tmp_path)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "report.txt").write_text("report", encoding="utf8")
    session.append_message({"role": "user", "content": "写个报告"})
    session.append_message(
        {"role": "assistant", "content": "报告在 `out/report.txt`，另见 `nope.txt`"}
    )
    sent: list[Path] = []
    monkeypatch.setattr(
        zmodem, "send", lambda path, **_: sent.append(path) or TransferResult(True, "下载完成")
    )
    monkeypatch.setattr(app, "suspend", contextlib.nullcontext)
    async with app.run_test() as pilot:
        prompt = app.query_one("#prompt", PromptInput)
        for text in ("/download", "/download 1", "/download nope.txt", "/download 9"):
            prompt.value = text
            await pilot.press("enter")
            await pilot.pause()
        log = "\n".join(_plain(widget) for widget in app.query(SystemLine))
        assert "1. out/report.txt（6 B）" in log and "nope.txt（" not in log
        assert sent == [tmp_path / "out" / "report.txt"]
        assert "下载完成：out/report.txt" in log
        assert "无法下载：工作区里没有这个文件或目录：nope.txt" in log
        assert "没有第 9 项" in log


async def test_rename_session(monkeypatch: Any, tmp_path: Path) -> None:
    app, first = _make_app(monkeypatch, tmp_path)
    other = SessionStore().create(tmp_path)
    async with app.run_test(size=(110, 35)) as pilot:
        await pilot.press("alt+s")
        await pilot.pause()
        listing = app.query_one("#sessions", OptionList)
        listing.highlighted = listing.get_option_index(other.id)
        await pilot.press("r")
        assert isinstance(app.screen, RenameScreen)
        app.screen.query_one(Input).value = "另一个任务"
        await pilot.press("enter")
        assert SessionStore().load(other.id).title == "另一个任务"
        assert app.session.id == first.id
        await pilot.click("#rename")
        await pilot.press("escape", "alt+s")
        prompt = app.query_one(PromptInput)
        prompt.focus()
        prompt.value = "/session rename 排查 RTSP 卡顿"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        assert SessionStore().load(first.id).title == "排查 RTSP 卡顿"
        assert "排查 RTSP 卡顿" in _plain(app.query_one("#status", Static))


async def test_workspace_reopen(monkeypatch: Any, tmp_path: Path) -> None:
    app, session = _make_app(monkeypatch, tmp_path)
    (tmp_path / "docs").mkdir()
    async with app.run_test() as pilot:
        await pilot.press("x", "alt+e", "enter", "alt+g", "s", "alt+s")
        await pilot.pause()
    state = WorkspaceState.load(tmp_path)
    assert set(state.panels) == {"sessions", "files", "git"}
    store = SessionStore()
    store.create(tmp_path)
    restored = last_session(store, tmp_path)
    assert restored is not None and restored.id == session.id
    reopened = XsgentApp(
        settings=_settings(), root=tmp_path, store=store, session=restored, resumed=True
    )
    async with reopened.run_test() as pilot:
        await pilot.pause()
        assert reopened.query_one("#session-pane").display
        assert reopened.query_one("#files", Explorer).folder == tmp_path / "docs"
        assert reopened.query_one("#git", Explorer).staged
        assert reopened.query_one(PromptInput).value == "x"


async def test_settings_panel(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.click("#settings")
        assert isinstance(app.screen, SettingsScreen)
        assert app.screen.styles.background.is_transparent
        app.screen.query_one("#model", Input).value = "custom-model"
        app.screen.query_one("#base-url", Input).value = "file:///tmp"
        await pilot.press("ctrl+s")
        assert isinstance(app.screen, SettingsScreen)
        assert load_tui_settings(_settings()) == _settings()
        app.screen.query_one("#base-url", Input).value = "https://gateway.test/v1"
        app.screen.query_one("#proxy", Input).value = "http://127.0.0.1:7890"
        await pilot.press("ctrl+s")
        saved = load_tui_settings(_settings())
        assert saved.model == "custom-model" and saved.base_url == "https://gateway.test/v1"
        assert saved.proxy == "http://127.0.0.1:7890"
        assert "custom-model" in _plain(app.query_one("#status", Static))
        assert "test-key" not in (tmp_path / "xsgent-home/tui-settings.json").read_text()
        await pilot.press("alt+p")
        await pilot.click("#reset")
        await pilot.click("#save")
        assert load_tui_settings(_settings()) == _settings()


async def test_floating_dialogs_keep_workspace_visible(monkeypatch: Any, tmp_path: Path) -> None:
    app, _ = _make_app(monkeypatch, tmp_path)
    (tmp_path / "demo.py").write_text("print(1)", encoding="utf8")
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+e")
        await pilot.pause()
        await pilot.press("slash")
        await pilot.pause()
        search = app.screen
        assert isinstance(search, FileSearch)
        assert search.styles.background.is_transparent
        rendered = _render_screen(app)
        assert "递归搜索当前目录" in rendered
        assert "E 目录" in rendered and "对话" in rendered
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("alt+s")
        await pilot.pause()
        listing = app.query_one("#sessions", OptionList)
        listing.focus()
        await pilot.press("r")
        await pilot.pause()
        rename = app.screen
        assert isinstance(rename, RenameScreen)
        assert rename.styles.background.is_transparent
        rendered = _render_screen(app)
        assert "重命名会话" in rendered
        assert "E 目录" in rendered and "对话" in rendered


def _render_screen(app: XsgentApp) -> str:
    width, height = app.size
    render = app.screen._compositor.render_update(  # pyright: ignore[reportPrivateUsage]
        full=True, screen_stack=app._background_screens
    )
    console = Console(width=width, height=height, force_terminal=False, color_system=None)
    with console.capture() as capture:
        console.print(render)
    return capture.get()


def _plain(widget: Static) -> str:
    """把 Static 的渲染内容（Text / Group / Panel / Syntax）转成纯文本。"""
    console = Console(width=120, force_terminal=False, color_system=None)
    with console.capture() as capture:
        console.print(cast(Any, widget.content))
    return capture.get()


async def _wait_idle(app: XsgentApp, pilot: Any, timeout: float = 5.0) -> None:
    """等当前回合结束（输入框重新可用）。"""
    for _ in range(int(timeout / 0.02)):
        await pilot.pause(0.02)
        if not app._busy:  # pyright: ignore[reportPrivateUsage]
            return
    raise AssertionError("TUI 回合在超时前没有结束")


async def _wait_for_screen(app: XsgentApp, pilot: Any, timeout: float = 5.0) -> ApprovalScreen:
    """等审批弹窗出现。"""
    for _ in range(int(timeout / 0.02)):
        await pilot.pause(0.02)
        if isinstance(app.screen, ApprovalScreen):
            return cast(ApprovalScreen, app.screen)
    raise AssertionError("审批弹窗没有出现")


FakeTurn = Callable[..., Awaitable[None]]


def _approval_turn(outcomes: list[ApprovalOutcome]) -> FakeTurn:
    """假回合：发起一次拍升级审批，把结果记进 outcomes 并渲染工具结果。"""

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        assert responders is not None
        call = ToolCall(
            id="c1",
            name="write_file",
            arguments=json.dumps(
                {"path": "note.txt", "content": "new line\nadded line\n"},
                ensure_ascii=False,
            ),
        )
        # 真实的 Agent 在执行工具前先触发 on_tool_call
        renderer.tool_call(call)
        request = ApprovalRequest(
            request_id="apr_test",
            session_id=session.id,
            tool_name="write_file",
            call_id="c1",
            reason="需要写入工作区外的文件",
            display_reason="需要写入工作区外的文件",
            requested_mode=SandboxMode.DANGER_FULL_ACCESS,
        )
        outcome = await responders[0](request)
        outcomes.append(outcome)
        if outcome is ApprovalOutcome.ALLOWED_ONCE:
            renderer.tool_result(call, "已写入")
        else:
            renderer.tool_result(call, "错误：审批被拒绝")
        renderer.finish()

    return fake_turn


async def test_tui_streams_answer_and_usage(monkeypatch: Any, tmp_path: Path) -> None:
    """提交问题后，流式文本进入同一个助手消息块，用量脚注出现，输入框恢复可用。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        renderer.set_context(model=settings.model, permission=session.permission.describe())
        renderer.text("hello ")
        renderer.text("**world**")
        renderer.usage(TokenUsage(2, 3, 5), TokenUsage(2, 3, 5))
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "hi"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        users = list(app.query(UserMessage))
        assert len(users) == 1
        assert "hi" in _plain(users[0])

        assistants = list(app.query(AssistantMessage))
        assert len(assistants) == 1
        source = assistants[0].markdown.source
        assert "hello " in source
        assert "**world**" in source
        assert len(list(app.query(UsageFooter))) == 1

        assert not prompt.disabled
        assert prompt.has_focus


async def test_tui_renders_tool_call_and_result(monkeypatch: Any, tmp_path: Path) -> None:
    """工具调用与结果各自成块，工具名和结果预览出现在对话区。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        call = ToolCall(id="c1", name="read_file", arguments='{"path": "a.txt"}')
        renderer.tool_call(call)
        renderer.tool_result(call, "line1\nline2\nline3\nline4")
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "看看文件"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        results = list(app.query(ToolResultBlock))
        assert len(results) == 1
        assert results[0].size.height == 1
        result_text = _plain(results[0])
        assert "read_file" in result_text
        assert "line1" in result_text
        assert "line2" not in result_text


async def test_approval_enter_rejects_by_default(monkeypatch: Any, tmp_path: Path) -> None:
    """审批弹窗默认焦点在「拒绝」：按 Enter 得到 rejected，面板展示参数与 diff 统计。"""
    (tmp_path / "note.txt").write_text("old line\n", encoding="utf-8")
    app, _session = _make_app(monkeypatch, tmp_path)
    outcomes: list[ApprovalOutcome] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _approval_turn(outcomes))

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "写文件"
        await pilot.press("enter")

        screen = await _wait_for_screen(app, pilot)
        body = _plain(screen.query_one("#approval-body", Static))
        assert "需要审批" in body
        assert "write_file" in body
        assert "danger-full-access" in body
        assert "调用参数" in body
        assert '"content"' in body
        assert "文件变更" in body
        assert "+2 行" in body
        assert "-1 行" in body
        assert "原 1 行 → 新 2 行" in body
        assert "+added line" in body
        assert screen.query_one("#reject", Button).has_focus

        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert outcomes == [ApprovalOutcome.REJECTED]
        results = list(app.query(ToolResultBlock))
        assert len(results) == 1
        assert "审批被拒绝" in _plain(results[0])


async def test_approval_y_allows_once(monkeypatch: Any, tmp_path: Path) -> None:
    """按 y 返回 allowed-once，工具结果走成功分支。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    outcomes: list[ApprovalOutcome] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _approval_turn(outcomes))

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "写文件"
        await pilot.press("enter")

        await _wait_for_screen(app, pilot)
        await pilot.press("y")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert outcomes == [ApprovalOutcome.ALLOWED_ONCE]
        results = list(app.query(ToolResultBlock))
        assert len(results) == 1
        # 改文件的调用默认展开增删（新文件按内容逐行显示为新增）
        shown = _plain(results[0])
        assert "+2 -0" in shown and "+new line" in shown


async def test_ctrl_c_cancels_running_turn(monkeypatch: Any, tmp_path: Path) -> None:
    """运行中按 Ctrl+C 取消当前回合，回到可输入状态并显示取消提示。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    started = asyncio.Event()

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        renderer.text("开始生成")
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "hi"
        await pilot.press("enter")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        await pilot.pause()

        await pilot.press("ctrl+c")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert not prompt.disabled
        lines = [_plain(widget) for widget in app.query(SystemLine)]
        assert any("已取消本轮" in line for line in lines)


async def test_slash_permission_updates_status(monkeypatch: Any, tmp_path: Path) -> None:
    """斜杠命令复用行模式实现：/permission read-only 切换权限并刷新状态栏。"""
    app, session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "/permission read-only"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert session.permission.sandbox is SandboxMode.READ_ONLY
        assert session.permission.describe() in _plain(app.query_one("#hint", Static))
        lines = [_plain(widget) for widget in app.query(SystemLine)]
        assert any("权限已切换为" in line for line in lines)


async def test_resumed_session_replays_recent_messages(monkeypatch: Any, tmp_path: Path) -> None:
    """恢复会话时把最近的用户/助手消息重放到对话区。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    store = SessionStore()
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "之前的问题"})
    session.append_message({"role": "assistant", "content": "之前的回答"})
    app = XsgentApp(
        settings=_settings(),
        root=tmp_path,
        store=store,
        session=session,
        resumed=True,
        provider=None,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()

        users = list(app.query(UserMessage))
        assert len(users) == 1
        assert "之前的问题" in _plain(users[0])
        assistants = list(app.query(AssistantMessage))
        assert len(assistants) == 1
        assert "之前的回答" in assistants[0].markdown.source


async def test_tui_diff_result_is_highlighted(monkeypatch: Any, tmp_path: Path) -> None:
    """展开 diff 结果后，+ 行绿色、- 行红色、@@ 青色。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    diff_text = "\n".join(
        [
            "diff --git a/app.py b/app.py",
            "index 1111111..2222222 100644",
            "--- a/app.py",
            "+++ b/app.py",
            "@@ -1,3 +1,3 @@",
            " def hello():",
            '-    return "old"',
            '+    return "new"',
            "",
        ]
    )

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        call = ToolCall(id="c1", name="run_command", arguments='{"command": "git diff"}')
        renderer.tool_call(call)
        renderer.tool_result(call, diff_text)
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "看看改动"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        block = next(iter(app.query(ToolResultBlock)))
        assert block.size.height == 1
        await pilot.click(block)
        assert isinstance(block.content, Group)
        content = block.content.renderables[1]
        assert isinstance(content, Text)
        rendered = _plain(block)
        assert '-    return "old"' in rendered
        assert '+    return "new"' in rendered
        assert "还有" not in rendered
        styles = {str(span.style) for span in content.spans}
        assert "#3fb950" in styles
        assert "#f85149" in styles
        assert "#6cb6ff" in styles


async def test_tui_read_file_result_is_syntax_highlighted(monkeypatch: Any, tmp_path: Path) -> None:
    """read_file 结果按后缀挑 lexer，用 rich Syntax 着色。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        call = ToolCall(id="c1", name="read_file", arguments='{"path": "demo.py"}')
        renderer.tool_call(call)
        renderer.tool_result(call, "def hello():\n    return 42\n")
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "读一下 demo.py"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        block = next(iter(app.query(ToolResultBlock)))
        assert block.size.height == 1
        await pilot.click(block)
        content = block.content
        assert isinstance(content, Group)
        syntax_parts = [part for part in content.renderables if isinstance(part, Syntax)]
        assert len(syntax_parts) == 1
        assert "def hello" in syntax_parts[0].code
        assert "def hello" in _plain(block)


async def test_slash_goal_sets_goal_and_runs_turn(monkeypatch: Any, tmp_path: Path) -> None:
    """合并 /goal 后 TUI 也能设置目标，并立即把目标条件作为问题跑一轮。"""
    app, session = _make_app(monkeypatch, tmp_path)
    asked: list[str] = []

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        asked.append(question)

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "/goal 完成 TUI 与 /goal 的合并"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert session.goal is not None
        assert session.goal.objective == "完成 TUI 与 /goal 的合并"
        assert asked == ["完成 TUI 与 /goal 的合并"]


async def test_tui_status_bar_shows_version_label_and_idle_hint(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """TUI 顶部状态栏常驻版本、模型标签；空闲提示行给出快捷键。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="group/swam[1m]",
        model_picker=(
            ModelOption(
                model="group/swam[1m]",
                label="swarm · routing group",
                description="via magpie",
            ),
        ),
    )
    store = SessionStore()
    session = store.create(tmp_path)
    app = XsgentApp(
        settings=settings,
        root=tmp_path,
        store=store,
        session=session,
        provider=None,
    )

    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        status = _plain(app.query_one("#status", Static))
        assert f"xSgent v{__version__}" in status
        assert "swarm · routing group（group/swam[1m]）" in status
        hint = _plain(app.query_one("#hint", Static))
        assert "/model 切换模型" in hint
        assert "/help 命令" in hint


async def test_tui_tab_completes_command_and_enter_runs_it(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Tab 补全斜杠命令并保持焦点；随后 Enter 能提交执行该命令。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "/he"
        prompt.cursor_position = 3
        await pilot.pause()

        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/help "
        assert app.focused is prompt

        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert prompt.value == ""
        assert app.focused is prompt
        lines = [_plain(widget) for widget in app.query(SystemLine)]
        assert any("命令：" in line for line in lines)


async def test_tui_tab_cycles_commands_then_space_completes_arguments(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """只输入 / 时连按 Tab 依次切换命令；补空格后再按 Tab 改为补全参数。"""
    from xsgent.cli import SLASH_COMMANDS

    app, _session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "/"
        prompt.cursor_position = 1
        await pilot.pause()

        for expected in SLASH_COMMANDS[:3]:
            await pilot.press("tab")
            await pilot.pause()
            assert prompt.value == expected + " "

        prompt.value = "/permission"
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()
        await pilot.press("space")
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/permission read-only"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/permission workspace-write"


async def test_tui_tab_cycles_permission_argument_and_ignores_plain_text(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Tab 对参数候选循环；普通文本按 Tab 不移动焦点也不改内容。"""
    app, session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)

        prompt.value = "/permission "
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/permission read-only"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/permission workspace-write"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/permission danger-full-access"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/permission forget"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/permission read-only"
        assert app.focused is prompt

        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert session.permission.sandbox is SandboxMode.READ_ONLY

        prompt.value = "普通文本"
        prompt.cursor_position = len(prompt.value)
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "普通文本"
        assert app.focused is prompt


async def test_tui_tab_cycles_configured_model_candidates(monkeypatch: Any, tmp_path: Path) -> None:
    """Tab 对 /model 参数补全使用配置的选择器模型 id 并循环。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="m1",
        model_picker=(
            ModelOption(model="m1", label="模型一"),
            ModelOption(model="m2", label="模型二"),
        ),
    )
    store = SessionStore()
    session = store.create(tmp_path)
    app = XsgentApp(
        settings=settings,
        root=tmp_path,
        store=store,
        session=session,
        provider=None,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "/model "
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()

        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/model default"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/model m1"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/model m2"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/model default"
        assert app.focused is prompt


async def test_tui_double_ctrl_c_on_empty_prompt_exits(monkeypatch: Any, tmp_path: Path) -> None:
    """空闲空输入第一次 Ctrl+C 只提示确认，确认窗口内再按一次退出。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        assert prompt.value == ""

        await pilot.press("ctrl+c")
        await pilot.pause()
        assert app.is_running
        hint = _plain(app.query_one("#hint", Static))
        assert "再按一次 Ctrl+C 退出" in hint

        await pilot.press("ctrl+c")
        await pilot.pause()
        assert not app.is_running


async def test_tui_ctrl_c_clears_draft_before_arming_exit(monkeypatch: Any, tmp_path: Path) -> None:
    """空闲有草稿时 Ctrl+C 清空草稿，不提示退出也不退出。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "未发送的草稿"
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()

        await pilot.press("ctrl+c")
        await pilot.pause()
        assert prompt.value == ""
        assert app.is_running
        hint = _plain(app.query_one("#hint", Static))
        assert "再按一次 Ctrl+C 退出" not in hint
        assert "Ctrl+C 中断/连按退出" in hint


async def test_tui_ctrl_c_after_cancelling_turn_can_exit(monkeypatch: Any, tmp_path: Path) -> None:
    """运行中 Ctrl+C 取消回合；空闲空输入连按两次 Ctrl+C 可退出。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    started = asyncio.Event()

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        renderer.text("开始生成")
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "hi"
        await pilot.press("enter")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        await pilot.pause()

        await pilot.press("ctrl+c")
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert app.is_running

        await pilot.press("ctrl+c")
        await pilot.pause()
        assert app.is_running
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert not app.is_running


async def test_tui_mounts_welcome_banner_and_clear_resets_transcript(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """启动时展示圆角欢迎卡片；执行 /clear 后清空旧对话并更新为新会话欢迎卡。"""
    app, first_session = _make_app(monkeypatch, tmp_path)

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        renderer.text("第一轮回答")
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(104, 32)) as pilot:
        await pilot.pause()
        banners = list(app.query(WelcomeBanner))
        assert len(banners) == 1
        assert first_session.id in _plain(banners[0])

        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "你好"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert len(list(app.query(UserMessage))) == 1

        prompt.value = "/clear"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert app.session.id != first_session.id
        assert len(list(app.query(UserMessage))) == 0
        new_banners = list(app.query(WelcomeBanner))
        assert len(new_banners) == 1
        assert app.session.id in _plain(new_banners[0])


async def test_tui_slash_menu_appears_for_commands_and_arguments_and_hides(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """输入 / 与 /model 时弹出带说明的候选浮层，普通文本自动收起。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="m1",
        model_picker=(
            ModelOption(model="m1", label="主力模型", description="via magpie"),
            ModelOption(model="m2", label="快速模型", description="low latency"),
        ),
    )
    store = SessionStore()
    session = store.create(tmp_path)
    app = XsgentApp(
        settings=settings,
        root=tmp_path,
        store=store,
        session=session,
        provider=None,
    )

    async with app.run_test(size=(104, 32)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        menu = app.query_one(SlashMenu)
        assert not menu.display

        prompt.value = "/"
        prompt.cursor_position = 1
        await pilot.pause()
        assert menu.display
        menu_text = _plain(menu)
        assert "/model" in menu_text
        assert "查看或切换当前会话模型" in menu_text

        prompt.value = "/model "
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()
        assert menu.display
        arg_text = _plain(menu)
        assert "主力模型" in arg_text
        assert "via magpie" in arg_text

        prompt.value = "普通提问"
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()
        assert not menu.display


async def test_tui_shift_tab_cycles_safe_permissions(monkeypatch: Any, tmp_path: Path) -> None:
    """Shift+Tab 在 workspace-write 与 read-only 之间切换，不误切入 danger-full-access。"""
    app, session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(104, 30)) as pilot:
        await pilot.pause()
        assert session.permission.sandbox is SandboxMode.WORKSPACE_WRITE

        await pilot.press("shift+tab")
        await pilot.pause()
        assert session.permission.sandbox is SandboxMode.READ_ONLY
        assert "read-only" in _plain(app.query_one("#hint", Static))

        await pilot.press("shift+tab")
        await pilot.pause()
        assert session.permission.sandbox is SandboxMode.WORKSPACE_WRITE

        session.set_permission("danger-full-access")
        app.refresh_status()
        await pilot.press("shift+tab")
        await pilot.pause()
        assert session.permission.sandbox is SandboxMode.WORKSPACE_WRITE


async def test_tui_activity_bar_and_goal_bar_reflect_live_turn_state(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """运行中实时活动状态栏展示阶段与工具名，回合结束自动收起；/goal 常驻栏随目标显隐。"""
    app, session = _make_app(monkeypatch, tmp_path)
    in_tool = asyncio.Event()
    release = asyncio.Event()

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        renderer.start_status()
        renderer.status(StatusPhase.TOOL_RUNNING, "pytest")
        in_tool.set()
        await release.wait()
        renderer.usage(TokenUsage(10, 5, 15), TokenUsage(10, 5, 15))
        renderer.finish(completed=True)

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(104, 32)) as pilot:
        await pilot.pause()
        activity = app.query_one(ActivityBar)
        goal_bar = app.query_one(GoalBar)
        assert not activity.display
        assert not goal_bar.display

        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "/goal 跑通全部单测"
        await pilot.press("enter")
        await asyncio.wait_for(in_tool.wait(), timeout=5.0)
        await pilot.pause()

        assert goal_bar.display
        assert "跑通全部单测" in _plain(goal_bar)
        assert activity.display
        assert "调用工具 pytest" in _plain(activity)

        release.set()
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert not activity.display
        assert session.goal is not None

        prompt.value = "/goal clear"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert not goal_bar.display


async def test_activity_bar_status_kernel_and_no_animation(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """ActivityBar 接状态内核：模型阶段显示耗时与上下行 token，无动画时换静态符号。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    # 停掉 10Hz 定时刷新，避免后台时钟把直接传入的快照覆盖成空闲态
    monkeypatch.setattr(XsgentApp, "refresh_activity", lambda self: None)
    async with app.run_test(size=(110, 34)) as pilot:
        bar = app.query_one(ActivityBar)
        thinking = StatusSnapshot(
            phase=StatusPhase.THINKING,
            activity=StatusActivity.THINKING,
            activity_detail="推理中",
            turn_elapsed=65.0,
            phase_elapsed=12.0,
            step_elapsed=12.0,
            active=True,
            tokens_up=8200,
            tokens_down=356,
            tokens_estimated=True,
        )
        bar.refresh_snapshot(thinking, frame=0)
        await pilot.pause()
        assert bar.display
        text = _plain(bar)
        assert text.startswith("⠁ 思考中 · 💭 推理中 12s")
        assert "↑ 8.2k ↓ 356" in text and "本轮 1m05s" in text

        bar.refresh_snapshot(thinking, frame=2, animate=False)
        await pilot.pause()
        assert _plain(bar).startswith("◌ 思考中")

        bar.refresh_snapshot(thinking, frame=2, unicode=False, animate=False)
        await pilot.pause()
        assert _plain(bar).startswith("| 思考中")

        reading = StatusSnapshot(
            phase=StatusPhase.TOOL_RUNNING,
            activity=StatusActivity.READING,
            activity_detail="foo.py",
            turn_elapsed=7.0,
            step_elapsed=3.0,
            active=True,
            tokens_up=8200,
            tokens_down=356,
        )
        bar.refresh_snapshot(reading, frame=0)
        await pilot.pause()
        text = _plain(bar)
        assert text.startswith("▰▱▱▱ 阅读中 foo.py 3s")
        assert "↑" not in text and "↓" not in text and "本轮 7s" in text

        bar.refresh_snapshot(StatusSnapshot(phase=StatusPhase.IDLE, active=False), frame=0)
        await pilot.pause()
        assert not bar.display


def test_status_animation_enabled_follows_setting_and_dumb_terminal(monkeypatch: Any) -> None:
    """无动画设置与 TERM=dumb 都会关掉活动状态栏动画。"""
    monkeypatch.delenv("TERM", raising=False)
    assert tui_app.status_animation_enabled(_settings())
    monkeypatch.setenv("TERM", "dumb")
    assert not tui_app.status_animation_enabled(_settings())
    monkeypatch.setenv("TERM", "xterm-256color")
    no_anim = _settings().model_copy(update={"animate_status": False})
    assert not tui_app.status_animation_enabled(no_anim)


async def test_animate_status_setting_defaults_on_and_persists(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """无动画设置默认开启，设置页关闭后写入 tui-settings.json，恢复默认回到开启。"""
    from textual.widgets import Switch

    app, _ = _make_app(monkeypatch, tmp_path)
    assert _settings().animate_status is True
    assert load_tui_settings(_settings()).animate_status is True
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-chat"
        await pilot.pause()
        switch = screen.query_one("#animate-status", Switch)
        assert switch.value is True
        switch.value = False
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert load_tui_settings(_settings()).animate_status is False
        assert app._settings.animate_status is False  # pyright: ignore[reportPrivateUsage]

        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-chat"
        await pilot.pause()
        await pilot.click("#reset")
        await pilot.pause()
        assert screen.query_one("#animate-status", Switch).value is True
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert load_tui_settings(_settings()).animate_status is True


async def test_tui_renderer_forwards_activity_and_step_usage(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """TUI 渲染器把细分活动与每步 token 转发给状态内核，并更新活动行与每步小字。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        renderer = app._renderer  # pyright: ignore[reportPrivateUsage]
        bar = app.query_one(ActivityBar)
        renderer.start_status()
        renderer.step_start(8200, estimated=True)
        renderer.activity(StatusActivity.THINKING, "推理")
        renderer.step_update(356, estimated=True)
        await pilot.pause()
        snapshot = renderer.status_snapshot()
        assert snapshot.activity is StatusActivity.THINKING
        assert snapshot.activity_detail == "推理"
        assert snapshot.tokens_up == 8200 and snapshot.tokens_down == 356
        assert snapshot.tokens_estimated is True
        text = _plain(bar)
        assert "思考中 · 💭 推理" in text and "↑ 8.2k ↓ 356" in text

        usage = TokenUsage(9200, 400, 9600, cached_tokens=100, reasoning_tokens=40)
        renderer.step_usage(usage, 3.4)
        await renderer.idle()
        await pilot.pause()
        snapshot = renderer.status_snapshot()
        assert snapshot.tokens_up == 9200 and snapshot.tokens_down == 400
        assert snapshot.tokens_estimated is False
        lines = [_plain(widget) for widget in app.query(SystemLine)]
        assert any("耗时 3.4s · ↑ 9.2k ↓ 400（缓存命中 100，思考 40）" in line for line in lines)
        renderer.stop_status()
        await pilot.pause()
        assert not bar.display


async def test_tui_tool_result_click_toggles_collapse_and_updates_call_status(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """长工具结果默认折叠并提示可展开；鼠标点击可展开查看隐藏行并再次收起。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        call = ToolCall(id="c1", name="run_command", arguments='{"command": "ls"}')
        renderer.tool_call(call)
        renderer.tool_result(call, "row1\nrow2\nrow3\nrow4\nrow5")
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(104, 32)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "列出文件"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        block = next(iter(app.query(ToolResultBlock)))
        collapsed_text = _plain(block)
        assert "row4" not in collapsed_text
        assert "… +4 行 (Ctrl+O 展开)" in collapsed_text

        await pilot.click(ToolResultBlock)
        await pilot.pause()
        expanded_text = _plain(block)
        assert "row4" in expanded_text
        assert "row5" in expanded_text
        assert "[点击收起]" in expanded_text

        await pilot.click(ToolResultBlock)
        await pilot.pause()
        assert "row4" not in _plain(block)


async def test_tui_ctrl_o_expands_and_collapses_all_outputs(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Ctrl+O 像 Claude Code 一样展开/收起全部折叠输出；长改文件可展开完整内容。"""
    from xsgent.tui.formatting import CHANGE_VIEW_LINES

    app, _session = _make_app(monkeypatch, tmp_path)
    content = "\n".join(f"内容{n}" for n in range(CHANGE_VIEW_LINES + 5))

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        run_call = ToolCall(id="c1", name="run_command", arguments='{"command": "seq"}')
        renderer.tool_call(run_call)
        renderer.tool_result(run_call, "row1\nrow2\nrow3\nrow4\nrow5")
        write_call = ToolCall(
            id="c2",
            name="write_file",
            arguments=json.dumps({"path": "big.txt", "content": content}, ensure_ascii=False),
        )
        renderer.tool_call(write_call)
        renderer.tool_result(write_call, "已写入 big.txt（100 字符）")
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "跑一下"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        blocks = list(app.query(ToolResultBlock))
        assert len(blocks) == 2
        run_block, write_block = blocks
        assert "row1" in _plain(run_block) and "row4" not in _plain(run_block)
        assert "Ctrl+O 展开" in _plain(run_block)
        write_shown = _plain(write_block)
        assert "内容0" in write_shown and "内容119" in write_shown
        assert "内容120" not in write_shown and "还有 5 行（Ctrl+O 展开）" in write_shown

        await pilot.press("ctrl+o")
        await pilot.pause()
        assert "row5" in _plain(run_block)
        full_write = _plain(write_block)
        assert "内容124" in full_write and "还有 5 行" not in full_write

        await pilot.press("ctrl+o")
        await pilot.pause()
        assert "row4" not in _plain(run_block)
        assert "内容119" not in _plain(write_block)
        assert "Ctrl+O 展开" in _plain(write_block)


async def test_tui_f12_opens_and_closes_help_screen(monkeypatch: Any, tmp_path: Path) -> None:
    """按 Alt+H 打开快捷键与命令速查面板，按 Esc 关闭并回到输入框。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(104, 32)) as pilot:
        await pilot.pause()
        await pilot.press("alt+h")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)

        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)
        assert app.query_one("#prompt", PromptInput).has_focus


async def test_tui_alt_z_maximizes_focused_panel(monkeypatch: Any, tmp_path: Path) -> None:
    """Alt+Z 把焦点所在面板铺满主区域，再按还原；切到别的面板时自动还原。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf8")

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        chat = app.query_one("#chat")
        await pilot.press("alt+z")
        await pilot.pause()
        assert app.screen.maximized is chat
        assert chat.region.width == 120  # 铺满整个宽度
        assert app.query_one("#topbar").region.height == 1  # 顶部栏仍然可见
        assert "Alt+Z 还原" in str(cast(Static, app.query_one("#hint")).content)
        await pilot.press("alt+z")
        await pilot.pause()
        assert app.screen.maximized is None
        assert "Alt+Z 还原" not in str(cast(Static, app.query_one("#hint")).content)

        panel = app.query_one("#files", Explorer)
        await pilot.press("alt+e")
        await pilot.pause()
        await pilot.press("alt+z")
        await pilot.pause()
        assert app.screen.maximized is panel
        panel.options.highlighted = panel.items.index((tmp_path / "a.py", False))
        await pilot.press("enter")  # 预览文件、Esc 返回：都在最大化状态下进行
        await asyncio.sleep(0.1)
        await pilot.pause()
        assert panel.mode == "preview" and app.screen.maximized is panel
        await pilot.press("escape")
        await pilot.pause()
        assert panel.mode == "list" and app.screen.maximized is panel

        await pilot.press("alt+s")  # 切到别的面板：先还原，目标面板才看得见
        await pilot.pause()
        assert app.screen.maximized is None
        assert app.query_one("#session-pane").display

        await pilot.press("alt+h")
        await pilot.pause()
        await pilot.press("alt+z")  # 弹窗上不生效
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen) and app.screen.maximized is None


async def test_settings_rebinds_keys(monkeypatch: Any, tmp_path: Path) -> None:
    """在设置页录制新快捷键：无效/冲突的键被拒绝，保存后立即生效并持久化。"""
    from xsgent.tui.screens import KeyButton

    app, _session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-keys"
        await pilot.pause()
        button = screen.query_one("#key-maximize", KeyButton)
        await pilot.click("#key-maximize")
        await pilot.pause()
        assert button.capturing
        await pilot.press("alt+s")  # 已分配给「会话」：拒绝，且不触发全局快捷键
        await pilot.pause()
        assert button.capturing and app.screen is screen
        await pilot.press("ctrl+m")  # 终端里等于回车：拒绝
        await pilot.pause()
        assert button.capturing and button.key == "alt+z"
        await pilot.press("ctrl+g")
        await pilot.pause()
        assert not button.capturing and button.key == "ctrl+g"

        files = screen.query_one("#key-panel-files", KeyButton)
        await pilot.click("#key-panel-files")
        await pilot.press("f9")
        await pilot.pause()
        assert files.key == "f9"

        await pilot.press("ctrl+s")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsScreen)
        saved = json.loads((tmp_path / "xsgent-home/tui-keys.json").read_text())
        assert saved == {"maximize": "ctrl+g", "panel.files": "f9"}

        await pilot.press("ctrl+o")  # 旧键失效
        await pilot.pause()
        assert app.screen.maximized is None
        await pilot.press("ctrl+g")
        await pilot.pause()
        assert app.screen.maximized is app.query_one("#chat")
        await pilot.press("ctrl+g")
        await pilot.press("f9")
        await pilot.pause()
        assert app.query_one("#files").display
        assert "F9" in _plain(app.query_one("#files-toggle", Static))
        assert "F9 目录" in str(app.query_one("#files", Explorer).border_title)

    reopened, _ = _make_app(monkeypatch, tmp_path)  # 重启后保持
    async with reopened.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        assert reopened.key_label("maximize") == "Ctrl+G"


def _gated_turn(gates: dict[str, asyncio.Event], log: list[str]) -> FakeTurn:
    """假回合：按提问文本找到对应的 Event，等它被 set 才结束，模拟长时间运行的任务。"""

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        log.append(f"start:{question}")
        session.append_message({"role": "user", "content": question})  # 同真实回合：提问入会话
        renderer.text(f"answer to {question}")
        gate = gates.get(question)
        if gate is not None:
            await gate.wait()
        log.append(f"end:{question}")
        renderer.finish()

    return fake_turn


async def _until(pilot: Any, predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await pilot.pause(0.02)
    raise AssertionError("条件在超时前没有满足")


async def test_tasks_run_in_background_while_switching_sessions(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """回合在后台跑：输入框始终可用，可以新建/切换会话并同时跑别的会话。"""
    app, first = _make_app(monkeypatch, tmp_path)
    gates = {"slow": asyncio.Event(), "other": asyncio.Event()}
    log: list[str] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _gated_turn(gates, log))

    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "slow"
        await pilot.press("enter")
        await _until(pilot, lambda: "start:slow" in log)
        assert app._busy and not prompt.disabled  # pyright: ignore[reportPrivateUsage]

        await app.new_session()  # 运行中照样可以新建会话
        await pilot.pause()
        second = app.session
        assert second.id != first.id and not app._busy  # pyright: ignore[reportPrivateUsage]
        assert app.any_task_running
        assert "后台任务 1" in _plain(app.query_one("#status", Static))

        prompt.value = "other"  # 第二个会话同时跑
        await pilot.press("enter")
        await _until(pilot, lambda: "start:other" in log)
        gates["other"].set()
        await _until(pilot, lambda: "end:other" in log and not app._busy)  # pyright: ignore[reportPrivateUsage]
        assert "end:slow" not in log

        gates["slow"].set()  # 后台会话完成：标记为未读
        await _until(pilot, lambda: not app.any_task_running)
        assert app._views[first.id].unread  # pyright: ignore[reportPrivateUsage]

        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        assert app.session is first and not app._views[first.id].unread  # pyright: ignore[reportPrivateUsage]
        scroll = app._views[first.id].scroll  # pyright: ignore[reportPrivateUsage]
        assert scroll is not None and scroll.display
        texts = [m.markdown.source for m in scroll.query(AssistantMessage)]
        assert texts == ["answer to slow"]  # 后台渲染的内容完整保留


async def test_input_queues_while_current_session_runs(monkeypatch: Any, tmp_path: Path) -> None:
    """当前会话在跑时继续输入：普通消息默认进入暂存区（不自动插话，本轮正常结束后自动提交）；
    在暂存区点 ↑ 可立即直接插入，✎ 可在结束前放回编辑；Ctrl+C 中断保留暂存内容不自动发送。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    gates = {"one": asyncio.Event(), "two": asyncio.Event(), "three": asyncio.Event()}
    log: list[str] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _gated_turn(gates, log))

    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        for text in ("one", "edit-me", "two"):
            prompt.value = text
            await pilot.press("enter")
            await pilot.pause()
        view = app._view  # pyright: ignore[reportPrivateUsage]
        assert [item.text for item in view.staged] == ["edit-me", "two"]
        assert not view.interjections and not view.queue and log == ["start:one"]
        staged_bar = app.query_one(tui_app.StagedBar)
        assert staged_bar.display

        # 运行中可把第一条放回输入框编辑（模拟 ✎ 按钮），剩余「two」留在暂存区
        staged_bar.post_message(tui_app.StagedBar.Triggered(view.staged[0].id, "take"))
        await pilot.pause()
        assert [item.text for item in view.staged] == ["two"] and prompt.value == "edit-me"
        prompt.value = ""

        # 本轮正常结束：暂存区「two」自动提交执行
        gates["one"].set()
        await _until(pilot, lambda: "start:two" in log)
        assert not view.staged
        gates["two"].set()
        await _until(pilot, lambda: "end:two" in log and not app._busy)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()

        # 运行中：暂存一条并点 ↑ 直接插入，再暂存一条后按 Ctrl+C 中断（保留暂存不自动发送）
        prompt.value = "three"
        await pilot.press("enter")
        await _until(pilot, lambda: "start:three" in log)
        prompt.value = "inject-me"
        await pilot.press("enter")
        await pilot.pause()
        staged_bar.post_message(tui_app.StagedBar.Triggered(view.staged[0].id, "inject"))
        await pilot.pause()
        assert list(view.interjections) == ["inject-me"] and not view.staged

        prompt.value = "keep-me"
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("ctrl+c")
        await _until(pilot, lambda: not app._busy)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause(0.1)
        assert not view.queue and not view.interjections
        assert [item.text for item in view.staged] == ["keep-me"]


async def test_background_approval_waits_for_user(monkeypatch: Any, tmp_path: Path) -> None:
    """后台会话需要审批时不打断当前会话；切过去才弹窗，结果交回后台回合。"""
    app, first = _make_app(monkeypatch, tmp_path)
    outcomes: list[ApprovalOutcome] = []
    approval_turn = _approval_turn(outcomes)
    gate = asyncio.Event()

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        await gate.wait()  # 等用户切走以后再请求审批
        await approval_turn(*args, **kwargs)

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "write"
        await pilot.press("enter")
        await pilot.pause()
        await app.new_session()
        await pilot.pause()
        gate.set()
        view = app._views[first.id]  # pyright: ignore[reportPrivateUsage]
        await _until(pilot, lambda: bool(view.approvals))
        assert not isinstance(app.screen, ApprovalScreen)  # 不打断当前会话
        badge = view.badge()
        assert badge is not None and "待审批" in badge[0]

        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        screen = await _wait_for_screen(app, pilot)
        assert screen is app.screen
        await pilot.press("y")
        await _until(pilot, lambda: not app.any_task_running)
        assert outcomes == [ApprovalOutcome.ALLOWED_ONCE] and not view.approvals


async def test_operations_are_logged_with_session_ids(monkeypatch: Any, tmp_path: Path) -> None:
    """提交、任务开始/结束、切换、改名都写进日志，并带上会话 id，方便按会话排查。"""
    from xsgent.logs import load_log_config, setup_logging

    app, first = _make_app(monkeypatch, tmp_path)
    setup_logging(load_log_config(env={}))
    gates: dict[str, asyncio.Event] = {}
    log_calls: list[str] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _gated_turn(gates, log_calls))
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "hello"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await app.new_session()
        second = app.session
        await pilot.press("alt+s")
        await pilot.pause()
        listing = app.query_one("#sessions", OptionList)
        listing.highlighted = listing.get_option_index(first.id)
        await pilot.press("r")
        app.screen.query_one(Input).value = "新名字"
        await pilot.press("enter")
        await pilot.pause()

    text = (tmp_path / "xsgent-home" / "logs" / "xsgent.log").read_text(encoding="utf8")
    assert f"提交输入 session={first.id} 提问 5字" in text
    assert f"任务开始 session={first.id}" in text
    assert f"任务结束 session={first.id} 状态=done" in text
    assert f"切换会话 {first.id} → {second.id}" in text
    assert f"会话改名 session={first.id}" in text and "'新名字'" in text
    assert "动作 explore('sessions')" in text
    assert "hello" not in text.split("提交输入", 1)[1].split("\n", 1)[0]  # info 级不记全文


async def test_settings_model_dropdown_fetches_list(monkeypatch: Any, tmp_path: Path) -> None:
    """设置页从 /models 获取模型：下拉选择写入输入框；获取失败时提示手动输入。"""
    from conftest import FakeModelsClient
    from textual.widgets import Select

    from xsgent import model_catalog

    calls: list[str] = []

    def make(settings: Settings, base_url: str, proxy: str | None) -> FakeModelsClient:
        calls.append(base_url)
        return FakeModelsClient(None if "broken" in base_url else ["model-x", "test-model"])

    monkeypatch.setattr(model_catalog, "_client", make)
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("alt+p")
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        pick = screen.query_one("#model-pick", Select)
        await _until(pilot, lambda: len(pick._options) > 2)  # pyright: ignore[reportPrivateUsage]
        assert calls == ["http://test.example/v1"]
        assert pick.value == "test-model"  # 当前模型在列表里时自动选中
        assert "2 个可选模型" in _plain(screen.query_one("#models-status", Static))

        pick.value = "model-x"
        await pilot.pause()
        assert screen.query_one("#model", Input).value == "model-x"
        judge = screen.query_one("#judge-pick", Select)
        judge.value = "test-model"
        await pilot.pause()
        assert screen.query_one("#judge-model", Input).value == "test-model"

        screen.query_one("#base-url", Input).value = "http://broken.test/v1"
        await pilot.click("#refresh-models")
        await _until(
            pilot, lambda: "获取模型列表失败" in _plain(screen.query_one("#models-status", Static))
        )
        await pilot.press("ctrl+s")
        await pilot.pause()
        saved = load_tui_settings(_settings())
        assert saved.model == "model-x" and saved.judge_model == "test-model"


async def test_settings_identity_tab_saves_globally(monkeypatch: Any, tmp_path: Path) -> None:
    """身份页：名字写入 identity.json 并作用于当前会话与欢迎卡片；人设写入 SOUL.md / USER.md。"""
    from textual.widgets import TextArea

    from xsgent import persona

    app, session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        assert "欢迎使用 xSgent" in _plain(app.query_one(WelcomeBanner))
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-identity"
        await pilot.pause()
        screen.query_one("#user-name", Input).value = "MGter"
        screen.query_one("#soul", TextArea).text = "Be terse."
        screen.query_one("#user-md", TextArea).text = "Prefers Chinese."
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsScreen)

        assert persona.load_identity() == {"user_name": "MGter", "agent_name": "xSgent"}
        assert persona.read_text(persona.soul_path()) == "Be terse.\n"
        assert persona.read_text(persona.user_profile_path()) == "Prefers Chinese.\n"
        assert session.user_name == "MGter"
        assert "你好，MGter" in _plain(app.query_one(WelcomeBanner))

        await app.new_session()  # 新会话沿用全局名称
        await pilot.pause()
        assert app._session.user_name == "MGter"


async def test_name_command_saves_globally(monkeypatch: Any, tmp_path: Path) -> None:
    """/name 保存全局默认，不重启也作用于之后的新会话。"""
    from xsgent import persona

    app, session = _make_app(monkeypatch, tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one(PromptInput).value = "/name user MGter"
        await pilot.press("enter")
        for _ in range(50):
            await pilot.pause(0.02)
            if app._settings.user_name == "MGter":
                break
        assert session.user_name == "MGter"
        assert persona.load_identity() == {"user_name": "MGter"}
        await app.new_session()
        await pilot.pause()
        assert app._session.id != session.id
        assert app._session.user_name == "MGter"


async def test_message_context_menu_copy_quote_and_fork(monkeypatch: Any, tmp_path: Path) -> None:
    """右键消息：复制、引用到输入框；从助手回复/用户提问处分支出新会话。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    store = SessionStore()
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "第一问"})
    session.append_message({"role": "assistant", "content": "第一答"})
    session.append_message({"role": "user", "content": "第二问"})
    session.append_message({"role": "assistant", "content": "第二答"})
    app = XsgentApp(settings=_settings(), root=tmp_path, store=store, session=session, resumed=True)
    copied: list[str] = []
    monkeypatch.delenv("TMUX", raising=False)  # 走 OSC 52 分支，别碰真实 tmux
    monkeypatch.setattr(app, "copy_to_clipboard", copied.append)

    async def choose(widget: Any, action: str) -> None:
        await pilot.click(widget, button=3)
        await pilot.pause()
        assert isinstance(app.screen, MessageMenu)
        menu = app.screen.query_one(OptionList)
        menu.highlighted = menu.get_option_index(action)
        await pilot.press("enter")
        await pilot.pause()

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        first_answer = next(iter(app.query(AssistantMessage)))
        await choose(first_answer, "copy")
        assert copied == ["第一答"]
        await choose(first_answer, "quote")
        assert app.query_one(PromptInput).value == "「第一答」 "
        app.query_one(PromptInput).value = ""

        await choose(first_answer, "fork")
        await _until(pilot, lambda: app.session.id != session.id)
        fork = app.session
        assert [m["content"] for m in fork.messages] == ["第一问", "第一答"]  # type: ignore[typeddict-item]
        assert len(session.messages) == 4  # 原会话不受影响
        view_scroll = app._view.scroll  # pyright: ignore[reportPrivateUsage]
        assert view_scroll is not None
        assert [w.text for w in view_scroll.query(AssistantMessage)] == ["第一答"]

        await app._activate_session(session, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        second_question = next(w for w in app.query(UserMessage) if w.text == "第二问")
        await choose(second_question, "fork")
        await _until(pilot, lambda: app.session.id not in (session.id, fork.id))
        assert [m["content"] for m in app.session.messages] == ["第一问", "第一答"]  # type: ignore[typeddict-item]
        assert app.query_one(PromptInput).value == "第二问"


async def test_message_menu_left_click_fallbacks(monkeypatch: Any, tmp_path: Path) -> None:
    """右键被终端截走时的兜底：单击助手名称行、双击任意消息都能弹出菜单。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    store = SessionStore()
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "问题"})
    session.append_message({"role": "assistant", "content": "回答"})
    app = XsgentApp(settings=_settings(), root=tmp_path, store=store, session=session, resumed=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        answer = app.query_one(AssistantMessage)
        await pilot.click(answer.query_one(".assistant-name"))
        await pilot.pause()
        assert isinstance(app.screen, MessageMenu) and app.screen.kind == "assistant"
        await pilot.press("escape")
        await pilot.pause()

        question = app.query_one(UserMessage)
        await pilot.click(question)  # 单击用户消息不弹菜单
        await pilot.pause()
        assert not isinstance(app.screen, MessageMenu)
        await pilot.click(question, times=2)
        await pilot.pause()
        assert isinstance(app.screen, MessageMenu) and app.screen.kind == "user"


def test_copy_inside_tmux_uses_buffer_not_osc52(monkeypatch: Any, tmp_path: Path) -> None:
    """tmux 里复制写 tmux 缓冲区，不发 OSC 52（外层终端不认会黑屏）。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    monkeypatch.setenv("TMUX", "/tmp/fake,1,0")
    monkeypatch.setattr(tui_app.shutil, "which", lambda name: "/usr/bin/tmux")
    calls: list[tuple[list[str], bytes]] = []

    def fake_run(args: list[str], **kwargs: Any) -> Any:
        calls.append((args, kwargs["input"]))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(tui_app.subprocess, "run", fake_run)
    osc: list[str] = []
    monkeypatch.setattr(app, "copy_to_clipboard", osc.append)
    message = app._copy_text("回答")  # pyright: ignore[reportPrivateUsage]
    assert calls == [(["/usr/bin/tmux", "load-buffer", "-"], "回答".encode())]
    assert osc == [] and app.clipboard == "回答" and "tmux" in message


async def test_next_question_suggestions(monkeypatch: Any, tmp_path: Path) -> None:
    """回答结束后生成下一问建议：Tab 循环填入、点击填入；设置里关掉后不再生成。"""
    from textual.widgets import Select, Switch

    from xsgent.agent import suggest
    from xsgent.tui.widgets import SuggestionBar

    app, _ = _make_app(monkeypatch, tmp_path)
    calls: list[str] = []

    async def fake_turn(settings: Settings, question: str, *args: Any, **kwargs: Any) -> None:
        args[2].finish()

    async def fake_suggest(settings: Settings, session: Session) -> list[str]:
        calls.append(session.id)
        return ["跑测试", "写文档", "提交代码"]

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)
    monkeypatch.setattr(suggest, "suggest_followups", fake_suggest)
    async with app.run_test(size=(110, 34)) as pilot:
        bar = app.query_one(SuggestionBar)
        prompt = app.query_one("#prompt", PromptInput)
        assert not bar.display
        prompt.value = "/help"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert calls == [] and not bar.display  # 斜杠命令不生成建议

        prompt.value = "hi"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await _until(pilot, lambda: bar.suggestions == ["跑测试", "写文档", "提交代码"])
        assert bar.display and "写文档" in _plain(bar)
        await pilot.press("tab")
        assert prompt.value == "跑测试"
        await pilot.press("tab")
        assert prompt.value == "写文档"
        prompt.value = ""
        await pilot.click(SuggestionBar, offset=(10, 2))
        assert prompt.value == "提交代码"

        await pilot.press("enter")  # 提交后旧建议立即清掉
        await pilot.pause()
        await _wait_idle(app, pilot)
        await _until(pilot, lambda: len(calls) == 2 and bar.display)

        await pilot.press("alt+p")
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-chat"
        await pilot.pause()
        switch = screen.query_one("#suggest-next", Switch)
        assert switch.value
        count = screen.query_one("#suggest-count", Select)
        assert count.value == "3"
        count.value = "5"
        switch.value = False
        await pilot.press("ctrl+s")
        await pilot.pause()
        saved = load_tui_settings(_settings())
        assert not saved.suggest_next and saved.suggest_count == 5
        assert not bar.display
        prompt.value = "again"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert len(calls) == 2 and not bar.display


def test_editor_command_prefers_visual_then_editor(monkeypatch: Any) -> None:
    monkeypatch.setattr(explorer_module.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("VISUAL", "nvim -u NONE")
    monkeypatch.setenv("EDITOR", "nano")
    assert explorer_module._editor_command() == ["nvim", "-u", "NONE"]  # pyright: ignore[reportPrivateUsage]
    monkeypatch.delenv("VISUAL")
    assert explorer_module._editor_command() == ["nano"]  # pyright: ignore[reportPrivateUsage]
    monkeypatch.delenv("EDITOR")
    assert explorer_module._editor_command() == ["vim"]  # pyright: ignore[reportPrivateUsage]


async def test_new_session_mounts_folded_system_prompt(monkeypatch: Any, tmp_path: Path) -> None:
    """新会话开头有一条折叠的系统提示词，点击后展开全文。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause(0.3)
        lines = [w for w in app.query(SystemLine) if "系统提示词（" in _plain(w)]
        assert len(lines) == 1
        line = lines[0]
        assert "You are" not in _plain(line)  # 默认折叠，只显示首行
        line.on_click(cast(Any, SimpleNamespace(stop=lambda: None)))
        await pilot.pause()
        assert "You are" in _plain(line)


async def test_resumed_session_has_no_prompt_block(monkeypatch: Any, tmp_path: Path) -> None:
    app, _session = _make_app(monkeypatch, tmp_path, resumed=True)
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause(0.3)
        assert not [w for w in app.query(SystemLine) if "系统提示词（" in _plain(w)]


async def test_settings_feature_tabs_save_experts_hooks_skills(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """设置页的专家 / Skills / Hooks 分页：编辑后 Ctrl+S 写入各自的文件。"""
    from textual.widgets import Switch

    from xsgent.extensions import features as feat
    from xsgent.tui.feature_settings import ExpertsEditor, HooksEditor

    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(140, 44)) as pilot:
        await pilot.click("#settings")
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        tabs = screen.query_one(TabbedContent)

        tabs.active = "tab-experts"
        await pilot.pause()
        experts = screen.query_one(ExpertsEditor)
        assert any(item.name == "av-expert" for item in experts.items)
        screen.query_one("#expert-add", Button).press()
        await pilot.pause()
        screen.query_one("#expert-name", Input).value = "dsp"
        screen.query_one("#expert-title", Input).value = "DSP 专家"
        skills_box = screen.query_one("#expert-skills", SelectionList)
        assert skills_box.selected == []  # 新专家还没选 skill
        screen.query_one("#expert-skill-filter", Input).value = "ffm"  # 筛选后只剩 ffmpeg
        await pilot.pause()
        assert skills_box.option_count == 1
        skills_box.select("ffmpeg")
        screen.query_one("#expert-skill-filter", Input).value = "cpp"  # 换个筛选词，已选的不丢
        await pilot.pause()

        tabs.active = "tab-hooks"
        await pilot.pause()
        screen.query_one("#hook-add", Button).press()
        await pilot.pause()
        screen.query_one("#hook-command", Input).value = "true"
        screen.query_one("#hook-matcher", Input).value = "run_command"
        assert screen.query_one(HooksEditor).items

        tabs.active = "tab-skills"
        await pilot.pause()
        names = [skill.name for skill in feat.discover_skills(tmp_path)]
        screen.query_one(f"#skill-{names.index('cpp-build')}", Switch).value = False

        await pilot.press("ctrl+s")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsScreen)

    experts = feat.load_experts()
    assert experts["dsp"].title == "DSP 专家" and experts["dsp"].skills == ("ffmpeg",)
    hooks = feat.load_hooks()
    assert hooks[0].command == "true" and hooks[0].matcher == "run_command"
    assert "cpp-build" not in [s.name for s in feat.load_features(tmp_path).skills]


async def test_blank_session_is_deleted_when_switching_away(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """新建会话后什么都没输入就切走：会话文件删除、列表里消失；留了草稿的保留。"""
    app, first = _make_app(monkeypatch, tmp_path)
    first.append_message({"role": "user", "content": "hi"})
    store = app._store  # pyright: ignore[reportPrivateUsage]
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        await app.new_session()
        blank = app.session
        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        assert not store.path_for(blank.id).exists()
        assert blank.id not in app._views  # pyright: ignore[reportPrivateUsage]
        assert store.path_for(first.id).exists()

        await app.new_session()
        drafted = app.session
        app.query_one("#prompt", PromptInput).value = "还没发出去的话"
        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        assert store.path_for(drafted.id).exists()


async def test_welcome_banner_is_pinned_above_transcript(monkeypatch: Any, tmp_path: Path) -> None:
    """会话状态卡固定在对话区顶部（不在滚动区里），切换会话时就地刷新为新会话。"""
    app, first = _make_app(monkeypatch, tmp_path)
    first.append_message({"role": "user", "content": "hi"})
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        banner = app.query_one(WelcomeBanner)
        assert banner.parent is app.query_one("#chat")
        assert not list(app.query_one("#transcript").query(WelcomeBanner))
        assert banner.region.height == 1 and first.id in _plain(banner)  # 有对话时收成一行
        await app.new_session()
        await pilot.pause()
        assert banner.region.height > 1
        assert app.query_one(WelcomeBanner) is banner
        assert app.session.id in _plain(banner)


async def test_prompt_accepts_multiline_paste_and_grows_to_five_lines(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """输入框：粘贴多行原样保留，Ctrl+J 换行，Enter 整段发送；高度随内容增长、最多 5 行。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    sent: list[str] = []

    async def fake_turn(
        settings: Settings, question: str, registry: Any, session: Session, renderer: Any, **_: Any
    ) -> None:
        sent.append(question)
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.focus()
        assert prompt.size.height == 1
        app.post_message(events.Paste("第一行\n第二行"))  # 同真实粘贴：先到 App 再转给焦点
        await pilot.pause()
        assert prompt.value == "第一行\n第二行" and prompt.size.height == 2
        await pilot.press("ctrl+j", "x")
        await pilot.pause()
        assert prompt.value == "第一行\n第二行\nx"
        prompt.value = "\n".join(str(i) for i in range(9))
        await pilot.pause()
        assert prompt.size.height == 5  # 超过 5 行在框内滚动
        prompt.value = "第一行\n第二行"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        assert sent == ["第一行\n第二行"] and prompt.value == ""

        # 行尾一个反斜杠再回车是续行（所有终端都能用）；成对的反斜杠照常发送
        prompt.value = "续行\\"
        await pilot.press("enter")
        await pilot.pause()
        assert prompt.value == "续行\n" and len(sent) == 1
        await pilot.press("a", "alt+enter", "b")  # 终端发 ESC CR 时现在认成 alt+enter
        await pilot.pause()
        assert prompt.value == "续行\na\nb"
        await prompt._on_key(events.Key("shift+\r", None))  # xterm modifyOtherKeys 的 Shift+Enter
        assert prompt.value == "续行\na\nb\n"
        prompt.value = "路径 C:\\\\"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        assert sent[-1] == "路径 C:\\\\" and prompt.value == ""


async def test_prompt_arrows_move_between_lines_before_browsing_history(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """多行输入时 ↑/↓ 先在行间移动光标，到了第一行/最后一行才切换历史。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.focus()
        prompt.remember("旧问题")
        prompt.value = "a\nb"
        await pilot.press("up")
        assert prompt.value == "a\nb" and prompt.cursor_location[0] == 0
        await pilot.press("up")
        assert prompt.value == "旧问题"
        await pilot.press("down")
        assert prompt.value == "a\nb"


async def test_panel_close_button_hides_panel(monkeypatch: Any, tmp_path: Path) -> None:
    """每个打开的面板右上角有 ✕，点击即关闭该面板；面板关闭后 ✕ 也隐藏。"""
    from xsgent.tui.widgets import PanelCloseButton

    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await pilot.press("alt+e")
        files = app.query_one("#files")
        button = next(b for b in app.query(PanelCloseButton) if b.panel == "files")
        await _until(pilot, lambda: button.display and button.region.width == 3)
        assert button.region.y == files.region.y  # 压在面板顶边框上
        assert button.region.right == files.region.right - 2
        await pilot.click(offset=(button.region.x + 1, button.region.y))
        await pilot.pause()
        assert not files.display
        await _until(pilot, lambda: not button.display)
        chat_button = next(b for b in app.query(PanelCloseButton) if b.panel == "chat")
        assert chat_button.display  # 对话面板仍开着，它的 ✕ 还在


async def test_external_write_is_synced_and_explained(monkeypatch: Any, tmp_path: Path) -> None:
    """别处（Web / 另一个 TUI）往当前会话写了消息：TUI 同步、重画对话区并说明是谁改的。"""
    app, session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        other = app._store.load(session.id)  # pyright: ignore[reportPrivateUsage]
        other.append_message({"role": "user", "content": "网页上问的"})
        await app._check_external()  # pyright: ignore[reportPrivateUsage]
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert [m.get("content") for m in session.messages] == ["网页上问的"]
        assert any("网页上问的" in _plain(w) for w in app.query(UserMessage))
        notes = [_plain(w) for w in app.query(SystemLine)]
        assert any("别处有更新" in n and "追加了 1 条消息" in n for n in notes)


async def test_scrolled_up_transcript_is_not_dragged_down(monkeypatch: Any, tmp_path: Path) -> None:
    """往上翻看时新消息不把视图拽回底部，底部出现“回到最新”并计数；Ctrl+End 回到最新。"""
    from xsgent.tui.widgets import JumpToLatest, TranscriptScroll

    app, _session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        scroll = app.query_one(TranscriptScroll)
        for index in range(40):
            await app.mount_message(SystemLine(f"第 {index} 行"))
        await pilot.pause()
        assert scroll.is_vertical_scroll_end
        bar = app.query_one(JumpToLatest)
        assert not bar.display

        scroll.scroll_home(animate=False)
        await pilot.pause()
        await app.mount_message(SystemLine("新来的"))
        await app.mount_message(SystemLine("又一条"))
        await pilot.pause()
        assert scroll.scroll_y == 0
        assert bar.display and bar.unseen == 2

        await pilot.press("ctrl+end")
        await pilot.pause()
        assert scroll.is_vertical_scroll_end and not bar.display


async def test_settings_provider_tab_adds_ui_source_without_leaking_key(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """模型来源页新增界面来源并保存：只写 providers.json 的 ui 来源，密钥不出现在界面文本。"""
    from textual.widgets import Select, TabbedContent

    from xsgent import model_catalog
    from xsgent.app import providers as provider_service
    from xsgent.config import load_saved_providers

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        tabs = screen.query_one(TabbedContent)
        tabs.active = "tab-providers"
        await pilot.pause()
        add = screen.query_one("#provider-add", Button)
        add.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(add)
        await pilot.pause()
        screen.query_one("#provider-id", Input).value = "relay"
        screen.query_one("#provider-name", Input).value = "中转"
        screen.query_one("#provider-api", Select).value = "openai-chat"
        screen.query_one("#provider-base-url", Input).value = "https://relay.example/v1"
        screen.query_one("#provider-key", Input).value = "ui-secret-key"
        await pilot.pause()
        visible = "\n".join(_plain(w) for w in screen.query(Static))
        assert "ui-secret-key" not in visible
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        saved = load_tui_settings(_settings())
        assert [p.id for p in saved.providers] == ["relay"]
        relay = saved.providers[0]
        assert relay.api == "openai-chat" and relay.base_url == "https://relay.example/v1"
        assert relay.api_key is not None and relay.api_key.get_secret_value() == "ui-secret-key"
        on_disk = load_saved_providers()
        assert [p.id for p in on_disk] == ["relay"]
        assert "ui-secret-key" in (tmp_path / "xsgent-home" / "providers.json").read_text()
        assert "ui-secret-key" not in (tmp_path / "xsgent-home" / "tui-settings.json").read_text()
        assert provider_service.provider_rows(saved)[1]["id"] == "relay"


async def test_settings_provider_blank_key_keeps_saved_and_config_source_readonly(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """已有密钥留空沿用；config.toml 来源只读，不被覆盖也不写入 providers.json。"""
    from textual.widgets import Select, Static

    from xsgent import model_catalog
    from xsgent.config import ProviderConfig, load_saved_providers, save_providers

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    app, _ = _make_app(monkeypatch, tmp_path)
    base = _settings().model_copy(
        update={
            "providers": (
                ProviderConfig(
                    id="filed",
                    api="openai-chat",
                    base_url="https://filed.example/v1",
                    api_key=SecretStr("filed-key"),
                    source="config",
                ),
            )
        }
    )
    provider_service = __import__("xsgent.app.providers", fromlist=["providers"])
    managed = provider_service.parse_providers(
        [
            {
                "id": "relay",
                "name": "",
                "api": "openai-chat",
                "baseUrl": "https://relay.example/v1",
                "apiKey": "old-secret",
                "apiKeyEnv": "",
                "models": "",
                "maxTokens": "",
                "enabled": True,
            }
        ],
        base.providers,
    )
    save_providers(managed)
    app._base_settings = provider_service.apply_providers(base, managed)  # pyright: ignore[reportPrivateUsage]
    app._settings = app._base_settings  # pyright: ignore[reportPrivateUsage]
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one("#providers-editor", ProvidersEditor).reset(app._base_settings)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        # merge_providers 把 config.toml 来源排在前面：filed（config）在 0，relay（ui）在 1
        listing = screen.query_one("#provider-list", OptionList)
        labels = [str(option.prompt) for option in listing.options]
        listing.highlighted = next(i for i, label in enumerate(labels) if "relay" in label)
        await pilot.pause()
        assert screen.query_one("#provider-key", Input).value == ""
        hint = _plain(screen.query_one("#provider-key-hint", Static))
        assert "已保存" in hint or "留空" in hint
        screen.query_one("#provider-name", Input).value = "改过的中转"
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        saved = load_tui_settings(app._base_settings)  # pyright: ignore[reportPrivateUsage]
        relay = next(p for p in saved.providers if p.id == "relay")
        assert relay.name == "改过的中转"
        assert relay.api_key is not None and relay.api_key.get_secret_value() == "old-secret"
        filed = next(p for p in saved.providers if p.id == "filed")
        assert filed.source == "config" and filed.base_url == "https://filed.example/v1"
        on_disk = load_saved_providers()
        assert [p.id for p in on_disk] == ["relay"]
        assert (
            on_disk[0].api_key is not None and on_disk[0].api_key.get_secret_value() == "old-secret"
        )
        assert "filed" not in (tmp_path / "xsgent-home" / "providers.json").read_text()
        _ = Select


async def test_settings_reasoning_effort_saves_and_shows_in_status(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """思考强度选 high/auto 保存：写入设置文件并在状态栏模型文本带档位。"""
    from textual.widgets import Select, Static

    from xsgent import model_catalog

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        effort = screen.query_one("#reasoning-effort", Select)
        effort.value = "high"
        await pilot.pause()
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        saved = load_tui_settings(_settings())
        assert saved.reasoning_effort == "high"
        status = app.query_one("#status", Static)
        assert "· high" in _plain(status)
        # auto 表示不指定档位
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        effort = screen.query_one("#reasoning-effort", Select)
        effort.value = "auto"
        await pilot.pause()
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        assert load_tui_settings(_settings()).reasoning_effort is None
        assert "· high" not in _plain(app.query_one("#status", Static))


async def test_settings_provider_test_button_shows_steps(monkeypatch: Any, tmp_path: Path) -> None:
    """测试按钮后台调用 test_provider，界面显示汇总与每步结果，不访问网络。"""
    from textual.widgets import Select, Static

    from xsgent import model_catalog
    from xsgent.app import providers as provider_service

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    called: list[Any] = []

    async def fake_test(settings: Settings, provider: Any, model: str | None = None) -> Any:
        called.append((provider.id, provider.base_url, model))
        return provider_service.ProviderTest(
            ok=True,
            summary="测试通过：接口与对话均可用",
            steps=("✓ 列出模型：1 个", "✓ 对话：12 ms"),
            models=1,
            latency_ms=12,
            model="test-model",
        )

    monkeypatch.setattr(provider_service, "test_provider", fake_test)
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-providers"
        await pilot.pause()
        add = screen.query_one("#provider-add", Button)
        add.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(add)
        await pilot.pause()
        screen.query_one("#provider-id", Input).value = "relay"
        screen.query_one("#provider-api", Select).value = "openai-chat"
        screen.query_one("#provider-base-url", Input).value = "https://relay.example/v1"
        test_button = screen.query_one("#provider-test", Button)
        test_button.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(test_button)
        await _until(
            pilot,
            lambda: "测试通过" in _plain(screen.query_one("#provider-result", Static)),
        )
        text = _plain(screen.query_one("#provider-result", Static))
        assert "✓ 列出模型" in text and "对话" in text
        assert called == [("relay", "https://relay.example/v1", None)]
        assert screen.query_one("#default-test", Button).label == "测试默认来源"


async def test_settings_invalid_provider_id_notifies_and_writes_nothing(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """非法来源 id 保存时提示错误，且不落盘。"""
    from textual.widgets import Select

    from xsgent import model_catalog

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-providers"
        await pilot.pause()
        add = screen.query_one("#provider-add", Button)
        add.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(add)
        await pilot.pause()
        screen.query_one("#provider-id", Input).value = "Bad ID"
        screen.query_one("#provider-api", Select).value = "openai-chat"
        screen.query_one("#provider-base-url", Input).value = "https://relay.example/v1"
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        home = tmp_path / "xsgent-home"
        assert not (home / "providers.json").exists()
        assert not (home / "tui-settings.json").exists()


async def test_metrics_panel_displays_usage_speed_and_cache(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Alt+M 打开统计面板，实时展示用量构成、缓存命中率、tok/s 走势与底部状态栏摘要。"""
    from xsgent.tui.widgets import MetricsPanel

    app, session = _make_app(monkeypatch, tmp_path)
    session.record_usage(
        TokenUsage(
            prompt_tokens=4000,
            completion_tokens=400,
            total_tokens=4400,
            cached_tokens=3200,
            reasoning_tokens=100,
        ),
        duration_ms=4500,
        ttft_ms=500,
        generation_ms=4000,
        model="test-model",
    )
    session.record_usage(
        TokenUsage(
            prompt_tokens=6000,
            completion_tokens=600,
            total_tokens=6600,
            cached_tokens=5100,
        ),
        duration_ms=6400,
        ttft_ms=400,
        generation_ms=6000,
        model="test-model",
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        status_text = _plain(app.query_one("#status", Static))
        assert "缓存 83%" in status_text
        assert "100 tok/s" in status_text

        panel = app.query_one(MetricsPanel)
        assert not panel.display
        await pilot.press("alt+m")
        await pilot.pause()
        assert panel.display and panel.has_focus
        body_text = _plain(panel.query_one("#metrics-body", Static))
        assert "用量 · tok/s · 缓存可视化" in body_text
        assert "83.0%" in body_text
        assert "100 tok/s" in body_text
        assert "走势" in body_text

        await pilot.press("alt+m")
        await pilot.pause()
        assert not panel.display


# ---- 交互式提问弹窗（设计 0019） ------------------------------------------------


async def _wait_for_ask_screen(app: XsgentApp, pilot: Any, timeout: float = 5.0) -> AskScreen:
    """等交互式提问弹窗出现。"""
    for _ in range(int(timeout / 0.02)):
        await pilot.pause(0.02)
        if isinstance(app.screen, AskScreen):
            return cast(AskScreen, app.screen)
    raise AssertionError("提问弹窗没有出现")


def _sample_ask_request(
    session_id: str,
    *,
    recommended_index: int = 1,
    allow_custom: bool = True,
    allow_skip: bool = True,
) -> tuple[ToolCall, AskRequest]:
    options_data = [
        {"label": "沿用 JSON", "description": "改动最小", "recommended": recommended_index == 0},
        {
            "label": "迁移 SQLite",
            "description": "支持并发写",
            "recommended": recommended_index == 1,
        },
        {"label": "拆分成目录", "description": "便于共享", "recommended": recommended_index == 2},
    ]
    call = ToolCall(
        id="ask_c1",
        name=ASK_TOOL_NAME,
        arguments=json.dumps(
            {
                "header": "配置存储",
                "question": "要把配置存储换成哪种方案？",
                "options": options_data,
            },
            ensure_ascii=False,
        ),
    )
    request = AskRequest(
        request_id="ask_tui_1",
        session_id=session_id,
        call_id=call.id,
        header="配置存储",
        question="要把配置存储换成哪种方案？",
        options=tuple(
            AskOption(
                id=f"o{i}",
                label=str(opt["label"]),
                description=str(opt["description"]),
                recommended=bool(opt["recommended"]),
            )
            for i, opt in enumerate(options_data, start=1)
        ),
        allow_custom=allow_custom,
        allow_skip=allow_skip,
    )
    return call, request


def _ask_turn(
    responses: list[AskResponse],
    *,
    recommended_index: int = 1,
    gate: asyncio.Event | None = None,
) -> FakeTurn:
    """假回合：发起一次 ask_user 提问，记录应答并渲染提问工具行。"""

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        del settings, question, registry, attachments, responders, extensions, take_interjections
        assert ask_responders is not None and len(ask_responders) == 1
        if gate is not None:
            await gate.wait()
        call, request = _sample_ask_request(session.id, recommended_index=recommended_index)
        renderer.tool_call(call)
        renderer.status(StatusPhase.AWAITING_USER, ASK_TOOL_NAME)
        response = await ask_responders[0](request)
        responses.append(response)
        renderer.tool_result(call, format_ask_result(request, response))
        renderer.finish()

    return fake_turn


async def test_ask_screen_recommended_default_enter_and_tool_details(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """AskScreen 默认高亮推荐项，按 Enter 提交；提问工具行折叠摘要与展开详情标出已选项。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    responses: list[AskResponse] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _ask_turn(responses, recommended_index=1))

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "定方案"
        await pilot.press("enter")

        screen = await _wait_for_ask_screen(app, pilot)
        assert "要把配置存储换成哪种方案" in _plain(screen.query_one("#ask-question", Static))
        picker = screen.query_one("#ask-options", OptionList)
        assert picker.highlighted == 1  # 默认高亮推荐项（第二项）
        assert "✦ 推荐" in _plain(screen.query_one("#ask-desc", Static))

        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert responses == [AskResponse(AskOutcome.ANSWERED, option_id="o2")]
        blocks = list(app.query(ToolResultBlock))
        assert len(blocks) == 1
        summary = _plain(blocks[0])
        assert "❓" in summary and "配置存储" in summary
        assert "已选择：迁移 SQLite（推荐）" in summary

        # 展开查看详情：包含完整题面、选项、推荐与 ✓ 选中标记
        blocks[0]._expanded = True  # pyright: ignore[reportPrivateUsage]
        blocks[0]._refresh_view()  # pyright: ignore[reportPrivateUsage]
        detail = _plain(blocks[0])
        assert "要把配置存储换成哪种方案" in detail
        assert "✓ 2. 迁移 SQLite" in detail
        assert "✦ 推荐" in detail


async def test_ask_screen_number_shortcut_and_custom_empty_enter(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """数字键直接提交；聚焦自定义输入时，空回车保持弹窗、输入含数字的自定义文本正常提交。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    responses: list[AskResponse] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _ask_turn(responses, recommended_index=0))

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        # 第一轮：按数字键 3 直接选中第 3 项
        app.query_one("#prompt", PromptInput).value = "第一问"
        await pilot.press("enter")
        await _wait_for_ask_screen(app, pilot)
        await pilot.press("3")
        await _wait_idle(app, pilot)
        assert responses[-1] == AskResponse(AskOutcome.ANSWERED, option_id="o3")

        # 第二轮：按 o 聚焦自定义输入，空回车不误提交选项，输入 "方案2" 后回车提交 CUSTOM
        app.query_one("#prompt", PromptInput).value = "第二问"
        await pilot.press("enter")
        screen = await _wait_for_ask_screen(app, pilot)
        await pilot.press("o")
        await pilot.pause()
        custom = screen.query_one("#ask-custom", Input)
        assert custom.has_focus

        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen  # 空回车保持弹窗，不穿透提交预设选项

        await pilot.press("1", "2", "3", "enter")
        await _wait_idle(app, pilot)
        assert responses[-1] == AskResponse(AskOutcome.CUSTOM, text="123")


async def test_ask_screen_escape_skips_and_interrupt_closes_screen(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Esc 返回 SKIPPED；运行中 Ctrl+C 取消回合自动关闭当前 AskScreen（含后台切回弹出路径）。"""
    app, first = _make_app(monkeypatch, tmp_path)
    responses: list[AskResponse] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _ask_turn(responses))

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.query_one("#prompt", PromptInput).value = "可跳过"
        await pilot.press("enter")
        await _wait_for_ask_screen(app, pilot)
        await pilot.press("escape")
        await _wait_idle(app, pilot)
        assert responses == [AskResponse(AskOutcome.SKIPPED)]

        # 后台会话发起提问 -> 切回弹窗 -> Ctrl+C 中断回合，弹窗自动关闭且 view.asks 清空
        gate = asyncio.Event()
        monkeypatch.setattr(tui_app, "_run_agent_turn", _ask_turn(responses, gate=gate))
        app.query_one("#prompt", PromptInput).value = "后台中断"
        await pilot.press("enter")
        await pilot.pause()
        await app.new_session()
        await pilot.pause()
        gate.set()
        view = app._views[first.id]  # pyright: ignore[reportPrivateUsage]
        await _until(pilot, lambda: bool(view.asks))
        badge = view.badge()
        assert badge is not None and "待回答" in badge[0]

        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await _wait_for_ask_screen(app, pilot)
        await pilot.press("ctrl+c")
        await _until(pilot, lambda: not isinstance(app.screen, AskScreen))
        await _until(pilot, lambda: not view.running and not view.asks)


async def test_background_approval_has_priority_over_ask(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """同一会话同时挂起审批与提问时，先弹审批、处理完后再弹提问。"""
    app, first = _make_app(monkeypatch, tmp_path)
    outcomes: list[ApprovalOutcome] = []
    responses: list[AskResponse] = []
    gate = asyncio.Event()

    async def combo_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        del settings, question, registry, attachments, extensions, take_interjections
        assert responders and ask_responders
        await gate.wait()
        apr_req = ApprovalRequest(
            request_id="apr_prio",
            session_id=session.id,
            tool_name="write_file",
            call_id="c_apr",
            reason="写文件",
            display_reason="写文件",
            requested_mode=SandboxMode.DANGER_FULL_ACCESS,
        )
        _, ask_req = _sample_ask_request(session.id)
        apr_task = asyncio.create_task(responders[0](apr_req))
        ask_task = asyncio.create_task(ask_responders[0](ask_req))
        outcomes.append(await apr_task)
        responses.append(await ask_task)
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", combo_turn)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.query_one("#prompt", PromptInput).value = "并发审批和提问"
        await pilot.press("enter")
        await pilot.pause()
        await app.new_session()
        await pilot.pause()
        gate.set()
        view = app._views[first.id]  # pyright: ignore[reportPrivateUsage]
        await _until(pilot, lambda: bool(view.approvals) and bool(view.asks))
        badge = view.badge()
        assert badge is not None and "待审批" in badge[0]

        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await _wait_for_screen(app, pilot)  # 审批先弹
        await pilot.press("y")
        await _wait_for_ask_screen(app, pilot)  # 审批关闭后再弹提问
        await pilot.press("1")
        await _until(pilot, lambda: not app.any_task_running)
        assert outcomes == [ApprovalOutcome.ALLOWED_ONCE]
        assert responses == [AskResponse(AskOutcome.ANSWERED, option_id="o1")]
