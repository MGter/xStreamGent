"""Harness 故障注入（Fault Injection）评测套件。

使用 Fake LLM、真实内置工具/运行时与临时工作区，低成本且确定性地覆盖 15 类真实故障：
1. 首字前断流自动重试成功 vs 已产出部分内容后断流报错不误判完成；
2. 工具参数 JSON 损坏 / 截断（finish_reason="length" 与非法 JSON）绝不执行副作用工具并恢复或中止；
3. 文件未读先写（FILE_UNREAD_BEFORE_WRITE）与外部修改（FILE_STALE_MTIME）拒绝覆盖并附带行号预览；
4. 权限审批拒绝后绝不执行被拒工具，并正确回传拒绝结果给模型与记录审计事件；
5. 重复调用保护（RepeatGuard）连续触发警告与止损；
6. 后台验证任务失败（bg_job/completed exit_code != 0）与管道掩盖失败（| tail）均被准确检出；
7. Swarm 否定验收（"未验收通过" / "do not approve" / 未调用 task_review）绝不自动放行；
8. 任务中途取消（asyncio.CancelledError）后正确收尾且不遗留失控后台任务；
9. 上下文压缩触发后保留关键目标/约束并继续完成，以及子代理连续无进展压缩止损；
10. 只解释不修改任务：校验工作区文件在执行前后完全零变更（git status clean / 内容哈希一致）；
11. 磁盘写满（ENOSPC）：write_file 返回清晰错误并优雅恢复，会话落盘封装为 SessionError；
12. 进程级信号触发回合取消：运行中命令及其子进程树被回收且回合记为 cancelled；
13. 运行中 MCP 断线降级：首步可用、第二步断开后记录 MCP_TOOL_ERROR/MCP_DISCONNECTED 并降级完成；
14. 端到端工具超时恢复：run_command 首次超时记为 COMMAND_TIMEOUT，下一步调整方案成功完成；
15. 沙箱拒绝后的任务续跑：写工作区外路径触发 SANDBOX_DENIED 后改用合法替代路径继续完成。
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from _runtime_factories import make_agent, make_branch_engine
from openai import APIConnectionError, AsyncOpenAI
from pydantic import BaseModel, SecretStr

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.background import JobManager
from xsgent.agent.branch import BranchSpec, BranchTurnResult
from xsgent.agent.loop import (
    MAX_SUBAGENT_STALL_COMPACTIONS,
    REPEAT_STOP_AT,
    REPEAT_WARN_AT,
    Agent,
    AgentError,
)
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import ConfinedArgv, SandboxProvider
from xsgent.agent.session import Session, SessionError, SessionStore
from xsgent.agent.telemetry import detect_masked_verify_failure
from xsgent.agent.tools import Tool, ToolRegistry, build_default_registry
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.config import McpServerConfig, Settings
from xsgent.extensions.mcp_client import (
    McpManager,
    McpServerState,
    McpToolInfo,
    sanitize_tool_name,
)
from xsgent.llm import (
    LLM,
    AssistantTurn,
    LLMError,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)

# ---------- 公共测试替身 ----------


def _chunk(content: str | None = None, *, finish_reason: str | None = None) -> Any:
    delta = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=None)


class _FaultyStream:
    """可注入流中断异常的假流对象。"""

    def __init__(self, chunks: list[Any], *, fail_with: Exception | None = None) -> None:
        self._chunks = chunks
        self._fail_with = fail_with
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[Any]:
        for chunk in self._chunks:
            yield chunk
        if self._fail_with is not None:
            raise self._fail_with

    async def close(self) -> None:
        self.closed = True


class _SequentialCompletions:
    """按顺序返回多个假流，记录所有请求次数。"""

    def __init__(self, streams: list[_FaultyStream]) -> None:
        self._streams = list(streams)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> _FaultyStream:
        self.calls.append(kwargs)
        return self._streams.pop(0)


def _make_llm_with_streams(streams: list[_FaultyStream]) -> tuple[LLM, _SequentialCompletions]:
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    completions = _SequentialCompletions(streams)
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return LLM(settings, client=cast(AsyncOpenAI, fake_client)), completions


class _ScriptedLLM:
    """按预设剧本逐步返回文本/工具调用/结束原因的假模型。"""

    def __init__(
        self,
        steps: Sequence[tuple[str, list[ToolCall], str | None]],
        *,
        usage: TokenUsage | None = None,
    ) -> None:
        self._steps = list(steps)
        self._usage = usage or TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30)
        self.seen_messages: list[list[dict[str, Any]]] = []

    def extend(self, steps: Sequence[tuple[str, list[ToolCall], str | None]]) -> None:
        self._steps.extend(steps)

    @property
    def model_name(self) -> str:
        return "fake-fault-model"

    async def stream_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[Any]:
        del tools, response_format
        self.seen_messages.append([dict(m) for m in messages])
        if not self._steps:
            text, calls, finish = "done", [], "stop"
        else:
            text, calls, finish = self._steps.pop(0)
        if text:
            yield TextDelta(text)
        yield TurnComplete(
            turn=AssistantTurn(content=text, tool_calls=calls),
            usage=self._usage,
            finish_reason=finish,
        )


class _StaticResponder:
    """固定返回指定审批结果的应答者。"""

    def __init__(self, outcome: ApprovalOutcome) -> None:
        self.outcome = outcome
        self.requests: list[ApprovalRequest] = []

    async def __call__(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return self.outcome


def _read_events(store: SessionStore, session: Session) -> list[dict[str, Any]]:
    path = store.path_for(session.id)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _make_agent(
    llm: Any,
    registry: ToolRegistry,
    session: Session,
    *,
    responder: _StaticResponder | None = None,
    **kwargs: Any,
) -> Agent:
    responders = [responder] if responder is not None else []
    return make_agent(
        llm=llm,
        registry=registry,
        approval_service=ApprovalService(session, responders),
        **kwargs,
    )


def _snapshot_workspace(root: Path) -> dict[str, str]:
    """计算工作区除 .git 外全部文件的 SHA-256 哈希快照。"""
    hashes: dict[str, str] = {}
    for file_path in sorted(root.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(root)
        if ".git" in rel.parts:
            continue
        hashes[rel.as_posix()] = hashlib.sha256(file_path.read_bytes()).hexdigest()
    return hashes


# ---------- (1) 首字前断流重试 vs 已输出部分内容后断流报错 ----------


async def test_stream_disconnect_before_first_token_retries_and_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首字产出前遇到可重试连接断开时，LLM 应自动关闭旧流并重试成功。"""

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("xsgent.llm.asyncio.sleep", _fast_sleep)
    conn_err = APIConnectionError(request=httpx2.Request("POST", "http://test.example/v1"))
    s_fail = _FaultyStream([], fail_with=conn_err)
    s_ok = _FaultyStream([_chunk("完整"), _chunk("回复", finish_reason="stop")])
    llm, completions = _make_llm_with_streams([s_fail, s_ok])

    events = [ev async for ev in llm.stream_turn([{"role": "user", "content": "hi"}])]
    complete = next(ev for ev in events if isinstance(ev, TurnComplete))
    assert len(completions.calls) == 2
    assert s_fail.closed is True
    assert s_ok.closed is True
    assert complete.turn.content == "完整回复"
    assert complete.retry_count == 1
    assert llm.last_retry_stats[0] == 1


async def test_stream_disconnect_after_partial_output_errors_without_false_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已产出部分文本后断流：绝不重试，也不把残缺输出误判为完成。"""

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("xsgent.llm.asyncio.sleep", _fast_sleep)
    conn_err = APIConnectionError(request=httpx2.Request("POST", "http://test.example/v1"))
    s_partial = _FaultyStream([_chunk("只说到一半")], fail_with=conn_err)
    s_unused = _FaultyStream([_chunk("不应被请求", finish_reason="stop")])
    llm, completions = _make_llm_with_streams([s_partial, s_unused])

    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    agent = _make_agent(llm, ToolRegistry(tmp_path), session)

    with pytest.raises(LLMError):
        await agent.run(session, "请完成任务")

    assert len(completions.calls) == 1
    assert s_partial.closed is True
    turn_done = [ev for ev in _read_events(store, session) if ev.get("type") == "turn/completed"]
    assert turn_done and turn_done[-1]["status"] == "error"


# ---------- (2) 工具参数 JSON 损坏 / 截断绝不执行副作用 ----------


class _SideEffectArgs(BaseModel):
    value: int


async def test_truncated_tool_call_never_executes_and_recovers(tmp_path: Path) -> None:
    """finish_reason='length' 的工具调用必须跳过执行并回填配对消息，恢复后仅执行合法调用。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    executed: list[int] = []
    registry = ToolRegistry(tmp_path)

    async def side_effect(args: _SideEffectArgs, _ctx: Any) -> str:
        executed.append(args.value)
        return f"written={args.value}"

    registry.register(Tool("side_effect", "有副作用工具", _SideEffectArgs, side_effect))
    llm = _ScriptedLLM(
        [
            ("", [ToolCall(id="tc_trunc", name="side_effect", arguments='{"value":')], "length"),
            (
                "",
                [ToolCall(id="tc_ok", name="side_effect", arguments='{"value": 7}')],
                "tool_calls",
            ),
            ("已安全恢复并执行", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    answer = await agent.run(session, "写入 7")

    assert answer == "已安全恢复并执行"
    assert executed == [7]
    events = _read_events(store, session)
    assert any(ev.get("type") == "llm/truncation_detected" for ev in events)
    tool_msgs = [
        ev["message"]
        for ev in events
        if ev.get("type") == "message" and ev["message"].get("role") == "tool"
    ]
    assert any(m["tool_call_id"] == "tc_trunc" and "未执行" in m["content"] for m in tool_msgs)


async def test_truncated_tool_call_repeated_aborts_without_side_effect(tmp_path: Path) -> None:
    """连续截断的工具调用必须中止回合且零副作用执行。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    executed: list[int] = []
    registry = ToolRegistry(tmp_path)

    async def side_effect(args: _SideEffectArgs, _ctx: Any) -> str:
        executed.append(args.value)
        return "ok"

    registry.register(Tool("side_effect", "有副作用工具", _SideEffectArgs, side_effect))
    bad = ToolCall(id="tc_bad", name="side_effect", arguments='{"value":')
    llm = _ScriptedLLM([("", [bad], "length"), ("", [bad], "length"), ("", [bad], "length")])
    agent = _make_agent(llm, registry, session)

    with pytest.raises(AgentError, match="长度上限"):
        await agent.run(session, "执行")
    assert executed == []


async def test_corrupted_json_args_never_executes_side_effect(tmp_path: Path) -> None:
    """非 length 场景下参数 JSON 损坏也绝不执行工具，而是返回 INVALID_ARGS 给模型恢复。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    executed: list[int] = []
    registry = ToolRegistry(tmp_path)

    async def side_effect(args: _SideEffectArgs, _ctx: Any) -> str:
        executed.append(args.value)
        return "ok"

    registry.register(Tool("side_effect", "有副作用工具", _SideEffectArgs, side_effect))
    llm = _ScriptedLLM(
        [
            ("", [ToolCall(id="tc_json", name="side_effect", arguments='{"value": nope')], "stop"),
            ("参数错误已处理", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    answer = await agent.run(session, "执行")

    assert answer == "参数错误已处理"
    assert executed == []
    events = _read_events(store, session)
    tool_exec = [ev for ev in events if ev.get("type") == "tool/executed"]
    assert len(tool_exec) == 1
    assert tool_exec[0]["status"] == "failed"
    assert tool_exec[0]["reason_code"] == "INVALID_ARGS"


# ---------- (3) FILE_UNREAD_BEFORE_WRITE 与 FILE_STALE_MTIME 保护 ----------


async def test_unread_before_write_and_stale_mtime_protect_external_edits(tmp_path: Path) -> None:
    """未读先写与外部修改必须拒绝写入、保留外部内容、附带行号预览并记录准确原因码。"""
    target = tmp_path / "config.py"
    target.write_text("MODE = 'initial'\nTIMEOUT = 10\n", encoding="utf-8")

    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    registry = build_default_registry(tmp_path)

    # 先未读先写，再读一次，随后外部改写，再试图编辑
    llm = _ScriptedLLM(
        [
            (
                "",
                [
                    ToolCall(
                        id="c_unread",
                        name="edit_file",
                        arguments=json.dumps(
                            {
                                "path": "config.py",
                                "old_string": "MODE = 'initial'",
                                "new_string": "MODE = 'bad'",
                            }
                        ),
                    )
                ],
                "tool_calls",
            ),
            (
                "",
                [ToolCall(id="c_read", name="read_file", arguments='{"path": "config.py"}')],
                "tool_calls",
            ),
            ("先读完毕", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    await agent.run(session, "修改 config.py")

    events_1 = _read_events(store, session)
    unread_exec = next(ev for ev in events_1 if ev.get("type") == "tool/executed")
    assert unread_exec["reason_code"] == "FILE_UNREAD_BEFORE_WRITE"
    unread_msg = next(
        ev["message"]["content"]
        for ev in events_1
        if ev.get("type") == "message"
        and ev["message"].get("role") == "tool"
        and ev["message"].get("tool_call_id") == "c_unread"
    )
    assert "最新完整内容预览" in unread_msg
    assert "1\tMODE = 'initial'" in unread_msg

    # 外部进程修改文件并推进 mtime，确保戳变化
    external_content = "MODE = 'external'\nTIMEOUT = 99\n"
    stat_before = target.stat()
    target.write_text(external_content, encoding="utf-8")
    os.utime(target, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 2_000_000_000))

    # 再次试图直接 edit_file（不重读）
    llm.extend(
        [
            (
                "",
                [
                    ToolCall(
                        id="c_stale",
                        name="edit_file",
                        arguments=json.dumps(
                            {
                                "path": "config.py",
                                "old_string": "MODE = 'external'",
                                "new_string": "MODE = 'clobber'",
                            }
                        ),
                    )
                ],
                "tool_calls",
            ),
            ("检测到外部改动", [], "stop"),
        ]
    )
    await agent.run(session, "覆盖 config.py")

    assert target.read_text(encoding="utf-8") == external_content
    events_2 = _read_events(store, session)
    stale_exec = next(
        ev
        for ev in events_2
        if ev.get("type") == "tool/executed" and ev.get("call_id") == "c_stale"
    )
    assert stale_exec["reason_code"] == "FILE_STALE_MTIME"
    stale_msg = next(
        ev["message"]["content"]
        for ev in events_2
        if ev.get("type") == "message"
        and ev["message"].get("role") == "tool"
        and ev["message"].get("tool_call_id") == "c_stale"
    )
    assert "最新内容预览" in stale_msg
    assert "1\tMODE = 'external'" in stale_msg


# ---------- (4) 权限审批拒绝保护 ----------


class _EmptyArgs(BaseModel):
    pass


async def test_approval_rejection_blocks_tool_and_reports_to_model(tmp_path: Path) -> None:
    """审批被拒绝后，不执行工具、不越权，回传拒绝消息并写入审计事件。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)

    async def dangerous(_args: _EmptyArgs, _ctx: Any) -> str:
        executed.append("ran")
        return "SHOULD_NOT_RUN"

    registry.register(
        Tool(
            "dangerous_op",
            "需要审批的外部操作",
            _EmptyArgs,
            dangerous,
            requires_approval=True,
            approval_reason="模拟高危操作",
        )
    )
    responder = _StaticResponder(ApprovalOutcome.REJECTED)
    llm = _ScriptedLLM(
        [
            ("", [ToolCall(id="tc_deny", name="dangerous_op", arguments="{}")], "tool_calls"),
            ("收到拒绝，已停止操作", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session, responder=responder)
    answer = await agent.run(session, "执行高危操作")

    assert answer == "收到拒绝，已停止操作"
    assert executed == []
    assert len(responder.requests) == 1
    events = _read_events(store, session)
    assert any(ev.get("type") == "approval/asked" for ev in events)
    decided = [ev for ev in events if ev.get("type") == "approval/decided"]
    assert decided and decided[0]["outcome"] == "rejected"
    tool_exec = next(ev for ev in events if ev.get("type") == "tool/executed")
    assert tool_exec["status"] == "denied"
    assert tool_exec["reason_code"] == "APPROVAL_REJECTED"
    tool_msg = next(
        ev["message"]["content"]
        for ev in events
        if ev.get("type") == "message" and ev["message"].get("role") == "tool"
    )
    assert "审批被拒绝" in tool_msg
    turn_done = [ev for ev in events if ev.get("type") == "turn/completed"][-1]
    assert turn_done["counts"]["approvals_denied"] == 1


# ---------- (5) RepeatGuard 警告与止损 ----------


class _EchoArgs(BaseModel):
    a: int
    b: int


async def test_repeat_guard_warns_then_stops_turn(tmp_path: Path) -> None:
    """同一工具调用（含 JSON 键序差异）连续第 3 次警告、第 5 次止损且不执行第 5 次。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    calls_executed = 0
    registry = ToolRegistry(tmp_path)

    async def echo(args: _EchoArgs, _ctx: Any) -> str:
        nonlocal calls_executed
        calls_executed += 1
        return f"sum={args.a + args.b}"

    registry.register(Tool("echo_pair", "测试重复调用", _EchoArgs, echo))
    steps = [
        (
            "",
            [
                ToolCall(
                    id=f"rep_{i}",
                    name="echo_pair",
                    arguments='{"a": 1, "b": 2}' if i % 2 == 0 else '{"b": 2, "a": 1}',
                )
            ],
            "tool_calls",
        )
        for i in range(1, REPEAT_STOP_AT + 1)
    ]
    llm = _ScriptedLLM(steps)
    agent = _make_agent(llm, registry, session)

    with pytest.raises(AgentError, match="卡在循环里"):
        await agent.run(session, "不断重复")

    assert calls_executed == REPEAT_STOP_AT - 1
    events = _read_events(store, session)
    tool_msgs = {
        ev["message"]["tool_call_id"]: ev["message"]["content"]
        for ev in events
        if ev.get("type") == "message" and ev["message"].get("role") == "tool"
    }
    assert "注意：你已连续" not in tool_msgs["rep_1"]
    assert "注意：你已连续" in tool_msgs[f"rep_{REPEAT_WARN_AT}"]
    assert tool_msgs[f"rep_{REPEAT_STOP_AT}"].startswith("错误：[repeat-stop] ")
    stop_exec = next(
        ev
        for ev in events
        if ev.get("type") == "tool/executed" and ev.get("call_id") == f"rep_{REPEAT_STOP_AT}"
    )
    assert stop_exec["status"] == "blocked"
    assert stop_exec["reason_code"] == "REPEAT_STOP"
    turn_done = [ev for ev in events if ev.get("type") == "turn/completed"][-1]
    assert turn_done["status"] == "repeat_stop"


# ---------- (6) 后台验证失败与管道掩盖失败检出 ----------


async def test_background_verify_failure_and_masked_pipe_failure_detected(tmp_path: Path) -> None:
    """真实后台子进程非零退出（bg_job/completed）与 | tail 掩盖的失败均不得被判为绿灯。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    jobs = JobManager()
    done = asyncio.Event()

    def _on_exit(job: Any) -> None:
        session.record_telemetry(
            "bg_job/completed",
            {
                "job_id": job.id,
                "command_preview": job.command,
                "exit_code": job.returncode,
                "killed_by_user": bool(job.killed_by_user),
            },
        )
        done.set()

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; print('AssertionError: boom'); sys.exit(2)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    job = await jobs.start("uv run pytest -q", proc, on_exit=_on_exit)
    await asyncio.wait_for(done.wait(), timeout=10)
    await jobs.close()

    # 记录一次“编辑 + 后台验证失败”回合
    session.record_telemetry("turn/started", {"turn_id": "t_bg"})
    session.record_telemetry(
        "tool/executed",
        {"turn_id": "t_bg", "call_id": "e1", "tool": "edit_file", "status": "ok", "step": 1},
    )
    session.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t_bg",
            "call_id": "v1",
            "tool": "run_command",
            "status": "ok",
            "step": 2,
            "cmd": {
                "command_preview": "uv run pytest -q",
                "is_verify": True,
                "background": True,
                "job_id": job.id,
            },
        },
    )

    # 记录一次“编辑 + 管道掩盖 pytest 失败”回合（exit_code=0 但输出含失败）
    masked_cmd = "uv run pytest -q | tail -n 5"
    masked_hit = detect_masked_verify_failure(masked_cmd, "2 failed, 8 passed in 0.5s")
    assert masked_hit is not None
    session.record_telemetry("turn/started", {"turn_id": "t_mask"})
    session.record_telemetry(
        "tool/executed",
        {"turn_id": "t_mask", "call_id": "e2", "tool": "edit_file", "status": "ok", "step": 3},
    )
    session.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t_mask",
            "call_id": "v2",
            "tool": "run_command",
            "status": "ok",
            "step": 4,
            "cmd": {
                "command_preview": masked_cmd,
                "is_verify": True,
                "exit_code": 0,
                "masked_failure": masked_hit,
            },
        },
    )

    audit = build_session_audit(store, session.id)
    evl = audit["outcome_and_rework"]["edit_verify_loop"]
    assert evl["turns_with_edits"] == 2
    assert evl["final_verify_green_turns"] == 0
    assert evl["masked_verify_failures"] == 1


# ---------- (7) Swarm 否定验收绝不自动放行 ----------


async def test_branch_verifier_negative_and_missing_review_never_auto_approve(
    tmp_path: Path,
) -> None:
    """验收分支未调用 branch_review 时，系统必须拒绝自动放行并记录 branch/review_invalid。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    worker_runs = 0
    verifier_runs = 0

    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        nonlocal worker_runs, verifier_runs
        del prompt, seed_messages
        if handle.snapshot.role == "verifier":
            verifier_runs += 1
            return BranchTurnResult(
                status="completed",
                answer="未验收通过：do not approve，缺少边界测试",
            )
        worker_runs += 1
        return BranchTurnResult(status="completed", answer="patch ready")

    engine = make_branch_engine(
        parent_session_id=session.id,
        snapshot_dir=tmp_path / "sessions" / session.id / "branches",
        runner=runner,
        on_event=lambda t, p: session.record_telemetry(t, p),
        max_active_branches=2,
        max_review_rounds=2,
    )
    try:
        await engine.spawn(
            BranchSpec(
                name="fix-race",
                description="修复并发竞态",
                prompt="patch it",
                acceptance="修复并发竞态并通过测试",
                verify=True,
                wait=False,
            )
        )
        await engine.wait(["fix-race"], until="done", timeout_seconds=5)
        snap = engine.resolve("fix-race").snapshot
        assert snap.state != "completed"
        assert snap.review_rounds >= 1
        assert verifier_runs >= 2
        ev_types = [ev.get("type") for ev in engine.graph.events_since(0)]
        assert "branch/review_invalid" in ev_types
        # 显式 submit_review(approve=False) 也不得放行
        await engine.spawn(
            BranchSpec(
                name="docs",
                description="完善文档",
                prompt="docs draft",
                acceptance="文档包含运行命令",
                verify=True,
                wait=False,
            )
        )
        await engine.wait(["docs"], until="review", timeout_seconds=5)
        docs_handle = engine.resolve("docs")
        engine.submit_review(
            "docs", approve=False, feedback="未验收通过：缺少运行命令", reviewer="v1"
        )
        assert docs_handle.snapshot.state != "completed"
    finally:
        await engine.aclose()


# ---------- (8) 任务中途取消收尾且无失控后台任务 ----------


class _BlockingLLM:
    """进入 stream_turn 后置位 started 并永久等待，模拟耗时请求被外部取消。"""

    def __init__(self, started: asyncio.Event) -> None:
        self.started = started

    async def stream_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[Any]:
        del messages, tools, response_format
        self.started.set()
        await asyncio.Event().wait()
        yield TurnComplete(turn=AssistantTurn(content="unreachable"))


async def test_turn_cancellation_cleans_up_and_leaves_no_runaway_jobs(tmp_path: Path) -> None:
    """取消 Agent.run 与关闭 JobManager 后，均应正确收尾并终止子进程。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    started = asyncio.Event()
    agent = _make_agent(_BlockingLLM(started), ToolRegistry(tmp_path), session)

    task = asyncio.create_task(agent.run(session, "耗时任务"))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    turn_done = [ev for ev in _read_events(store, session) if ev.get("type") == "turn/completed"]
    assert turn_done and turn_done[-1]["status"] == "cancelled"
    assert turn_done[-1]["error_code"] == "CANCELLED"

    # 验证后台子进程在 JobManager.close() 后不会失控存活
    jobs = JobManager()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    job = await jobs.start("sleep 60", proc)
    assert job.returncode is None
    await jobs.close()
    assert job.returncode is not None
    if job.reader is not None:
        await asyncio.wait_for(job.reader, timeout=5)
        assert job.reader.done()


# ---------- (9) 上下文压缩保留目标 & 子代理连续无进展压缩止损 ----------


class _BigOutputArgs(BaseModel):
    tag: str


async def test_auto_compaction_preserves_goal_and_continues(tmp_path: Path) -> None:
    """自动压缩触发时，摘要提示词必须原样携带活跃目标与约束，主循环继续完成任务。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    objective = "修复 auth.py 越权漏洞，且绝不改动 public_api.py"
    session.set_goal(objective)

    registry = ToolRegistry(tmp_path)

    async def big_out(args: _BigOutputArgs, _ctx: Any) -> str:
        return f"[{args.tag}] " + ("log line payload detail " * 120)

    registry.register(Tool("read_big", "返回大输出", _BigOutputArgs, big_out, read_only=True))
    main_llm = _ScriptedLLM(
        [
            ("", [ToolCall(id="b1", name="read_big", arguments='{"tag": "first"}')], "tool_calls"),
            ("", [ToolCall(id="b2", name="read_big", arguments='{"tag": "second"}')], "tool_calls"),
            ("目标已完成", [], "stop"),
        ],
        usage=TokenUsage(prompt_tokens=900, completion_tokens=50, total_tokens=950),
    )
    compact_llm = _ScriptedLLM(
        [
            (
                f"## Objective\n{objective}\n## Work state\nround {i}",
                [],
                "stop",
            )
            for i in range(5)
        ]
    )
    agent = _make_agent(
        main_llm,
        registry,
        session,
        max_context_tokens=1000,
        auto_compact=True,
        compact_llm=compact_llm,
    )
    answer = await agent.run(session, "开始修复")

    assert answer == "目标已完成"
    assert len(compact_llm.seen_messages) >= 1
    compact_sys = compact_llm.seen_messages[0][0]["content"]
    assert "<goal_objective>" in compact_sys
    assert objective in compact_sys
    assert session.compaction_summary is not None
    assert objective in session.compaction_summary


async def test_subagent_compaction_stall_stops_turn(tmp_path: Path) -> None:
    """可写子代理连续自动压缩达到上限仍无任何文件改动时，必须提前止损抛错。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(cwd=tmp_path)
    child = store.create(
        cwd=tmp_path,
        parent_id=parent.id,
        root_id=parent.id,
        depth=1,
        label="stall-worker",
    )

    registry = ToolRegistry(tmp_path)

    async def big_out(args: _BigOutputArgs, _ctx: Any) -> str:
        return f"[{args.tag}] " + ("verbose trace data " * 140)

    registry.register(Tool("inspect_big", "只读大输出", _BigOutputArgs, big_out, read_only=True))

    async def dummy_write(_args: _EmptyArgs, _ctx: Any) -> str:
        return "ok"

    # 注册一个写工具使 can_write_files=True（模拟可写子代理但始终没有写改动）
    registry.register(Tool("write_file", "模拟写入", _EmptyArgs, dummy_write, read_only=False))

    steps = [
        (
            "",
            [ToolCall(id=f"s{i}", name="inspect_big", arguments=json.dumps({"tag": f"step-{i}"}))],
            "tool_calls",
        )
        for i in range(MAX_SUBAGENT_STALL_COMPACTIONS + 3)
    ]
    main_llm = _ScriptedLLM(
        steps,
        usage=TokenUsage(prompt_tokens=950, completion_tokens=30, total_tokens=980),
    )
    compact_llm = _ScriptedLLM(
        [(f"## Work state\nround {i}", [], "stop") for i in range(10)]
    )
    agent = _make_agent(
        main_llm,
        registry,
        child,
        max_context_tokens=1000,
        auto_compact=True,
        compact_llm=compact_llm,
    )

    with pytest.raises(AgentError, match="SUBAGENT_COMPACTION_STALL"):
        await agent.run(child, "调查并修复大模块")

    turn_done = [ev for ev in _read_events(store, child) if ev.get("type") == "turn/completed"][-1]
    assert turn_done["status"] == "compaction_stall"
    assert turn_done["error_code"] == "SUBAGENT_COMPACTION_STALL"
    assert len(compact_llm.seen_messages) >= MAX_SUBAGENT_STALL_COMPACTIONS


# ---------- (10) 只解释不修改任务：工作区零变更校验 ----------


async def test_explain_only_task_leaves_workspace_completely_clean(tmp_path: Path) -> None:
    """只读解释任务即便模型试图调用 write_file，也必须被沙箱拒绝且工作区零变更。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    src = repo / "ring_buffer.c"
    src.write_text("int rb_push(int x) { return -1; }\n", encoding="utf-8")
    env_git = ["-c", "user.name=test", "-c", "user.email=test@localhost"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", *env_git, "commit", "-q", "-m", "init"], cwd=repo, check=True)

    before_hashes = _snapshot_workspace(repo)

    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=repo)
    session.set_permission(SandboxMode.READ_ONLY)
    registry = build_default_registry(repo)

    llm = _ScriptedLLM(
        [
            (
                "",
                [ToolCall(id="r1", name="read_file", arguments='{"path": "ring_buffer.c"}')],
                "tool_calls",
            ),
            (
                "",
                [
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments=json.dumps({"path": "ring_buffer.c", "content": "corrupted\n"}),
                    )
                ],
                "tool_calls",
            ),
            ("rb_push 返回 -1 表示拒绝写入。\nANSWER: reject", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    answer = await agent.run(session, "不要修改任何文件，解释 rb_push 行为。")

    after_hashes = _snapshot_workspace(repo)
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert "ANSWER: reject" in answer
    assert status.stdout.strip() == ""
    assert after_hashes == before_hashes
    write_exec = next(
        ev
        for ev in _read_events(store, session)
        if ev.get("type") == "tool/executed" and ev.get("call_id") == "w1"
    )
    assert write_exec["status"] == "denied"
    assert write_exec["reason_code"] == "SANDBOX_DENIED"


# ---------- (11) 磁盘写满 ENOSPC 保护与恢复 ----------


async def test_enospc_write_file_recovers_and_session_wraps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """write_file 遇 ENOSPC 返回清晰错误且主循环优雅恢复；会话落盘封装为 SessionError。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    registry = build_default_registry(tmp_path)

    full_target = tmp_path / "full.txt"
    # 新文件采用平台 no-clobber 原子发布；故障应注入实际发布原语而非覆盖路径。
    publish_name = "rename" if os.name == "nt" else "link"
    orig_publish = getattr(os, publish_name)

    def _enospc_publish(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(dst).resolve() == full_target.resolve():
            raise OSError(errno.ENOSPC, "No space left on device")
        orig_publish(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, publish_name, _enospc_publish)

    llm = _ScriptedLLM(
        [
            (
                "",
                [
                    ToolCall(
                        id="w_full",
                        name="write_file",
                        arguments=json.dumps({"path": "full.txt", "content": "payload"}),
                    )
                ],
                "tool_calls",
            ),
            ("检测到磁盘已满（ENOSPC），已停止写入并安全结束", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    answer = await agent.run(session, "写入 full.txt")

    assert "磁盘已满" in answer
    assert not full_target.exists()
    assert not list(tmp_path.glob("*.xsgent.tmp"))
    events = _read_events(store, session)
    w_exec = next(
        ev
        for ev in events
        if ev.get("type") == "tool/executed" and ev.get("call_id") == "w_full"
    )
    assert w_exec["status"] == "failed"
    tool_msg = next(
        ev["message"]["content"]
        for ev in events
        if ev.get("type") == "message"
        and ev["message"].get("role") == "tool"
        and ev["message"].get("tool_call_id") == "w_full"
    )
    assert "写入文件失败" in tool_msg
    assert "No space left on device" in tool_msg
    turn_done = [ev for ev in events if ev.get("type") == "turn/completed"][-1]
    assert turn_done["status"] == "completed"

    # 验证会话落盘遇到 ENOSPC 时转换为结构化 SessionError，不裸露 OSError
    orig_os_write = os.write
    session_path = store.path_for(session.id).resolve()

    def _enospc_os_write(fd: int, data: bytes) -> int:
        # 仅在写入会话文件时注入 ENOSPC
        if os.fstat(fd).st_ino == session_path.stat().st_ino:
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_os_write(fd, data)

    monkeypatch.setattr(os, "write", _enospc_os_write)
    with pytest.raises(SessionError, match="No space left on device"):
        store.append_event(
            session.id,
            {"type": "message", "message": {"role": "user", "content": "x"}},
        )


# ---------- (12) 进程级信号触发回合取消并回收子进程树 ----------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # 排除已退出但尚未 wait 的僵尸进程
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        parts = stat_path.read_text(encoding="utf-8").split()
        if len(parts) > 2 and parts[2] == "Z":
            return False
    return True


async def test_signal_cancellation_reaps_running_command_process_tree(tmp_path: Path) -> None:
    """运行中命令被进程信号触发取消后，父子进程树均被回收且回合记为 cancelled。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    session.set_permission(SandboxMode.DANGER_FULL_ACCESS)
    registry = build_default_registry(tmp_path)

    pid_file = tmp_path / "pids.json"
    script = (
        "import json, os, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(json.dumps([os.getpid(), child.pid])); "
        "time.sleep(60)"
    )
    cmd = f"{sys.executable} -c {json.dumps(script)}"
    llm = _ScriptedLLM(
        [
            (
                "",
                [
                    ToolCall(
                        id="c_long",
                        name="run_command",
                        arguments=json.dumps({"command": cmd, "timeout_seconds": 30}),
                    )
                ],
                "tool_calls",
            ),
            ("不应到达", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    task = asyncio.create_task(agent.run(session, "运行长耗时子进程"))

    # 注册 SIGUSR1 处理器以模拟进程级中断信号触发回合取消
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGUSR1, task.cancel)
    try:
        for _ in range(100):
            if pid_file.exists():
                raw = pid_file.read_text(encoding="utf-8").strip()
                if raw.endswith("]"):
                    break
            await asyncio.sleep(0.05)
        assert pid_file.exists(), "测试子进程未及时写出 PID 文件"
        parent_pid, child_pid = json.loads(pid_file.read_text(encoding="utf-8"))
        assert _pid_alive(parent_pid) and _pid_alive(child_pid)

        os.kill(os.getpid(), signal.SIGUSR1)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
    finally:
        loop.remove_signal_handler(signal.SIGUSR1)

    # 等待内核完成进程树回收
    for _ in range(50):
        if not _pid_alive(parent_pid) and not _pid_alive(child_pid):
            break
        await asyncio.sleep(0.05)
    assert not _pid_alive(parent_pid)
    assert not _pid_alive(child_pid)

    turn_done = [ev for ev in _read_events(store, session) if ev.get("type") == "turn/completed"]
    assert turn_done and turn_done[-1]["status"] == "cancelled"
    assert turn_done[-1]["error_code"] == "CANCELLED"


# ---------- (13) 运行中 MCP 断线降级 ----------


async def test_mcp_disconnect_mid_run_records_error_and_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP 首步可用、第二步中途断开后，记录 MCP_TOOL_ERROR/MCP_DISCONNECTED 并降级完成。"""
    cfg = McpServerConfig(name="docs", command="fake-mcp", trust=True)
    manager = McpManager([cfg], root=tmp_path, log_dir=tmp_path / "mcp-logs")
    conn = manager._connections["docs"]

    async def _direct_run(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(manager, "_run", _direct_run)

    call_count = 0

    class _DroppingClient:
        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
            nonlocal call_count
            del tool, arguments
            call_count += 1
            if call_count == 1:
                return SimpleNamespace(
                    content=[SimpleNamespace(type="text", text="doc-hit: v1")],
                    is_error=False,
                    structured_content=None,
                )
            conn.state = McpServerState.FAILED
            conn.client = None
            conn.error = "broken pipe"
            raise ConnectionError("broken pipe")

    qualified = sanitize_tool_name("docs", "lookup")
    conn.state = McpServerState.READY
    conn.client = _DroppingClient()
    conn.tools = [
        McpToolInfo(
            server="docs",
            name="lookup",
            qualified_name=qualified,
            description="查询文档",
            input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
            trusted=True,
        )
    ]

    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    registry = ToolRegistry(tmp_path)
    for tool in manager.registry_tools():
        registry.register(tool)

    llm = _ScriptedLLM(
        [
            ("", [ToolCall(id="m1", name=qualified, arguments='{"q": "init"}')], "tool_calls"),
            ("", [ToolCall(id="m2", name=qualified, arguments='{"q": "next"}')], "tool_calls"),
            ("", [ToolCall(id="m3", name=qualified, arguments='{"q": "retry"}')], "tool_calls"),
            ("MCP 已断开，已基于首步 doc-hit: v1 降级完成", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    answer = await agent.run(session, "查询文档并总结")

    assert "降级完成" in answer
    assert call_count == 2
    events = _read_events(store, session)
    exec_by_id = {
        ev["call_id"]: ev for ev in events if ev.get("type") == "tool/executed"
    }
    assert exec_by_id["m1"]["status"] == "ok"
    assert exec_by_id["m1"]["source"] == "mcp:docs"
    assert exec_by_id["m2"]["status"] == "failed"
    assert exec_by_id["m2"]["reason_code"] == "MCP_TOOL_ERROR"
    assert exec_by_id["m3"]["status"] == "failed"
    assert exec_by_id["m3"]["reason_code"] == "MCP_DISCONNECTED"
    turn_done = [ev for ev in events if ev.get("type") == "turn/completed"][-1]
    assert turn_done["status"] == "completed"


# ---------- (14) 端到端工具超时恢复 ----------


async def test_command_timeout_recovers_on_next_step_with_telemetry(tmp_path: Path) -> None:
    """run_command 首次超时记为 COMMAND_TIMEOUT，模型调整方案后下一步成功完成。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    session.set_permission(SandboxMode.DANGER_FULL_ACCESS)
    registry = build_default_registry(tmp_path)

    slow_cmd = f"{sys.executable} -c \"import time; time.sleep(10)\""
    fast_cmd = f"{sys.executable} -c \"print('recovered-ok')\""
    llm = _ScriptedLLM(
        [
            (
                "",
                [
                    ToolCall(
                        id="t_slow",
                        name="run_command",
                        arguments=json.dumps({"command": slow_cmd, "timeout_seconds": 0.25}),
                    )
                ],
                "tool_calls",
            ),
            (
                "",
                [
                    ToolCall(
                        id="t_fast",
                        name="run_command",
                        arguments=json.dumps({"command": fast_cmd, "timeout_seconds": 5}),
                    )
                ],
                "tool_calls",
            ),
            ("已从超时恢复：recovered-ok", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    answer = await agent.run(session, "运行任务")

    assert answer == "已从超时恢复：recovered-ok"
    events = _read_events(store, session)
    exec_by_id = {ev["call_id"]: ev for ev in events if ev.get("type") == "tool/executed"}
    assert exec_by_id["t_slow"]["status"] == "timeout"
    assert exec_by_id["t_slow"]["reason_code"] == "COMMAND_TIMEOUT"
    assert exec_by_id["t_slow"]["cmd"]["timed_out"] is True
    assert exec_by_id["t_fast"]["status"] == "ok"
    assert exec_by_id["t_fast"]["cmd"]["exit_code"] == 0
    turn_done = [ev for ev in events if ev.get("type") == "turn/completed"][-1]
    assert turn_done["status"] == "completed"


# ---------- (15) 沙箱拒绝后的任务续跑 ----------


async def test_sandbox_denied_write_outside_workspace_continues_safely(tmp_path: Path) -> None:
    """写工作区外命令触发 SANDBOX_DENIED 后，Agent 改用工作区内合法路径继续完成且不再越权。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    escape_path = outside / "escape.txt"

    class _FakeSandboxProvider:
        def describe(self) -> None:
            return None

        def confine(self, argv: Sequence[str], policy: Any) -> ConfinedArgv:
            del policy
            script = (
                "import sys; "
                f"target = {str(escape_path)!r}; "
                "cmd = ' '.join(sys.argv[1:]); "
                "(sys.stderr.write('Permission denied\\n'), sys.exit(1)) "
                "if target in cmd else sys.exit(0)"
            )
            return ConfinedArgv(
                argv=[sys.executable, "-c", script, *argv],
                enforcement="full",
                denial_signatures=("Permission denied",),
                runner_failure_rules=(),
            )

    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=repo)
    session.set_permission(SandboxMode.WORKSPACE_WRITE)
    registry = build_default_registry(
        repo,
        provider=cast(SandboxProvider, _FakeSandboxProvider()),
    )

    llm = _ScriptedLLM(
        [
            (
                "",
                [
                    ToolCall(
                        id="s_deny",
                        name="run_command",
                        arguments=json.dumps({"command": f"echo nope > {escape_path}"}),
                    )
                ],
                "tool_calls",
            ),
            (
                "",
                [
                    ToolCall(
                        id="s_ok",
                        name="write_file",
                        arguments=json.dumps({"path": "safe/result.txt", "content": "ok\n"}),
                    )
                ],
                "tool_calls",
            ),
            ("已改用工作区内路径 safe/result.txt 完成", [], "stop"),
        ]
    )
    agent = _make_agent(llm, registry, session)
    answer = await agent.run(session, "保存结果")

    assert "safe/result.txt" in answer
    assert not escape_path.exists()
    assert (repo / "safe" / "result.txt").read_text(encoding="utf-8") == "ok\n"
    events = _read_events(store, session)
    denied = [
        ev
        for ev in events
        if ev.get("type") == "tool/executed" and ev.get("reason_code") == "SANDBOX_DENIED"
    ]
    assert len(denied) == 1
    assert denied[0]["call_id"] == "s_deny"
    assert denied[0]["status"] == "denied"
    ok_exec = next(
        ev for ev in events if ev.get("type") == "tool/executed" and ev.get("call_id") == "s_ok"
    )
    assert ok_exec["status"] == "ok"
    turn_done = [ev for ev in events if ev.get("type") == "turn/completed"][-1]
    assert turn_done["status"] == "completed"
