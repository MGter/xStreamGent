"""TUI 测试共享辅助函数与脚手架。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

from pydantic import SecretStr
from rich.console import Console
from textual.widgets import Static

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import AskOption, AskRequest, AskResponse
from xsgent.agent.ask_tool import ASK_TOOL_NAME, format_ask_result
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session, SessionStore
from xsgent.config import Settings
from xsgent.llm import ToolCall
from xsgent.status import StatusPhase
from xsgent.tui.app import XsgentApp
from xsgent.tui.screens import (
    ApprovalScreen,
    AskScreen,
)
from xsgent.tui.widgets import (
    SubagentPanel,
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
