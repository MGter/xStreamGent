"""ToolRuntime 核心单元测试：双状态短路、写失效与确定性错误分类。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from _runtime_factories import make_agent

from xsgent.agent.approval import ApprovalService
from xsgent.agent.kernel import SecurityGate, ToolRuntime, WorkspaceState
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import SessionStore
from xsgent.agent.telemetry import ReasonCode, ToolExecMeta, ToolStatus
from xsgent.agent.tools import ToolError, build_default_registry
from xsgent.llm import ToolCall


class _FakeExecutor:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []

    async def execute(self, name: str, arguments: str, **kwargs: Any) -> str:
        self.calls.append((name, arguments))
        return str(self._handler(name, arguments, kwargs))


async def test_tool_runtime_short_circuit_respects_dual_state_and_write_invalidation(
    tmp_path: Path,
) -> None:
    """磁盘未变且仍在上下文时短路；上下文已淘汰或文件被写后重新执行。"""
    f = tmp_path / "demo.py"
    f.write_text("x = 1\ny = 2\n", encoding="utf-8")

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    registry = build_default_registry(tmp_path)
    ws = WorkspaceState(root=tmp_path, tracker=registry.files)
    sec = SecurityGate(
        approval_service=ApprovalService(session, []),
        permission_rules=(),
        workspace_root=tmp_path,
    )
    runtime = ToolRuntime(workspace=ws, security=sec)
    calls: list[str] = []

    class CountingExecutor:
        context = registry.context

        async def execute(self, name: str, arguments: str, **kwargs: Any) -> str:
            calls.append(name)
            return await registry.execute(name, arguments, **kwargs)

    executor = CountingExecutor()

    call1 = ToolCall(id="c1", name="read_file", arguments=json.dumps({"path": "demo.py"}))
    res1 = await runtime.execute_tool_call(
        call1,
        session=session,
        mode=SandboxMode.WORKSPACE_WRITE,
        executor=executor,
        is_in_context=lambda _: True,
    )
    assert "x = 1" in res1
    assert len(calls) == 1

    # 1. disk_valid=True, in_context=True -> 短路命中，不调 executor
    meta_hit = ToolExecMeta()
    call2 = ToolCall(id="c2", name="read_file", arguments=json.dumps({"path": "demo.py"}))
    res2 = await runtime.execute_tool_call(
        call2,
        session=session,
        mode=SandboxMode.WORKSPACE_WRITE,
        executor=executor,
        meta=meta_hit,
        is_in_context=lambda cid: cid == "c1",
    )
    assert "未重复读取" in res2
    assert meta_hit.status is ToolStatus.DEDUP_HIT
    assert meta_hit.reason_code is ReasonCode.READ_DEDUP_HIT
    assert len(calls) == 1

    # 2. disk_valid=True, in_context=False（已被压缩淘汰）-> 必须重新读取
    call3 = ToolCall(id="c3", name="read_file", arguments=json.dumps({"path": "demo.py"}))
    res3 = await runtime.execute_tool_call(
        call3,
        session=session,
        mode=SandboxMode.WORKSPACE_WRITE,
        executor=executor,
        is_in_context=lambda _: False,
    )
    assert "x = 1" in res3
    assert len(calls) == 2


async def test_tool_runtime_classifies_tool_error_and_unexpected_exception(tmp_path: Path) -> None:
    """ToolError 与未预期异常均稳定转换为结构化错误与遥测状态。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    runtime = ToolRuntime(
        workspace=WorkspaceState(root=tmp_path),
        security=SecurityGate(
            approval_service=ApprovalService(session, []),
            permission_rules=(),
            workspace_root=tmp_path,
        ),
    )

    def _raise_tool_err(name: str, args: str, kw: Any) -> str:
        raise ToolError("文件不存在：missing.py")

    meta_te = ToolExecMeta()
    msg_te = await runtime.execute_tool_call(
        ToolCall(id="e1", name="read_file", arguments=json.dumps({"path": "missing.py"})),
        session=session,
        mode=SandboxMode.WORKSPACE_WRITE,
        executor=_FakeExecutor(_raise_tool_err),
        meta=meta_te,
    )
    assert msg_te.startswith("错误：文件不存在")
    assert meta_te.status is not ToolStatus.OK

    def _raise_boom(name: str, args: str, kw: Any) -> str:
        raise RuntimeError("boom")

    meta_ex = ToolExecMeta()
    msg_ex = await runtime.execute_tool_call(
        ToolCall(id="e2", name="read_file", arguments=json.dumps({"path": "a.py"})),
        session=session,
        mode=SandboxMode.WORKSPACE_WRITE,
        executor=_FakeExecutor(_raise_boom),
        meta=meta_ex,
    )
    assert "RuntimeError" in msg_ex
    assert meta_ex.status is ToolStatus.FAILED
    assert meta_ex.reason_code is ReasonCode.TOOL_EXCEPTION


async def test_structured_real_writes_and_safe_preconditions(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path)
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    runtime = ToolRuntime(
        workspace=WorkspaceState(root=tmp_path, tracker=registry.files),
        security=SecurityGate(
            approval_service=ApprovalService(session, []),
            permission_rules=(),
            workspace_root=tmp_path,
        ),
    )

    async def call(name: str, args: dict[str, Any], cid: str):
        return await runtime.execute_tool_call_structured(
            ToolCall(cid, name, json.dumps(args)), session=session,
            mode=SandboxMode.WORKSPACE_WRITE, executor=registry,
            is_in_context=lambda _: True,
        )

    path = tmp_path / "app.py"
    path.write_text("x = 1\n", encoding="utf-8")
    read = await call("read_file", {"path": "app.py"}, "r1")
    assert read.status is ToolStatus.OK and read.changed_paths == ()
    dedup = await call("read_file", {"path": "app.py"}, "r2")
    assert dedup.status is ToolStatus.DEDUP_HIT and dedup.evidence == ("read_dedup:r1",)
    path.write_text("x = 22\n", encoding="utf-8")
    stale = await call(
        "edit_file", {"path": "app.py", "old_string": "x = 22", "new_string": "x = 3"}, "e1"
    )
    assert stale.status is ToolStatus.FAILED and stale.next_action == "reread"
    assert stale.changed_paths == ()
    await call("read_file", {"path": "app.py"}, "r3")
    invalid = await call("edit_file", {"path": "app.py"}, "e2")
    assert invalid.reason_code is ReasonCode.INVALID_ARGS and invalid.next_action == "retry"
    edit = await call(
        "edit_file", {"path": "app.py", "old_string": "x = 22", "new_string": "x = 3"}, "e3"
    )
    assert edit.ok and edit.changed_paths == ("app.py",) and edit.next_action == "verify"
    assert path.read_text(encoding="utf-8") == "x = 3\n"
    duplicate = await call("write_file", {"path": "app.py", "content": "x = 3\n"}, "w1")
    assert duplicate.ok and duplicate.changed_paths == ()
    new = await call("write_file", {"path": "new.py", "content": "y = 1\n"}, "w2")
    assert new.ok and new.changed_paths == ("new.py",)


async def test_structured_nonzero_and_timeout_never_become_success_or_retry(tmp_path: Path) -> None:
    from xsgent.agent.tools import CURRENT_TELEMETRY

    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    runtime = ToolRuntime(
        workspace=WorkspaceState(root=tmp_path),
        security=SecurityGate(approval_service=ApprovalService(session, []),
                              permission_rules=(), workspace_root=tmp_path),
    )

    def nonzero(name: str, arguments: str, kw: Any) -> str:
        meta = CURRENT_TELEMETRY.get()
        assert meta is not None
        meta.ensure_cmd("pytest").exit_code = 1
        return "退出码：1\n失败"

    def timed_out(name: str, arguments: str, kw: Any) -> str:
        meta = CURRENT_TELEMETRY.get()
        assert meta is not None
        meta.ensure_cmd("pytest").timed_out = True
        return "命令超时"

    for handler, expected in [(nonzero, ToolStatus.FAILED), (timed_out, ToolStatus.TIMEOUT)]:
        result = await runtime.execute_tool_call_structured(
            ToolCall("c", "run_command", '{"command":"pytest"}'), session=session,
            mode=SandboxMode.WORKSPACE_WRITE, executor=_FakeExecutor(handler),
        )
        assert result.status is expected
        assert not result.ok and not result.recoverable and result.next_action == "stop"


async def test_verify_preserves_execution_coverage_and_verdict_independently(
    tmp_path: Path, monkeypatch,
) -> None:
    from xsgent.agent.toolchain import tools as verify_tools
    from xsgent.agent.toolchain.contract import Coverage, ExecutionResult, ExecutionState, Verdict

    registry = build_default_registry(tmp_path)
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    runtime = ToolRuntime(
        workspace=WorkspaceState(root=tmp_path, tracker=registry.files),
        security=SecurityGate(approval_service=ApprovalService(session, []),
                              permission_rules=(), workspace_root=tmp_path),
    )
    expected = ExecutionResult(
        kind="verify", snapshot="test", execution=ExecutionState.COMPLETED,
        coverage=Coverage.PARTIAL, verdict=Verdict.UNKNOWN, evidence_ref="out-17",
    )

    async def fake_verify(request, context):
        return expected

    monkeypatch.setattr(verify_tools, "run_verify", fake_verify)
    result = await runtime.execute_tool_call_structured(
        ToolCall("v", "verify", "{}"), session=session,
        mode=SandboxMode.WORKSPACE_WRITE, executor=registry,
    )
    assert result.ok  # invocation completed, not a verification pass
    assert result.verification_execution == "completed"
    assert result.verification_coverage == "partial"
    assert result.verification_verdict == "unknown"
    assert result.evidence == ("out-17",)
    assert result.changed_paths == ()

    expected.verdict = Verdict.ISSUES_FOUND
    expected.coverage = Coverage.COMPLETE
    result = await runtime.execute_tool_call_structured(
        ToolCall("v2", "verify", "{}"), session=session,
        mode=SandboxMode.WORKSPACE_WRITE, executor=registry,
    )
    assert result.ok and result.verification_verdict == "issues_found"

async def test_agent_settlement_uses_structured_status_not_command_text(
    tmp_path: Path, monkeypatch,
) -> None:
    from dataclasses import replace
    from typing import cast

    from xsgent.agent.loop import RepeatGuard
    from xsgent.agent.settlement import ToolBatchSettlement, ToolCallState
    from xsgent.agent.tools import ToolContext
    from xsgent.llm import LLM

    registry = build_default_registry(tmp_path)

    async def run_failed(args: Any, context: ToolContext) -> str:
        assert context.telemetry is not None
        context.telemetry.ensure_cmd(args.command).exit_code = 1
        return "退出码：1\n测试失败"

    tools = {tool.name: tool for tool in registry.list_tools()}
    tools["run_command"] = replace(tools["run_command"], handler=run_failed)
    registry.replace_tools(tools)
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    agent = make_agent(
        llm=cast(LLM, object()), registry=registry,
        approval_service=ApprovalService(session, []), branch_router_enabled=False,
    )
    states: list[ToolCallState | None] = []
    original = ToolBatchSettlement.mark_finished

    def capture(self, index, result, *, state=None):
        states.append(state)
        return original(self, index, result, state=state)

    monkeypatch.setattr(ToolBatchSettlement, "mark_finished", capture)
    try:
        results = await agent._run_tool_batch(
            [ToolCall("command", "run_command", '{"command":"pytest"}')],
            session, RepeatGuard(),
        )
        assert results[0].status is ToolStatus.FAILED
        assert results[0].output.startswith("退出码：1")
        assert states == [ToolCallState.FAILED]
    finally:
        await agent.aclose()

async def test_text_compatibility_entry_normalizes_command_failure_before_return(
    tmp_path: Path,
) -> None:
    from xsgent.agent.settlement import ToolCallState, terminal_state_for_status
    from xsgent.agent.tools import CURRENT_TELEMETRY

    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    runtime = ToolRuntime(
        workspace=WorkspaceState(root=tmp_path),
        security=SecurityGate(approval_service=ApprovalService(session, []),
                              permission_rules=(), workspace_root=tmp_path),
    )

    def nonzero(name: str, arguments: str, kw: Any) -> str:
        meta = CURRENT_TELEMETRY.get()
        assert meta is not None
        meta.ensure_cmd("pytest").exit_code = 1
        return "退出码：1\n失败"

    meta = ToolExecMeta()
    text = await runtime.execute_tool_call(
        ToolCall("failure", "run_command", '{"command":"pytest"}'),
        session=session, mode=SandboxMode.WORKSPACE_WRITE, executor=_FakeExecutor(nonzero),
        meta=meta,
    )
    assert text.startswith("退出码：1")
    assert meta.status is ToolStatus.FAILED
    assert terminal_state_for_status(meta.status) is ToolCallState.FAILED
    assert terminal_state_for_status(ToolStatus.DENIED) is ToolCallState.DENIED
    assert terminal_state_for_status(ToolStatus.CANCELLED) is ToolCallState.CANCELLED
