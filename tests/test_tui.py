"""TUI 核心启动、布局与命令测试。"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from _tui_helpers import (
    _make_app,
    _panel_text,
    _plain,
    _render_screen,
    _settings,
    _until,
    _wait_idle,
)
from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.color import Color
from textual.widgets import Input, OptionList, Static

from xsgent.agent.session import SessionStore, create_child_session
from xsgent.app import zmodem
from xsgent.app.zmodem import TransferResult
from xsgent.llm import TokenUsage
from xsgent.status import StatusPhase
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
from xsgent.tui.screens import (
    HelpScreen,
    RenameScreen,
    SettingsScreen,
    SubagentDetailScreen,
    ThemeScreen,
)
from xsgent.tui.theme import THEMES, XSGENT_DARK_THEME, ThemePalette
from xsgent.tui.widgets import (
    WORKSPACE_OPTION_PREFIX,
    AssistantMessage,
    PromptInput,
    ResizeHandle,
    SubagentPanel,
    SubagentRow,
    SystemLine,
    ToolResultBlock,
    UserMessage,
)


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
        await pilot.press("escape")
        await pilot.pause()
        assert not app.screen.is_modal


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
        # Preview decoding/highlighting occurs in a worker, not in the key event.
        await _until(pilot, lambda: panel.mode == "preview" and panel.preview.kind == "markdown")
        assert panel.mode == "preview"
        assert panel.preview.kind == "markdown"
        assert not app.screen.is_modal and panel.has_focus_within
        await pilot.press("escape")
        await _until(pilot, lambda: panel.mode == "list" and panel.options.option_count > 0)
        await pilot.press("down", "enter")
        await _until(pilot, lambda: panel.mode == "preview" and panel.preview.kind == "code")
        assert panel.mode == "preview"
        assert panel.preview.kind == "code"
        assert panel.view_path == (folder / "b.py").resolve()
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
        real_run = subprocess.run

        def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            # 此夹具仅替代用户编辑器；共享的 subprocess 模块仍须执行真实 Git 安全探测。
            if not command or command[0] != "vim":
                return real_run(command, **kwargs)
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


def test_workspace_order_helpers_preserve_hidden_items(monkeypatch: Any, tmp_path: Path) -> None:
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
