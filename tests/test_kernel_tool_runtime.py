"""ToolRuntime 核心单元测试：双状态短路、写失效与确定性错误分类。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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
