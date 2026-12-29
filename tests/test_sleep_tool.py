"""内置 sleep 工具单元测试：校验、短等待、插话提前唤醒不丢失、取消、权限与状态映射。"""

from __future__ import annotations

import asyncio
import json
import math
import time
from pathlib import Path
from typing import Any

import pytest
from _runtime_factories import make_agent

from xsgent.agent.approval import ApprovalService
from xsgent.agent.loop import Agent
from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
from xsgent.agent.session import Session
from xsgent.agent.sleep_tool import (
    MAX_SLEEP_REASON_CHARS,
    MAX_SLEEP_SECONDS,
    SLEEP_TOOL_NAME,
    SleepToolArgs,
    execute_sleep,
)
from xsgent.agent.tools import build_default_registry
from xsgent.llm import AssistantTurn, TextDelta, ToolCall, TurnComplete
from xsgent.prompt import build_system_prompt
from xsgent.status import (
    StatusActivity,
    StatusPhase,
    activity_for_tool,
    activity_frames,
    activity_glyph,
    activity_label,
    activity_static_glyph,
    phase_for_activity,
)


class _ScriptedLLM:
    """按预设回复序列工作的假 LLM，记录每次请求的消息与工具定义。"""

    def __init__(self, turns: list[AssistantTurn]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def stream_turn(self, messages: list[Any], tools: list[Any]) -> Any:
        self.requests.append({"messages": list(messages), "tools": list(tools)})
        turn = self._turns.pop(0)
        if turn.content:
            yield TextDelta(turn.content)
        yield TurnComplete(turn=turn, usage=None)

    async def aclose(self) -> None:
        return None


def _make_agent(
    tmp_path: Path,
    llm: Any,
    session: Session,
    *,
    take_interjections: Any = None,
    defer_builtin_tools: bool = False,
) -> Agent:
    return make_agent(
        llm=llm,
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session),
        take_interjections=take_interjections,
        defer_builtin_tools=defer_builtin_tools,
    )


async def test_execute_sleep_validation_and_hints() -> None:
    """<=0、NaN/Inf 与 >120s 的错误提示，区分主会话与子代理。"""
    for bad in (0, -1, -0.5, math.nan, math.inf, -math.inf):
        msg = await execute_sleep(SleepToolArgs(seconds=bad))
        assert "大于 0 的有限数值" in msg

    main_over = await execute_sleep(
        SleepToolArgs(seconds=300), allow_schedule_hint=True
    )
    assert f"{MAX_SLEEP_SECONDS} 秒" in main_over
    assert "schedule" in main_over
    assert "delay_seconds=300" in main_over
    assert 'session_id="current"' in main_over

    sub_over = await execute_sleep(
        SleepToolArgs(seconds=300), allow_schedule_hint=False
    )
    assert f"{MAX_SLEEP_SECONDS} 秒" in sub_over
    assert "schedule" not in sub_over
    assert "主会话" in sub_over


async def test_execute_sleep_normal_and_reason_truncation() -> None:
    """正常短等返回清晰耗时文案；长 reason 会截断至上限。"""
    no_reason = await execute_sleep(SleepToolArgs(seconds=0.05), poll_interval=0.02)
    assert no_reason.startswith("已等待 ")
    assert "原因" not in no_reason

    long_reason = "等" * (MAX_SLEEP_REASON_CHARS + 50)
    with_reason = await execute_sleep(
        SleepToolArgs(seconds=0.05, reason=f"  {long_reason}  "),
        poll_interval=0.02,
    )
    assert "原因：" in with_reason
    inner = with_reason.split("原因：", 1)[1].split("）", 1)[0]
    assert len(inner) == MAX_SLEEP_REASON_CHARS


async def test_execute_sleep_cancellation() -> None:
    """取消等待任务时 CancelledError 立即向上传播。"""
    task = asyncio.create_task(execute_sleep(SleepToolArgs(seconds=30), poll_interval=0.02))
    await asyncio.sleep(0.05)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 1.5


async def test_agent_sleep_early_wake_preserves_interjections(tmp_path: Path) -> None:
    """用户插话立即唤醒 sleep，且用户插话与系统权限消息均不丢失、按序注入。"""
    queue: list[str] = []

    def take() -> list[str]:
        items = list(queue)
        queue.clear()
        return items

    llm = _ScriptedLLM(
        [
            AssistantTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name=SLEEP_TOOL_NAME,
                        arguments=json.dumps({"seconds": 10, "reason": "等待预热"}),
                    )
                ],
            ),
            AssistantTurn(content="已处理补充信息", tool_calls=[]),
        ]
    )
    session = Session(id="s_wake", created_at="now", cwd=str(tmp_path))
    agent = _make_agent(tmp_path, llm, session, take_interjections=take)

    async def inject_later() -> None:
        await asyncio.sleep(0.05)
        queue.append("[系统权限变更] 已切换到 read-only")
        await asyncio.sleep(0.05)
        queue.append("先停一下，改为检查 logs")

    injector = asyncio.create_task(inject_later())
    started = time.monotonic()
    reply = await agent.run(session, "等待服务预热后继续")
    elapsed = time.monotonic() - started
    await injector

    assert reply == "已处理补充信息"
    assert elapsed < 2.0

    # 工具结果含提前唤醒文案
    tool_msg = next(m for m in session.messages if m.get("role") == "tool")
    content = str(tool_msg.get("content", ""))
    assert "提前唤醒" in content
    assert "等待预热" in content

    # 第二次 LLM 请求里必须包含系统权限通知和用户插话，且顺序不乱
    second_msgs = llm.requests[1]["messages"]
    user_texts = [str(m.get("content", "")) for m in second_msgs if m.get("role") == "user"]
    sys_idx = next(i for i, t in enumerate(user_texts) if "[系统通知]" in t and "read-only" in t)
    usr_idx = next(
        i for i, t in enumerate(user_texts) if "[用户在你工作时补充]" in t and "检查 logs" in t
    )
    assert sys_idx < usr_idx


async def test_agent_sleep_system_permission_does_not_wake_early_or_get_lost(
    tmp_path: Path,
) -> None:
    """仅收到系统权限变更消息时不误唤醒 sleep，但结束后的下一轮请求中仍会注入。"""
    queue: list[str] = []

    def take() -> list[str]:
        items = list(queue)
        queue.clear()
        return items

    llm = _ScriptedLLM(
        [
            AssistantTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name=SLEEP_TOOL_NAME,
                        arguments=json.dumps({"seconds": 0.45}),
                    )
                ],
            ),
            AssistantTurn(content="收到通知", tool_calls=[]),
        ]
    )
    session = Session(id="s_sys", created_at="now", cwd=str(tmp_path))
    agent = _make_agent(tmp_path, llm, session, take_interjections=take)

    async def inject_sys() -> None:
        await asyncio.sleep(0.05)
        queue.append("我已把本会话权限切换为 workspace-write。")

    injector = asyncio.create_task(inject_sys())
    started = time.monotonic()
    await agent.run(session, "等一下")
    elapsed = time.monotonic() - started
    await injector

    assert elapsed >= 0.4
    tool_msg = next(m for m in session.messages if m.get("role") == "tool")
    assert "提前唤醒" not in str(tool_msg.get("content", ""))

    second_msgs = llm.requests[1]["messages"]
    assert any(
        m.get("role") == "user"
        and "[系统通知]" in str(m.get("content", ""))
        and "workspace-write" in str(m.get("content", ""))
        for m in second_msgs
    )


async def test_sleep_visibility_permissions_and_serial(tmp_path: Path) -> None:
    """read-only、子代理 depth>0、defer_builtin_tools=True 下均直接暴露免审批且串行执行。"""
    llm = _ScriptedLLM([AssistantTurn(content="ok", tool_calls=[])])
    # 主会话 read-only + defer_builtin_tools=True
    main_session = Session(id="m1", created_at="now", cwd=str(tmp_path))
    main_session.set_permission_state(PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER))
    agent = _make_agent(tmp_path, llm, main_session, defer_builtin_tools=True)
    main_tools = [t["function"]["name"] for t in agent._turn_tools(main_session)]
    assert SLEEP_TOOL_NAME in main_tools

    # 子代理 depth=1 + read-only + defer_builtin_tools=True
    child_session = Session(id="c1", created_at="now", cwd=str(tmp_path), depth=1)
    child_session.set_permission_state(PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER))
    child_tools = [t["function"]["name"] for t in agent._turn_tools(child_session)]
    assert SLEEP_TOOL_NAME in child_tools
    assert "schedule" not in child_tools

    # 始终串行
    assert agent._parallel_safe(ToolCall("s1", SLEEP_TOOL_NAME, '{"seconds": 1}')) is False

    # read-only 下免审批可执行
    result = await agent._execute_tool(
        ToolCall("s1", SLEEP_TOOL_NAME, '{"seconds": 0.02, "reason": "只读测试"}'),
        child_session,
    )
    assert "已等待" in result
    assert "只读测试" in result


def test_status_waiting_activity_mapping_and_frames() -> None:
    """activity_for_tool('sleep', ...) 返回 WAITING 与合理详情，标签与帧齐全。"""
    assert activity_for_tool("sleep", {"seconds": 30, "reason": "等待编码器预热"}) == (
        StatusActivity.WAITING,
        "等待编码器预热 · 30s",
    )
    assert activity_for_tool("sleep", {"seconds": 1.5}) == (StatusActivity.WAITING, "1.5s")
    assert activity_for_tool("sleep", {"seconds": 30.0}) == (StatusActivity.WAITING, "30s")
    assert activity_for_tool("sleep", {}) == (StatusActivity.WAITING, "等待")
    assert activity_for_tool("sleep", {"reason": "就绪检查"}) == (
        StatusActivity.WAITING,
        "就绪检查",
    )
    assert activity_label(StatusActivity.WAITING, "30s") == "等待中 30s"
    assert phase_for_activity(StatusActivity.WAITING) is StatusPhase.TOOL_RUNNING
    assert activity_frames(StatusActivity.WAITING, unicode=True)
    assert activity_static_glyph(StatusActivity.WAITING, unicode=True) == "◷"
    assert activity_glyph(StatusActivity.WAITING, 0, animate=False) == "◷"


def test_prompt_sleep_and_schedule_guidance() -> None:
    """build_system_prompt 根据 sleep / schedule / command_output 可用性准确输出指引。"""
    full = build_system_prompt(PermissionState())
    assert "built-in sleep tool" in full
    assert "command_output(job_id=..., wait_seconds=...)" in full
    assert "schedule" in full

    subagent_prompt = build_system_prompt(
        PermissionState(), available_tools={"read_file", "sleep", "command_output"}
    )
    assert "built-in sleep tool" in subagent_prompt
    assert "run_command" not in subagent_prompt.split("# Answering")[0]
    assert "command_output(job_id=..., wait_seconds=...)" in subagent_prompt
    assert "built-in schedule tool" not in subagent_prompt

    no_sleep_prompt = build_system_prompt(
        PermissionState(), available_tools={"read_file", "schedule"}
    )
    assert "built-in sleep tool" not in no_sleep_prompt
    assert "built-in schedule tool" in no_sleep_prompt
