"""TUI 交互流、审批弹窗与键盘导航测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

from _tui_helpers import (
    _approval_turn,
    _gated_turn,
    _make_app,
    _plain,
    _settings,
    _until,
    _wait_for_screen,
    _wait_idle,
)
from pydantic import SecretStr
from rich.console import Group
from rich.syntax import Syntax
from rich.text import Text
from textual.widgets import Button, Static, TabbedContent

from xsgent import __version__
from xsgent.agent.approval import ApprovalOutcome
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session, SessionStore
from xsgent.config import ModelOption, Settings
from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import StatusActivity, StatusPhase, StatusSnapshot
from xsgent.tui import app as tui_app
from xsgent.tui.app import XsgentApp
from xsgent.tui.explorer import Explorer
from xsgent.tui.preferences import (
    load_tui_settings,
)
from xsgent.tui.screens import (
    HelpScreen,
    SettingsScreen,
)
from xsgent.tui.widgets import (
    ActivityBar,
    AssistantMessage,
    GoalBar,
    PromptInput,
    SlashMenu,
    SystemLine,
    ToolResultBlock,
    UsageFooter,
    UserMessage,
    WelcomeBanner,
)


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
        for choice in ("strict-on", "strict-off", "network-allow", "network-deny"):
            await pilot.press("tab")
            await pilot.pause()
            assert prompt.value == f"/permission {choice}"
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
