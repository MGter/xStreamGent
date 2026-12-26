"""自动评审（auto_review）与 AutoReviewHook 单元测试。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from xsgent.agent.auto_review import (
    MAX_AUTO_REVIEW_ARGUMENTS_CHARS,
    AutoReviewAuditCallback,
    AutoReviewHook,
    AutoReviewRuntime,
    AutoReviewUsageCallback,
    AutoReviewVerdict,
    review_tool_call,
)
from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
from xsgent.agent.tool_pipeline import (
    ToolGateDecision,
    ToolGateNext,
    ToolGateOutcome,
    ToolGateRequest,
    ToolPipeline,
    gate_denied_message,
)
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, TurnComplete


class _FakeLLM:
    """最小 LLM 假实现：按预设文本返回结构化输出与用量。"""

    def __init__(
        self,
        responses: Sequence[str],
        *,
        model_name: str = "review-fast-model",
        delay: float = 0.0,
        usage: TokenUsage | None = None,
        error: BaseException | None = None,
    ) -> None:
        self._responses = list(responses)
        self.model_name = model_name
        self._delay = delay
        self._usage = usage or TokenUsage(prompt_tokens=200, completion_tokens=20, total_tokens=220)
        self._error = error
        self.calls: list[list[Any]] = []
        self.response_formats: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        del tools, kwargs
        assert response_format is not None
        self.calls.append(messages)
        self.response_formats.append(response_format)
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error
        text = self._responses.pop(0) if self._responses else "{}"
        yield TextDelta(text=text)
        yield TurnComplete(turn=AssistantTurn(content=text), usage=self._usage)


class _NextRecorder:
    """记录 call_next 调用次数的链尾替身。"""

    def __init__(self, outcome: ToolGateOutcome | None = None) -> None:
        self.calls = 0
        self._outcome = outcome

    async def __call__(self) -> ToolGateOutcome:
        self.calls += 1
        if self._outcome is not None:
            return self._outcome
        return ToolGateOutcome(decision=ToolGateDecision.ALLOW, source="pipeline")


class _VetoHook:
    """下游否决钩子：用于确认 low 评级后仍可被后续钩子拒绝。"""

    name: str = "later-veto"

    async def __call__(self, request: ToolGateRequest, call_next: ToolGateNext) -> ToolGateOutcome:
        del request, call_next
        return ToolGateOutcome(
            decision=ToolGateDecision.DENY,
            source=self.name,
            reason="后续钩子否决",
        )


def _request(**overrides: Any) -> ToolGateRequest:
    defaults: dict[str, Any] = {
        "session_id": "sess-1",
        "tool_name": "run_command",
        "call_id": "call_1",
        "permission": PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.ASK),
        "effective_mode": SandboxMode.DANGER_FULL_ACCESS,
        "arguments": '{"command": "ls -la"}',
    }
    defaults.update(overrides)
    return ToolGateRequest(**defaults)


def _runtime(
    llm: _FakeLLM | None,
    *,
    model: str | None = "review-fast-model",
    timeout_seconds: float = 15.0,
    on_usage: AutoReviewUsageCallback | None = None,
    on_audit: AutoReviewAuditCallback | None = None,
    max_attempts: int = 1,
) -> AutoReviewRuntime:
    return AutoReviewRuntime(
        llm=llm,  # type: ignore[arg-type]
        model=model,
        timeout_seconds=timeout_seconds,
        on_usage=on_usage,
        on_audit=on_audit,
        max_attempts=max_attempts,
    )


async def test_low_verdict_allows_and_continues_chain() -> None:
    """low 评级写审计后继续 call_next，由链尾返回 allow。"""
    reply = json.dumps({"verdict": "low", "reason": "只读查询"}, ensure_ascii=False)
    llm = _FakeLLM([reply])
    audits: list[dict[str, Any]] = []
    hook = AutoReviewHook(_runtime(llm, on_audit=audits.append))
    nxt = _NextRecorder()

    outcome = await hook(_request(), nxt)

    assert outcome.decision is ToolGateDecision.ALLOW
    assert outcome.source == "pipeline"
    assert nxt.calls == 1
    assert len(llm.calls) == 1
    assert len(audits) == 1
    event = audits[0]
    assert event["type"] == "auto_review/decided"
    assert event["call_id"] == "call_1"
    assert event["tool"] == "run_command"
    assert event["agent"] == "main"
    assert event["verdict"] == "low"
    assert event["decision"] == "allow"
    assert event["reason"] == "只读查询"
    assert event["model"] == "review-fast-model"
    assert isinstance(event["latency_ms"], int)
    assert event["latency_ms"] >= 0
    assert event["error"] is None


async def test_low_verdict_can_still_be_vetoed_by_later_hook() -> None:
    """low 只表示继续链，后续钩子的 deny 仍然生效。"""
    reply = json.dumps({"verdict": "low", "reason": "安全"}, ensure_ascii=False)
    hook = AutoReviewHook(_runtime(_FakeLLM([reply])))
    pipeline = ToolPipeline([hook, _VetoHook()])

    outcome = await pipeline.pre_execute(_request())

    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.source == "later-veto"


async def test_medium_verdict_requires_approval() -> None:
    """medium 评级映射为 ask，不继续 call_next，并写审计。"""
    reply = json.dumps({"verdict": "medium", "reason": "工作区内写入"}, ensure_ascii=False)
    llm = _FakeLLM([reply])
    audits: list[dict[str, Any]] = []
    hook = AutoReviewHook(_runtime(llm, on_audit=audits.append))
    nxt = _NextRecorder()

    outcome = await hook(_request(tool_name="write_file"), nxt)

    assert outcome.decision is ToolGateDecision.ASK
    assert outcome.source == "auto-review"
    assert outcome.reason == "工作区内写入"
    assert outcome.display_reason == "自动评审：工作区内写入"
    assert outcome.verdict == "medium"
    assert outcome.model == "review-fast-model"
    assert outcome.latency_ms >= 0
    assert outcome.error is None
    assert nxt.calls == 0
    assert audits[0]["verdict"] == "medium"
    assert audits[0]["decision"] == "ask"


async def test_high_verdict_denies_without_approval() -> None:
    """high 评级映射为 deny，不进入审批，并写审计。"""
    reply = json.dumps({"verdict": "high", "reason": "删除数据不可逆"}, ensure_ascii=False)
    llm = _FakeLLM([reply])
    audits: list[dict[str, Any]] = []
    hook = AutoReviewHook(_runtime(llm, on_audit=audits.append))
    nxt = _NextRecorder()

    outcome = await hook(_request(), nxt)

    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.source == "auto-review"
    assert outcome.reason == "删除数据不可逆"
    assert outcome.display_reason == "自动评审：删除数据不可逆"
    assert outcome.verdict == "high"
    assert outcome.model == "review-fast-model"
    assert outcome.latency_ms >= 0
    assert outcome.error is None
    assert nxt.calls == 0
    assert audits[0]["verdict"] == "high"
    assert audits[0]["decision"] == "deny"
    message = gate_denied_message("run_command", outcome)
    assert "自动评审拒绝执行（verdict=high）" in message
    assert "删除数据不可逆" in message


async def test_read_only_short_circuits_without_llm_or_audit() -> None:
    """只读工具不调用 LLM、不写评审审计，直接继续 call_next。"""
    llm = _FakeLLM([json.dumps({"verdict": "high", "reason": "不应被调用"})])
    audits: list[dict[str, Any]] = []
    hook = AutoReviewHook(_runtime(llm, on_audit=audits.append))
    nxt = _NextRecorder()

    outcome = await hook(_request(read_only=True), nxt)

    assert outcome.decision is ToolGateDecision.ALLOW
    assert nxt.calls == 1
    assert llm.calls == []
    assert audits == []


async def test_unavailable_reviewer_fails_closed() -> None:
    """llm=None 时评审器不可用，返回 high 且带非空 error；门控为 deny。"""
    result = await review_tool_call(_runtime(None), _request())
    assert result.verdict is AutoReviewVerdict.HIGH
    assert result.error
    assert "不可用" in result.reason

    audits: list[dict[str, Any]] = []
    hook = AutoReviewHook(_runtime(None, on_audit=audits.append))
    nxt = _NextRecorder()
    outcome = await hook(_request(), nxt)

    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.verdict == "high"
    assert outcome.error
    assert outcome.reason
    assert nxt.calls == 0
    assert "自动评审不可用" in gate_denied_message("run_command", outcome)
    assert audits[0]["verdict"] == "high"
    assert audits[0]["decision"] == "deny"
    assert audits[0]["error"]


async def test_timeout_fails_closed() -> None:
    """评审超时时返回 high + 超时 error，门控为 deny。"""
    reply = json.dumps({"verdict": "low", "reason": "看起来安全"}, ensure_ascii=False)
    llm = _FakeLLM([reply], delay=0.5)
    audits: list[dict[str, Any]] = []
    hook = AutoReviewHook(_runtime(llm, timeout_seconds=0.05, on_audit=audits.append))
    nxt = _NextRecorder()

    outcome = await hook(_request(), nxt)

    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.verdict == "high"
    assert outcome.error is not None
    assert "超时" in (outcome.reason or "")
    assert nxt.calls == 0
    assert audits[0]["verdict"] == "high"
    assert audits[0]["decision"] == "deny"
    assert audits[0]["error"]


async def test_llm_exception_fails_closed() -> None:
    """评审 LLM 抛异常时返回 high + 异常信息，门控为 deny。"""
    llm = _FakeLLM([], error=RuntimeError("upstream boom"))
    audits: list[dict[str, Any]] = []
    hook = AutoReviewHook(_runtime(llm, on_audit=audits.append))
    nxt = _NextRecorder()

    outcome = await hook(_request(), nxt)

    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.verdict == "high"
    assert outcome.error is not None
    assert "RuntimeError" in outcome.error
    assert "upstream boom" in outcome.error
    assert nxt.calls == 0
    assert audits[0]["verdict"] == "high"
    assert audits[0]["decision"] == "deny"
    assert audits[0]["error"] == outcome.error


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        json.dumps({"verdict": "critical", "reason": "越界评级"}),
        json.dumps({"verdict": "low"}),
        json.dumps({"verdict": "low", "reason": "ok", "extra": 1}),
    ],
)
async def test_invalid_output_fails_closed(reply: str) -> None:
    """非法 JSON、非法 verdict 或缺字段都 fail-closed 为 high，不返回 low/medium。"""
    llm = _FakeLLM([reply])
    runtime = _runtime(llm, max_attempts=1)

    result = await review_tool_call(runtime, _request())

    assert result.verdict is AutoReviewVerdict.HIGH
    assert result.error
    assert result.latency_ms >= 0


async def test_structured_error_still_records_usage() -> None:
    """结构化输出失败时尽量取到 StructuredOutputError.usage 并触发回调。"""
    seen: list[tuple[TokenUsage, str | None, int]] = []
    usage = TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    llm = _FakeLLM(["not json"], usage=usage)
    runtime = _runtime(llm, on_usage=lambda u, m, ms: seen.append((u, m, ms)))

    result = await review_tool_call(runtime, _request())

    assert result.verdict is AutoReviewVerdict.HIGH
    assert len(seen) == 1
    assert seen[0][0].total_tokens == 15
    assert seen[0][1] == "review-fast-model"
    assert seen[0][2] >= 0


async def test_on_usage_callback_receives_usage_and_errors_are_ignored() -> None:
    """合法评审触发 on_usage；回调抛异常被忽略，不影响评审结果。"""
    seen: list[tuple[TokenUsage, str | None, int]] = []
    reply = json.dumps({"verdict": "low", "reason": "只读查询"}, ensure_ascii=False)
    usage = TokenUsage(prompt_tokens=30, completion_tokens=10, total_tokens=40)
    llm = _FakeLLM([reply], usage=usage)
    runtime = _runtime(llm, on_usage=lambda u, m, ms: seen.append((u, m, ms)))

    result = await review_tool_call(runtime, _request())

    assert result.verdict is AutoReviewVerdict.LOW
    assert result.error is None
    assert len(seen) == 1
    assert seen[0][0].total_tokens == 40
    assert seen[0][1] == "review-fast-model"
    assert seen[0][2] >= 0

    def boom_usage(usage: TokenUsage, model: str | None, latency_ms: int) -> None:
        del usage, model, latency_ms
        raise RuntimeError("telemetry down")

    llm_again = _FakeLLM([reply])
    result_again = await review_tool_call(_runtime(llm_again, on_usage=boom_usage), _request())
    assert result_again.verdict is AutoReviewVerdict.LOW
    assert result_again.error is None


@pytest.mark.parametrize(
    ("verdict", "expected_decision"),
    [("low", "allow"), ("medium", "ask"), ("high", "deny")],
)
async def test_audit_failure_fails_closed_for_every_verdict(
    verdict: str, expected_decision: str
) -> None:
    """审计写入失败时任何评级（含 low）都返回 deny，且不继续 call_next。"""
    attempted: list[dict[str, Any]] = []

    def broken_audit(event: dict[str, Any]) -> None:
        attempted.append(event)
        raise RuntimeError("disk full")

    reply = json.dumps({"verdict": verdict, "reason": "测试"}, ensure_ascii=False)
    hook = AutoReviewHook(_runtime(_FakeLLM([reply]), on_audit=broken_audit))
    nxt = _NextRecorder()

    outcome = await hook(_request(), nxt)

    assert attempted[0]["verdict"] == verdict
    assert attempted[0]["decision"] == expected_decision
    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.source == "auto-review"
    assert outcome.verdict == verdict
    assert outcome.error == "auto-review audit write failed: disk full"
    assert "审计写入失败" in (outcome.reason or "")
    assert nxt.calls == 0


async def test_audit_reason_truncated_to_500_chars() -> None:
    """审计事件里的 reason 截断到 500 字符，结果对象保留完整理由。"""
    long_reason = "长" * 600
    reply = json.dumps({"verdict": "high", "reason": long_reason}, ensure_ascii=False)
    audits: list[dict[str, Any]] = []
    hook = AutoReviewHook(_runtime(_FakeLLM([reply]), on_audit=audits.append))

    outcome = await hook(_request(), _NextRecorder())

    assert outcome.decision is ToolGateDecision.DENY
    assert outcome.reason == long_reason
    assert len(audits[0]["reason"]) == 500
    assert audits[0]["reason"].endswith("…")


async def test_prompt_payload_contains_context_and_truncates_arguments() -> None:
    """发给评审器的消息包含权限/模式/升权/可写根上下文，参数截断且 schema 正确。"""
    long_args = '{"command": "' + "x" * 5000 + '"}'
    reply = json.dumps({"verdict": "low", "reason": "查询"}, ensure_ascii=False)
    llm = _FakeLLM([reply])
    request = _request(
        tool_name="write_file",
        tool_source="mcp",
        arguments=long_args,
        permission=PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ASK),
        effective_mode=SandboxMode.DANGER_FULL_ACCESS,
        escalation_target=SandboxMode.DANGER_FULL_ACCESS,
        requested_writable_roots=("/tmp/out", "/var/tmp/out"),
    )

    result = await review_tool_call(_runtime(llm), request)

    assert result.verdict is AutoReviewVerdict.LOW
    assert len(llm.calls) == 1
    messages = llm.calls[0]
    assert messages[0]["role"] == "system"
    system_text = messages[0]["content"]
    assert "不可信" in system_text
    assert "JSON" in system_text
    assert messages[1]["role"] == "user"
    user_text = messages[1]["content"]
    payload = json.loads(user_text.split("\n", 1)[1])
    assert payload["tool_name"] == "write_file"
    assert payload["tool_source"] == "mcp"
    assert payload["agent"] == "main"
    assert payload["permission"] == {
        "preset": "workspace-write",
        "sandbox": "workspace-write",
        "approval": "ask",
    }
    assert payload["effective_mode"] == "danger-full-access"
    assert payload["escalation_target"] == "danger-full-access"
    assert payload["requested_writable_roots"] == ["/tmp/out", "/var/tmp/out"]
    assert len(payload["arguments"]) <= MAX_AUTO_REVIEW_ARGUMENTS_CHARS
    assert payload["arguments"].startswith('{"command": "')
    assert payload["arguments"].endswith("…")

    fmt = llm.response_formats[0]
    assert fmt["type"] == "json_schema"
    schema = fmt["json_schema"]["schema"]
    assert schema["properties"]["verdict"]["enum"] == ["low", "medium", "high"]
    assert schema["properties"]["reason"]["type"] == "string"
    assert schema["required"] == ["verdict", "reason"]
    assert schema["additionalProperties"] is False
