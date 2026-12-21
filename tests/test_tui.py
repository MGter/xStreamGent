"""TUI 测试：无头运行 Textual App，验证输入、流式渲染、审批弹窗、斜杠命令、取消与恢复。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

from pydantic import SecretStr
from rich.console import Console, Group
from rich.syntax import Syntax
from rich.text import Text
from textual.widgets import Button, Static

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session, SessionStore
from xsgent.config import ModelOption, Settings
from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import StatusPhase
from xsgent.tui import app as tui_app
from xsgent.tui.app import XsgentApp
from xsgent.tui.screens import ApprovalScreen, HelpScreen
from xsgent.tui.widgets import (
    ActivityBar,
    AssistantMessage,
    GoalBar,
    PromptInput,
    SlashMenu,
    SystemLine,
    ToolCallLine,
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
        responders: Any = None,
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


async def test_tui_streams_answer_and_usage(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """提交问题后，流式文本进入同一个助手消息块，用量脚注出现，输入框恢复可用。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        responders: Any = None,
    ) -> None:
        renderer.set_context(
            model=settings.model, permission=session.permission.describe()
        )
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


async def test_tui_renders_tool_call_and_result(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """工具调用与结果各自成块，工具名和结果预览出现在对话区。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        responders: Any = None,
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

        calls = list(app.query(ToolCallLine))
        assert len(calls) == 1
        assert "read_file" in _plain(calls[0])

        results = list(app.query(ToolResultBlock))
        assert len(results) == 1
        result_text = _plain(results[0])
        assert "line1" in result_text
        assert "还有 1 行未显示" in result_text


async def test_approval_enter_rejects_by_default(
    monkeypatch: Any, tmp_path: Path
) -> None:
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
        assert "已写入" in _plain(results[0])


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
        responders: Any = None,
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


async def test_slash_permission_updates_status(
    monkeypatch: Any, tmp_path: Path
) -> None:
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
        status = _plain(app.query_one("#status", Static))
        assert session.permission.describe() in status
        lines = [_plain(widget) for widget in app.query(SystemLine)]
        assert any("权限已切换为" in line for line in lines)


async def test_resumed_session_replays_recent_messages(
    monkeypatch: Any, tmp_path: Path
) -> None:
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


async def test_tui_diff_result_is_highlighted(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """run_command 的 diff 结果：放宽到前 12 行，+ 行绿色、- 行红色、@@ 青色。"""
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
        responders: Any = None,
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
        content = block.content
        assert isinstance(content, Text)
        rendered = _plain(block)
        assert '-    return "old"' in rendered
        assert '+    return "new"' in rendered
        assert "还有" not in rendered  # 8 行都在 12 行预览上限内
        styles = {str(span.style) for span in content.spans}
        assert "green" in styles
        assert "red" in styles
        assert "cyan" in styles


async def test_tui_read_file_result_is_syntax_highlighted(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """read_file 结果按后缀挑 lexer，用 rich Syntax 着色。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        responders: Any = None,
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
        content = block.content
        assert isinstance(content, Group)
        syntax_parts = [
            part for part in content.renderables if isinstance(part, Syntax)
        ]
        assert len(syntax_parts) == 1
        assert "def hello" in syntax_parts[0].code
        assert "def hello" in _plain(block)


async def test_slash_goal_sets_goal_and_runs_turn(
    monkeypatch: Any, tmp_path: Path
) -> None:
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
        responders: Any = None,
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
        assert "xSgent v0.1.0" in status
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
        assert prompt.value == "/help"
        assert app.focused is prompt

        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert prompt.value == ""
        assert app.focused is prompt
        lines = [_plain(widget) for widget in app.query(SystemLine)]
        assert any("命令：" in line for line in lines)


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


async def test_tui_tab_cycles_configured_model_candidates(
    monkeypatch: Any, tmp_path: Path
) -> None:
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


async def test_tui_double_ctrl_c_on_empty_prompt_exits(
    monkeypatch: Any, tmp_path: Path
) -> None:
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


async def test_tui_ctrl_c_clears_draft_before_arming_exit(
    monkeypatch: Any, tmp_path: Path
) -> None:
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


async def test_tui_ctrl_c_after_cancelling_turn_can_exit(
    monkeypatch: Any, tmp_path: Path
) -> None:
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
        responders: Any = None,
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
        responders: Any = None,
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


async def test_tui_shift_tab_cycles_safe_permissions(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Shift+Tab 在 workspace-write 与 read-only 之间切换，不误切入 danger-full-access。"""
    app, session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(104, 30)) as pilot:
        await pilot.pause()
        assert session.permission.sandbox is SandboxMode.WORKSPACE_WRITE

        await pilot.press("shift+tab")
        await pilot.pause()
        assert session.permission.sandbox is SandboxMode.READ_ONLY
        assert "read-only" in _plain(app.query_one("#status", Static))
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
        responders: Any = None,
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
        responders: Any = None,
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
        assert "[点击展开]" in collapsed_text

        await pilot.click(ToolResultBlock)
        await pilot.pause()
        expanded_text = _plain(block)
        assert "row4" in expanded_text
        assert "row5" in expanded_text
        assert "[点击收起]" in expanded_text

        await pilot.click(ToolResultBlock)
        await pilot.pause()
        assert "row4" not in _plain(block)


async def test_tui_f1_opens_and_closes_help_screen(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """按 F1 打开快捷键与命令速查面板，按 Esc 关闭并回到输入框。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(104, 32)) as pilot:
        await pilot.pause()
        await pilot.press("f1")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)

        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)
        assert app.query_one("#prompt", PromptInput).has_focus
