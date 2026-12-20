"""审批相关的单元测试：结果枚举、应答者链、审计事件与终端应答者。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from xsgent.agent.approval import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalResponder,
    ApprovalService,
    format_tool_call,
    terminal_responder,
)
from xsgent.agent.permissions import (
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
)
from xsgent.agent.session import Session, SessionError, SessionStore
from xsgent.llm import ToolCall


def _session(tmp_path: Path, permission: PermissionState | None = None) -> Session:
    """带临时存储的会话，方便检查审计事件。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    if permission is not None:
        session.permission = permission
    return session


def _events(session: Session) -> list[dict[str, Any]]:
    """读取会话文件里的全部事件。"""
    assert session.path is not None
    return [
        json.loads(line)
        for line in session.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _responder(outcome: ApprovalOutcome | None) -> ApprovalResponder:
    """返回固定结果的应答者。"""

    async def respond(request: ApprovalRequest) -> ApprovalOutcome | None:
        return outcome

    return respond


class RecordingResponder:
    """记录收到的请求，并按顺序返回预设结果；用完后返回 None。"""

    def __init__(self, outcomes: list[ApprovalOutcome | None]) -> None:
        self.requests: list[ApprovalRequest] = []
        self._outcomes = iter(outcomes)

    async def __call__(self, request: ApprovalRequest) -> ApprovalOutcome | None:
        self.requests.append(request)
        return next(self._outcomes, None)


def test_format_tool_call_readable() -> None:
    """工具名和参数被格式化成一行可读文本。"""
    call = ToolCall(id="c1", name="read_file", arguments='{"path": "a.txt"}')
    assert format_tool_call(call) == 'read_file {"path": "a.txt"}'


def test_format_tool_call_truncates_long_arguments() -> None:
    """很长的参数只显示开头，避免刷屏。"""
    long_args = '{"content": "' + "x" * 2000 + '"}'
    text = format_tool_call(ToolCall(id="c1", name="write_file", arguments=long_args))
    assert text.startswith("write_file ")
    assert "已截断" in text
    assert len(text) < 1000


def test_format_tool_call_keeps_invalid_json() -> None:
    """参数不是合法 JSON 时原样显示，交给后面的校验报错。"""
    call = ToolCall(id="c1", name="read_file", arguments="{broken")
    assert format_tool_call(call) == "read_file {broken"


def test_create_request_fields(tmp_path: Path) -> None:
    """服务为每次请求发新的 request_id，其余字段原样带入。"""
    session = _session(tmp_path)
    service = ApprovalService(session)
    first = service.create_request(
        tool_name="run_command",
        call_id="c1",
        reason="需要写工作区外",
        display_reason="构建目录",
        requested_mode=SandboxMode.DANGER_FULL_ACCESS,
    )
    second = service.create_request(tool_name="write_file")

    assert first.request_id.startswith("apr_")
    assert first.request_id != second.request_id
    assert first.session_id == session.id
    assert first.tool_name == "run_command"
    assert first.call_id == "c1"
    assert first.reason == "需要写工作区外"
    assert first.display_reason == "构建目录"
    assert first.requested_mode is SandboxMode.DANGER_FULL_ACCESS
    assert first.agent == "main"


async def test_allowed_once_and_audit_pair(tmp_path: Path) -> None:
    """allowed-once 只允许一次；asked/decided 按 request_id 配对且不进消息历史。"""
    session = _session(tmp_path)
    responder = RecordingResponder([ApprovalOutcome.ALLOWED_ONCE])
    service = ApprovalService(session, [responder])
    service.begin_turn()

    request = service.create_request(tool_name="write_file", call_id="c1")
    outcome = await service.request(request)

    assert outcome is ApprovalOutcome.ALLOWED_ONCE
    assert [r.request_id for r in responder.requests] == [request.request_id]
    events = _events(session)
    asked = [e for e in events if e["type"] == "approval/asked"]
    decided = [e for e in events if e["type"] == "approval/decided"]
    assert len(asked) == len(decided) == 1
    assert asked[0]["request_id"] == decided[0]["request_id"] == request.request_id
    assert asked[0]["tool"] == "write_file"
    assert asked[0]["call_id"] == "c1"
    assert decided[0]["outcome"] == "allowed-once"
    assert "at" in asked[0] and "at" in decided[0]
    # 审计事件不进入模型 transcript
    assert session.messages == []


@pytest.mark.parametrize(
    "outcome",
    [
        ApprovalOutcome.REJECTED,
        ApprovalOutcome.CANCELLED,
        ApprovalOutcome.UNAVAILABLE,
    ],
)
async def test_non_allowed_outcomes_are_audited(
    tmp_path: Path, outcome: ApprovalOutcome
) -> None:
    """除 allowed-once 外的结果都原样返回并留下 decided 记录。"""
    session = _session(tmp_path)
    service = ApprovalService(session, [_responder(outcome)])
    service.begin_turn()
    request = service.create_request(tool_name="write_file")

    assert await service.request(request) is outcome
    events = _events(session)
    decided = [e for e in events if e["type"] == "approval/decided"]
    assert decided[-1]["outcome"] == outcome.value


async def test_never_policy_rejects_without_dispatching(tmp_path: Path) -> None:
    """approval=never 在应答者分发前直接拒绝，并仍写审计对。"""
    session = _session(
        tmp_path,
        PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER),
    )

    async def should_not_be_called(request: ApprovalRequest) -> ApprovalOutcome:
        raise AssertionError("never 策略不应该询问应答者")

    service = ApprovalService(session, [should_not_be_called])
    service.begin_turn()
    request = service.create_request(tool_name="write_file")

    assert await service.request(request) is ApprovalOutcome.REJECTED
    events = _events(session)
    asked = [e for e in events if e["type"] == "approval/asked"]
    decided = [e for e in events if e["type"] == "approval/decided"]
    assert asked[-1]["request_id"] == decided[-1]["request_id"] == request.request_id
    assert decided[-1]["outcome"] == "rejected"


async def test_no_responder_is_unavailable(tmp_path: Path) -> None:
    """没有任何应答者时 fail-closed 为 unavailable。"""
    session = _session(tmp_path)
    service = ApprovalService(session)
    service.begin_turn()
    request = service.create_request(tool_name="run_command")

    assert await service.request(request) is ApprovalOutcome.UNAVAILABLE
    events = _events(session)
    decided = [e for e in events if e["type"] == "approval/decided"]
    assert decided[-1]["outcome"] == "unavailable"


async def test_responder_chain_passes_on_none(tmp_path: Path) -> None:
    """返回 None 的应答者不负责，继续询问下一个；第一个给出结果的占位。"""
    session = _session(tmp_path)
    first = RecordingResponder([None])
    second = RecordingResponder([ApprovalOutcome.ALLOWED_ONCE])
    third = RecordingResponder([ApprovalOutcome.REJECTED])
    service = ApprovalService(session, [first, second, third])
    service.begin_turn()
    request = service.create_request(tool_name="write_file")

    assert await service.request(request) is ApprovalOutcome.ALLOWED_ONCE
    assert len(first.requests) == len(second.requests) == 1
    assert third.requests == []


async def test_responder_exception_is_unavailable(tmp_path: Path) -> None:
    """应答者抛异常时 fail-closed 为 unavailable，不继续询问后续应答者。"""
    session = _session(tmp_path)

    async def broken(request: ApprovalRequest) -> ApprovalOutcome:
        raise RuntimeError("boom")

    later = RecordingResponder([ApprovalOutcome.ALLOWED_ONCE])
    service = ApprovalService(session, [broken, later])
    service.begin_turn()

    assert await service.request(service.create_request(tool_name="write_file")) is (
        ApprovalOutcome.UNAVAILABLE
    )
    assert later.requests == []


async def test_responder_invalid_return_is_unavailable(tmp_path: Path) -> None:
    """应答者返回不在封闭枚举里的值时归一化为 unavailable。"""
    session = _session(tmp_path)

    async def rogue(request: ApprovalRequest) -> Any:
        return "allowed-once"  # 字符串不是 ApprovalOutcome

    service = ApprovalService(session, [rogue])
    service.begin_turn()

    assert await service.request(service.create_request(tool_name="write_file")) is (
        ApprovalOutcome.UNAVAILABLE
    )


async def test_request_outside_turn_is_unavailable_without_events(tmp_path: Path) -> None:
    """回合没有打开时不询问、不写审计事件，直接拒绝。"""
    session = _session(tmp_path)
    responder = RecordingResponder([ApprovalOutcome.ALLOWED_ONCE])
    service = ApprovalService(session, [responder])
    request = service.create_request(tool_name="write_file")

    assert await service.request(request) is ApprovalOutcome.UNAVAILABLE
    assert responder.requests == []
    assert not any(
        event.get("type", "").startswith("approval/") for event in _events(session)
    )


async def test_cancellation_writes_decided_cancelled(tmp_path: Path) -> None:
    """等待应答者时任务被取消：写 decided(cancelled) 后继续传播取消。"""
    session = _session(tmp_path)
    started = asyncio.Event()

    async def blocking(request: ApprovalRequest) -> ApprovalOutcome:
        started.set()
        await asyncio.Event().wait()  # 永远等待，直到任务被取消
        return ApprovalOutcome.ALLOWED_ONCE

    service = ApprovalService(session, [blocking])
    service.begin_turn()
    request = service.create_request(tool_name="run_command")
    task = asyncio.create_task(service.request(request))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    decided = [e for e in _events(session) if e["type"] == "approval/decided"]
    assert decided[-1]["request_id"] == request.request_id
    assert decided[-1]["outcome"] == "cancelled"


async def test_asked_audit_failure_prevents_dispatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """asked 审计写不进去时不分发应答者，也不返回允许。"""
    session = _session(tmp_path)

    def fail(event: dict[str, Any]) -> None:
        raise SessionError("disk full")

    monkeypatch.setattr(session, "append_audit_event", fail)
    responder = RecordingResponder([ApprovalOutcome.ALLOWED_ONCE])
    service = ApprovalService(session, [responder])
    service.begin_turn()

    assert await service.request(service.create_request(tool_name="write_file")) is (
        ApprovalOutcome.UNAVAILABLE
    )
    assert responder.requests == []


async def test_decided_audit_failure_turns_allow_into_unavailable(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """decided 写不进去时，原本的 allowed-once 必须降级为 unavailable。"""
    session = _session(tmp_path)
    seen: list[dict[str, Any]] = []

    def fail_on_decided(event: dict[str, Any]) -> None:
        seen.append(event)
        if event.get("type") == "approval/decided":
            raise SessionError("disk full")

    monkeypatch.setattr(session, "append_audit_event", fail_on_decided)
    service = ApprovalService(session, [_responder(ApprovalOutcome.ALLOWED_ONCE)])
    service.begin_turn()

    assert await service.request(service.create_request(tool_name="write_file")) is (
        ApprovalOutcome.UNAVAILABLE
    )
    assert any(event.get("type") == "approval/asked" for event in seen)


async def test_terminal_responder_maps_confirm_result(monkeypatch: Any) -> None:
    """终端应答者把 click.confirm 的 y/N 映射为 allowed-once/rejected。"""
    responder = terminal_responder()
    request = ApprovalRequest(
        request_id="apr_test", session_id="s", tool_name="write_file", call_id="c1"
    )

    monkeypatch.setattr(click, "confirm", lambda *args, **kwargs: True)
    assert await responder(request) is ApprovalOutcome.ALLOWED_ONCE

    monkeypatch.setattr(click, "confirm", lambda *args, **kwargs: False)
    assert await responder(request) is ApprovalOutcome.REJECTED


async def test_terminal_responder_denies_when_input_closed(monkeypatch: Any) -> None:
    """标准输入不可用时（click.Abort）返回 unavailable，不阻塞、不执行工具。"""

    def abort(*args: Any, **kwargs: Any) -> bool:
        raise click.Abort()

    monkeypatch.setattr(click, "confirm", abort)
    responder = terminal_responder()
    request = ApprovalRequest(
        request_id="apr_test", session_id="s", tool_name="write_file", call_id="c1"
    )
    assert await responder(request) is ApprovalOutcome.UNAVAILABLE


async def test_terminal_responder_prompt_mentions_escalation(monkeypatch: Any) -> None:
    """升权提示要包含目标模式和理由。"""
    prompts: list[str] = []

    def fake_confirm(prompt: str, *args: Any, **kwargs: Any) -> bool:
        prompts.append(prompt)
        return False

    monkeypatch.setattr(click, "confirm", fake_confirm)
    responder = terminal_responder()
    request = ApprovalRequest(
        request_id="apr_test",
        session_id="s",
        tool_name="run_command",
        call_id="c1",
        reason="构建需要",
        display_reason="构建目录",
        requested_mode=SandboxMode.DANGER_FULL_ACCESS,
    )
    await responder(request)

    assert "danger-full-access" in prompts[0]
    assert "构建目录" in prompts[0]


def test_terminal_responder_reads_terminal_input(monkeypatch: Any) -> None:
    """用 CliRunner 模拟用户输入 n，确认会得到 rejected。"""
    responder = terminal_responder()
    request = ApprovalRequest(
        request_id="apr_test", session_id="s", tool_name="write_file", call_id="c1"
    )

    def fake_command() -> None:
        outcome = asyncio.run(responder(request))
        assert outcome is not None
        click.echo(outcome.value.upper())

    result = CliRunner().invoke(click.command()(fake_command), input="n\n")
    assert result.exit_code == 0
    assert "REJECTED" in result.output
    assert "ALLOWED-ONCE" not in result.output
