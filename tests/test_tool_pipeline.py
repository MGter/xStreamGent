"""工具执行前 waterfall 门控管线（tools/pre-execute）单元测试。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
from xsgent.agent.tool_pipeline import (
    ToolGateDecision,
    ToolGateNext,
    ToolGateOutcome,
    ToolGateRequest,
    ToolPipeline,
    gate_denied_message,
)


def _request(**overrides: Any) -> ToolGateRequest:
    defaults: dict[str, Any] = {
        "session_id": "sess-1",
        "tool_name": "write_file",
        "call_id": "call_1",
        "permission": PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ASK),
        "effective_mode": SandboxMode.WORKSPACE_WRITE,
    }
    defaults.update(overrides)
    return ToolGateRequest(**defaults)


class _RecordingHook:
    """记录进入/退出顺序的透传钩子：总会调用 call_next。"""

    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self._events = events

    async def __call__(self, request: ToolGateRequest, call_next: ToolGateNext) -> ToolGateOutcome:
        del request
        self._events.append(f"enter:{self.name}")
        outcome = await call_next()
        self._events.append(f"exit:{self.name}:{outcome.decision.value}")
        return outcome


class _FixedHook:
    """直接短路返回固定决定的钩子；记录自己被调用过。"""

    def __init__(self, name: str, outcome: ToolGateOutcome, calls: list[str]) -> None:
        self.name = name
        self._outcome = outcome
        self._calls = calls

    async def __call__(self, request: ToolGateRequest, call_next: ToolGateNext) -> ToolGateOutcome:
        del request, call_next
        self._calls.append(self.name)
        return self._outcome


class _ExplodingHook:
    """抛指定异常的钩子；记录自己被调用过。"""

    def __init__(self, name: str, exc: BaseException, calls: list[str]) -> None:
        self.name = name
        self._exc = exc
        self._calls = calls

    async def __call__(self, request: ToolGateRequest, call_next: ToolGateNext) -> ToolGateOutcome:
        del request, call_next
        self._calls.append(self.name)
        raise self._exc


async def test_empty_pipeline_allows() -> None:
    """空管道直接返回链尾默认的 allow。"""
    pipeline = ToolPipeline()
    outcome = await pipeline.pre_execute(_request())

    assert outcome.decision is ToolGateDecision.ALLOW
    assert outcome.source == "pipeline"
    assert outcome.reason is None
    assert pipeline.hooks == ()


async def test_waterfall_order_and_call_next() -> None:
    """钩子按注册顺序进入，call_next 交给后续钩子，退出顺序相反。"""
    events: list[str] = []
    first = _RecordingHook("first", events)
    second = _RecordingHook("second", events)
    pipeline = ToolPipeline([first, second])

    outcome = await pipeline.pre_execute(_request())

    assert outcome.decision is ToolGateDecision.ALLOW
    assert outcome.source == "pipeline"
    assert events == [
        "enter:first",
        "enter:second",
        "exit:second:allow",
        "exit:first:allow",
    ]
    assert pipeline.hooks == (first, second)


@pytest.mark.parametrize(
    ("decision", "verdict"),
    [
        (ToolGateDecision.DENY, "high"),
        (ToolGateDecision.ASK, "medium"),
        (ToolGateDecision.CANCEL, None),
    ],
)
async def test_hook_can_short_circuit(decision: ToolGateDecision, verdict: str | None) -> None:
    """钩子可以直接短路返回 deny/ask/cancel，后续钩子不再执行。"""
    calls: list[str] = []
    fixed = _FixedHook(
        "gate",
        ToolGateOutcome(decision=decision, source="gate", reason="短路", verdict=verdict),
        calls,
    )
    later = _RecordingHook("later", calls)
    pipeline = ToolPipeline([fixed, later])

    outcome = await pipeline.pre_execute(_request())

    assert outcome.decision is decision
    assert outcome.source == "gate"
    assert outcome.verdict == verdict
    assert calls == ["gate"]


async def test_hook_exception_fails_closed_and_stops_chain() -> None:
    """钩子抛普通异常时 fail-closed 为 deny，且后续钩子不再执行。"""
    calls: list[str] = []
    exploding = _ExplodingHook("boom", RuntimeError("内部错误"), calls)
    later = _RecordingHook("later", calls)
    pipeline = ToolPipeline([exploding, later])

    outcome = await pipeline.pre_execute(_request())

    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.source == "boom"
    assert outcome.reason == "钩子 boom 执行异常：内部错误"
    assert calls == ["boom"]


async def test_downstream_exception_is_returned_to_caller_hook() -> None:
    """下游钩子异常返回 deny 给调用 call_next 的上游钩子，不会穿透到链外。"""
    events: list[str] = []
    outer = _RecordingHook("outer", events)
    calls: list[str] = []
    inner = _ExplodingHook("inner", RuntimeError("炸了"), calls)
    pipeline = ToolPipeline([outer, inner])

    outcome = await pipeline.pre_execute(_request())

    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.source == "inner"
    assert events == ["enter:outer", "exit:outer:deny"]
    assert calls == ["inner"]


async def test_hook_cancelled_error_propagates() -> None:
    """钩子抛 asyncio.CancelledError 时原样向上抛出，不转成 deny。"""
    calls: list[str] = []
    exploding = _ExplodingHook("cancel", asyncio.CancelledError(), calls)
    pipeline = ToolPipeline([exploding])

    with pytest.raises(asyncio.CancelledError):
        await pipeline.pre_execute(_request())


def test_gate_denied_message_unavailable() -> None:
    """deny 且带 error 时按 fail-closed 不可用文案提示。"""
    outcome = ToolGateOutcome(
        decision=ToolGateDecision.DENY,
        source="auto-review",
        reason="自动评审器不可用",
        error="auto-review unavailable: reviewer llm is not configured",
    )
    assert gate_denied_message("run_command", outcome) == (
        "错误：自动评审不可用，已按 fail-closed 拒绝 run_command"
        "（自动评审器不可用）。请停止并解释，不要绕路重试。"
    )
    fallback = ToolGateOutcome(
        decision=ToolGateDecision.DENY,
        source="auto-review",
        error="disk full",
    )
    assert gate_denied_message("write_file", fallback) == (
        "错误：自动评审不可用，已按 fail-closed 拒绝 write_file"
        "（disk full）。请停止并解释，不要绕路重试。"
    )


def test_gate_denied_message_deny() -> None:
    """普通 deny 带 verdict 与理由；缺省时 verdict=high、理由未说明。"""
    outcome = ToolGateOutcome(
        decision=ToolGateDecision.DENY,
        source="auto-review",
        reason="删除数据不可逆",
        verdict="high",
    )
    assert gate_denied_message("run_command", outcome) == (
        "错误：自动评审拒绝执行（verdict=high），run_command 没有执行：删除数据不可逆。"
        "请停止并解释，不要绕路重试。"
    )
    bare = ToolGateOutcome(decision=ToolGateDecision.DENY)
    assert gate_denied_message("write_file", bare) == (
        "错误：自动评审拒绝执行（verdict=high），write_file 没有执行：未说明理由。"
        "请停止并解释，不要绕路重试。"
    )


def test_gate_denied_message_cancel() -> None:
    """cancel 使用取消文案；理由为空时显示未说明理由。"""
    outcome = ToolGateOutcome(
        decision=ToolGateDecision.CANCEL,
        source="auto-review",
        reason="用户取消",
    )
    assert gate_denied_message("run_command", outcome) == (
        "错误：自动评审取消了 run_command 的执行（用户取消），"
        "没有执行。请停止并解释，不要绕路重试。"
    )
    bare = ToolGateOutcome(decision=ToolGateDecision.CANCEL)
    assert gate_denied_message("run_command", bare) == (
        "错误：自动评审取消了 run_command 的执行（未说明理由），"
        "没有执行。请停止并解释，不要绕路重试。"
    )


def test_gate_denied_message_other_decision_fallback() -> None:
    """allow/ask 本不应调用，兜底文案仍包含工具名与决定值。"""
    assert gate_denied_message("write_file", ToolGateOutcome(decision=ToolGateDecision.ASK)) == (
        "错误：write_file 没有执行（ask）。请停止并解释，不要绕路重试。"
    )
    assert gate_denied_message("write_file", ToolGateOutcome(decision=ToolGateDecision.ALLOW)) == (
        "错误：write_file 没有执行（allow）。请停止并解释，不要绕路重试。"
    )
