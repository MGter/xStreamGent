"""TUI 测试：无头运行 Textual App，验证输入、流式渲染、审批弹窗、斜杠命令、取消与恢复。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

from pydantic import SecretStr
from rich.text import Text
from textual.widgets import Button, Static

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session, SessionStore
from xsgent.config import Settings
from xsgent.llm import TokenUsage, ToolCall
from xsgent.tui import app as tui_app
from xsgent.tui.app import XsgentApp
from xsgent.tui.screens import ApprovalScreen
from xsgent.tui.widgets import (
    AssistantMessage,
    PromptInput,
    SystemLine,
    ToolCallLine,
    ToolResultBlock,
    UsageFooter,
    UserMessage,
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
    """取 Static 控件的纯文本内容（我们传入的是 Rich Text）。"""
    content = widget.content
    if isinstance(content, Text):
        return content.plain
    return str(content)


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
        call = ToolCall(id="c1", name="write_file", arguments='{"path": "x"}')
        renderer.tool_call(call)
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
    """审批弹窗默认焦点在「拒绝」：直接按 Enter 得到 rejected，工具结果标记为拒绝。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    outcomes: list[ApprovalOutcome] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _approval_turn(outcomes))

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "写文件"
        await pilot.press("enter")

        screen = await _wait_for_screen(app, pilot)
        body = _plain(screen.query_one("#approval-body", Static))
        assert "write_file" in body
        assert "danger-full-access" in body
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
