"""Wave 1A Runtime Safety & Telemetry 回归测试（覆盖 P0/P1 修复与遥测契约）。"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from openai import APIStatusError
from pydantic import BaseModel, SecretStr

from xsgent.agent import background, output_filter, search_tools
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.background import MAX_JOBS, JobManager
from xsgent.agent.board import TaskBoard
from xsgent.agent.context import build_request_messages
from xsgent.agent.goal import GoalStatus
from xsgent.agent.loop import (
    REPEAT_STOP_AT,
    Agent,
    AgentError,
    merge_intervals_ms,
)
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import (
    ConfinedFailure,
    LandlockProvider,
    SandboxExecutionPolicy,
    classify_failure,
)
from xsgent.agent.session import SessionStore
from xsgent.agent.swarm import SwarmRuntime, Worker
from xsgent.agent.telemetry import HARNESS_BUCKETS, ToolExecMeta, TurnAccumulator, TurnStatus
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry, build_default_registry
from xsgent.config import Settings
from xsgent.llm import LLM, AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete


def _settings(model: str = "test-model") -> Settings:
    return Settings(
        api_key=SecretStr("sk-test"),
        base_url="https://example.test/v1",
        model=model,
    )


def _read_events(store: SessionStore, session_id: str) -> list[dict[str, Any]]:
    path = store.path_for(session_id)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


class _ScriptedLLM:
    def __init__(
        self,
        steps: list[tuple[str, list[ToolCall], str | None]],
        *,
        usage: TokenUsage | None = None,
    ) -> None:
        self._steps = list(steps)
        self._usage = usage or TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        self.api_kind = "openai-chat"
        self.provider_id = "test"
        self.model_name = "test-model"
        self.last_retry_stats = (0, 0)
        self.last_param_fallback_count = 0
        self.last_retry_reasons: tuple[str, ...] = ()

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[Any]:
        del messages, tools
        content, calls, finish_reason = self._steps.pop(0) if self._steps else ("完成", [], "stop")
        if content:
            yield TextDelta(content)
        yield TurnComplete(
            turn=AssistantTurn(content=content, tool_calls=calls),
            usage=self._usage,
            finish_reason=finish_reason,
        )


# ---------- 1. _run_command & _run_rg 取消时终止并回收子进程 ----------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程检查")
async def test_run_command_cancel_kills_and_reaps_subprocess(tmp_path: Path) -> None:
    """取消 run_command 时必须终止进程树并 wait 回收子进程。"""
    registry = build_default_registry(tmp_path)
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.DANGER_FULL_ACCESS, workspace_root=tmp_path, session_id="cancel-test"
    )
    pid_file = tmp_path / "child.pid"
    cmd = f"echo $$ > {pid_file}; sleep 30"
    task = asyncio.create_task(
        registry.execute("run_command", json.dumps({"command": cmd}), policy=policy)
    )
    for _ in range(50):
        if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip():
            break
        await asyncio.sleep(0.05)
    assert pid_file.exists()
    pid = int(pid_file.read_text(encoding="utf-8").strip())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 进程应已被终止
    with pytest.raises(ProcessLookupError):
        import os

        os.kill(pid, 0)


async def test_run_rg_cancel_kills_and_reaps_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消 _run_rg 时必须 kill 并 wait 子进程。"""
    events: list[str] = []

    class _FakeProc:
        returncode: int | None = None

        async def communicate(self) -> tuple[bytes, bytes]:
            await asyncio.sleep(30)
            return b"", b""

        def kill(self) -> None:
            events.append("kill")
            self.returncode = -9

        async def wait(self) -> int:
            events.append("wait")
            self.returncode = -9
            return -9

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return _FakeProc()

    monkeypatch.setattr(search_tools.asyncio, "create_subprocess_exec", _fake_exec)
    task = asyncio.create_task(search_tools._run_rg(["rg", "x"], tmp_path))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["kill", "wait"]


# ---------- 2. JobManager MAX_JOBS 清理与 cleanup/aclose ----------


async def test_job_manager_max_jobs_terminates_tree_and_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """达到 MAX_JOBS 上限时，应终止整个进程树并 await proc.wait()。"""
    mgr = JobManager()
    try:
        for i in range(MAX_JOBS):
            mgr.jobs[f"job-{i}"] = SimpleNamespace(  # type: ignore[assignment]
                id=f"job-{i}",
                returncode=None,
                log_path=mgr._dir / f"job-{i}.log",
                reader=None,
            )

        called: list[str] = []

        async def _fake_terminate(proc: Any) -> None:
            called.append(f"term:{proc.pid}")

        async def _wait() -> int:
            called.append("wait")
            return -9

        monkeypatch.setattr("xsgent.agent.tools._terminate_process_tree", _fake_terminate)
        new_proc = SimpleNamespace(pid=9999, returncode=None, wait=_wait)
        with pytest.raises(RuntimeError, match="上限"):
            await mgr.start("sleep 10", new_proc)  # type: ignore[arg-type]
        assert called == ["term:9999", "wait"]
    finally:
        mgr.cleanup(remove_all=True)
    assert not mgr._dir.exists()


async def test_job_manager_aclose_removes_temp_dir() -> None:
    """aclose 应清理所有日志文件与临时目录。"""
    mgr = JobManager()
    log = mgr._dir / "job-1.log"
    log.write_text("hello\n", encoding="utf-8")
    assert mgr._dir.exists()
    await mgr.aclose()
    assert not mgr._dir.exists()
    assert hasattr(background, "_atexit_cleanup_jobs")


# ---------- 3. 收紧 is_read_only_shell_command ----------


@pytest.mark.parametrize(
    "command",
    [
        "find . " + " ".join(f"-name a{i}" for i in range(40)) + " -exec rm {} +",
        "find . -name '*.log' -fprint out.txt",
        "find . -name '*.log' -fprint0 out.txt",
        "find . -name '*.log' -fprintf out.txt '%p\\n'",
        "find . -name '*.log' -fls out.txt",
        "awk '{system(\"id\")}' a.txt",
        "awk '{print $1 > \"out.txt\"}' a.txt",
        "awk '{print $1 >> \"out.txt\"}' a.txt",
        "awk '{getline line < \"/etc/passwd\"; print line}' a.txt",
        "sed 'w out.txt' a.txt",
        "sed '1W out.txt' a.txt",
        "sed 'e id' a.txt",
        "sed 's/a/b/w out.txt' a.txt",
        "sed 's/a/b/e' a.txt",
        "sed -ni 's/a/b/p' a.txt",
        "sort -o out.txt in.txt",
        "sort --output=out.txt in.txt",
        "git branch new-branch",
        "git branch -l new-branch",
        "git tag v1.0",
        "git tag -a v1.0 -m msg",
    ],
)
def test_is_read_only_shell_command_rejects_dangerous_and_truncated_cases(command: str) -> None:
    assert output_filter.is_read_only_shell_command(command) is False


@pytest.mark.parametrize(
    "command",
    [
        "git branch",
        "git branch -a",
        "git branch --list",
        "git branch -r -vv",
        "git branch --show-current",
        "git branch --merged main",
        "git branch --sort=-committerdate --format='%(refname:short)'",
        "git tag",
        "git tag -l",
        "git tag --list --sort=-creatordate",
        "sed -n '1,10p' src/a.py",
        "sed 's/foo/bar/g' src/a.py",
        "awk '$4==\"FUNC\"{print $8}' a.txt",
        "awk 'NR > 1 {print $1}' a.txt",
        "sort -u a.txt",
    ],
)
def test_is_read_only_shell_command_allows_strict_read_only_whitelist(command: str) -> None:
    assert output_filter.is_read_only_shell_command(command) is True


# ---------- 4. Landlock 减少普通 SSH/认证 Permission denied 误判 ----------


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("ssh: Permission denied (publickey,password).", ConfinedFailure.COMMAND_FAILED),
        ("git@github.com: Permission denied (publickey).", ConfinedFailure.COMMAND_FAILED),
        ("Permission denied, please try again.", ConfinedFailure.COMMAND_FAILED),
        ("curl: HTTP 403 Permission denied", ConfinedFailure.COMMAND_FAILED),
        ("touch: cannot touch '/etc/foo': Permission denied", ConfinedFailure.DENIED),
        ("bash: /root/a.txt: 权限不够", ConfinedFailure.DENIED),
    ],
)
def test_landlock_classify_failure_avoids_auth_false_positive(
    tmp_path: Path, stderr: str, expected: ConfinedFailure
) -> None:
    provider = LandlockProvider(8)
    confined = provider.confine(
        ["bash", "-c", "ignored"],
        SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path),
    )
    assert classify_failure(confined, 1, stderr) is expected


# ---------- 5. 子代理名额取消泄漏防护 ----------


async def test_subagent_slot_released_on_cancel_during_worktree_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    llm = _ScriptedLLM([])
    reg = build_default_registry(tmp_path)
    agent = Agent(llm=llm, registry=reg, approval_service=ApprovalService(session, []))  # type: ignore[arg-type]

    entered = asyncio.Event()

    def _blocking_create(*_args: Any, **_kwargs: Any) -> Any:
        entered.set()
        time.sleep(2.0)
        raise RuntimeError("should be cancelled")

    monkeypatch.setattr(agent._worktree_store, "create", _blocking_create)
    call = ToolCall(
        id="sub_1",
        name="subagent",
        arguments=json.dumps(
            {
                "description": "cancel test",
                "prompt": "do work",
                "isolation": "worktree",
            }
        ),
    )
    task = asyncio.create_task(agent._run_subagent(call, session))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    assert agent._subagents.active == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert agent._subagents.active == 0


# ---------- 6. RepeatGuard 只拦触发重复的调用 ----------


async def test_repeat_guard_only_blocks_repeating_call_in_same_batch(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    reg = ToolRegistry(tmp_path)
    ran: list[str] = []

    class _Arg(BaseModel):
        k: str

    async def _handler(args: _Arg, _ctx: ToolContext) -> str:
        ran.append(args.k)
        return f"ok:{args.k}"

    reg.register(Tool("ping", "ping", _Arg, _handler, read_only=True))

    steps: list[tuple[str, list[ToolCall], str | None]] = [
        ("", [ToolCall(id=f"p{i}", name="ping", arguments='{"k":"dup"}')], "tool_calls")
        for i in range(1, REPEAT_STOP_AT)
    ]
    # 第 REPEAT_STOP_AT 次与一个正常调用同批：dup 被拦，good 仍正常执行
    steps.append(
        (
            "",
            [
                ToolCall(id="p_stop", name="ping", arguments='{"k":"dup"}'),
                ToolCall(id="p_good", name="ping", arguments='{"k":"good"}'),
            ],
            "tool_calls",
        )
    )
    agent = Agent(
        llm=_ScriptedLLM(steps),  # type: ignore[arg-type]
        registry=reg,
        approval_service=ApprovalService(session, []),
    )
    with pytest.raises(AgentError) as exc_info:
        await agent.run(session, "repeat test")
    assert exc_info.value.status is TurnStatus.REPEAT_STOP
    assert "good" in ran
    assert ran.count("dup") == REPEAT_STOP_AT - 1
    events = _read_events(store, session.id)
    good_ev = next(
        e for e in events if e.get("type") == "tool/executed" and e.get("call_id") == "p_good"
    )
    stop_ev = next(
        e for e in events if e.get("type") == "tool/executed" and e.get("call_id") == "p_stop"
    )
    assert good_ev["status"] == "ok"
    assert stop_ev["status"] == "blocked"
    assert stop_ev["reason_code"] == "REPEAT_STOP"


# ---------- 7. 并行批次 approval_delta 区间并集 ----------


def test_merge_intervals_ms_deduplicates_overlap() -> None:
    assert merge_intervals_ms([]) == 0
    assert merge_intervals_ms([(1.0, 1.5), (1.1, 1.6)]) == 600
    assert merge_intervals_ms([(1.0, 1.2), (1.5, 1.8), (1.1, 1.3)]) == 600


# ---------- 8. /goal --check 接入 tool/executed、掩盖失败与 goal/evaluated ----------


async def test_goal_check_emits_telemetry_and_blocks_masked_failure(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    reg = ToolRegistry(tmp_path)

    class _CmdArg(BaseModel):
        command: str

    async def _fake_cmd(args: _CmdArg, _ctx: ToolContext) -> str:
        return f"退出码：0\nRan {args.command}\n2 failed, 10 passed in 0.5s"

    reg.register(Tool("run_command", "cmd", _CmdArg, _fake_cmd))
    session.set_goal("全部测试通过", check_command="pytest -q | tail -n 5")

    agent = Agent(
        llm=_ScriptedLLM([("已尝试修复", [], "stop")]),  # type: ignore[arg-type]
        registry=reg,
        approval_service=ApprovalService(session, []),
    )
    await agent.run(session, "请修复")
    assert session.goal is not None
    assert session.goal.status is GoalStatus.ACTIVE  # 掩盖失败不得判 MET
    events = _read_events(store, session.id)
    goal_tool = next(
        e
        for e in events
        if e.get("type") == "tool/executed" and str(e.get("call_id", "")).startswith("goal_check_")
    )
    assert goal_tool["cmd"]["is_verify"] is True
    assert goal_tool["status"] == "failed"
    goal_eval = next(e for e in events if e.get("type") == "goal/evaluated")
    assert goal_eval["verdict"] == "not_met"
    assert goal_eval["command"] == "pytest -q | tail -n 5"
    assert goal_eval["masked_failure"] is not None
    assert goal_eval["rounds"] == 1
    assert goal_eval["token_budget"] is None
    assert isinstance(goal_eval["tokens_used"], int)


# ---------- 9. telemetry.py 时间桶与 unaccounted ----------


def test_telemetry_harness_buckets_and_unaccounted() -> None:
    assert "context_assembly" in HARNESS_BUCKETS
    assert "other" in HARNESS_BUCKETS
    acc = TurnAccumulator(
        turn_id="t1", trigger="user", agent="main", model="m", reasoning_effort=None
    )
    acc.add_harness("context_assembly", 20)
    acc.add_harness("unknown_bucket_xyz", 15)
    acc.add_llm(duration_ms=100, ttft_ms=10, reasoning_ms=0, generation_ms=90)
    acc.add_tool_batch(50, [("reading", 50)])
    timing = acc.timing_dict(wall_ms=250)
    assert timing["harness_breakdown"]["context_assembly"] == 20
    assert timing["harness_breakdown"]["other"] == 15
    assert timing["harness_breakdown"]["hooks"] == 0
    assert timing["unaccounted"] == 250 - (100 + 50 + 35)


# ---------- 10. LLM param_fallback_count 与取消调用遥测 ----------


async def test_llm_distinguishes_param_fallback_from_transport_retry() -> None:
    class _ChunkStream:
        def __aiter__(self) -> AsyncIterator[Any]:
            return self._gen()

        async def _gen(self) -> AsyncIterator[Any]:
            yield SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        delta=SimpleNamespace(content="ok", tool_calls=None),
                    )
                ],
            )

        async def close(self) -> None:
            return None

    class _Completions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **_kwargs: Any) -> _ChunkStream:
            self.calls += 1
            if self.calls == 1:
                req = httpx2.Request("POST", "https://example.test/v1/chat/completions")
                resp = httpx2.Response(400, request=req)
                raise APIStatusError(
                    "unknown parameter parallel_tool_calls",
                    response=resp,  # type: ignore[arg-type]
                    body={"error": {"message": "parallel_tool_calls"}},
                )
            return _ChunkStream()

    llm = LLM(
        _settings(),
        client=SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),  # type: ignore[arg-type]
    )
    tools: Any = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
    events = [e async for e in llm.stream_turn([{"role": "user", "content": "hi"}], tools=tools)]
    done = events[-1]
    assert isinstance(done, TurnComplete)
    assert done.retry_count == 0
    assert done.param_fallback_count == 1
    assert done.retry_reasons == ()
    assert llm.last_param_fallback_count == 1


async def test_cancelled_llm_call_emits_cancelled_telemetry(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)

    class _SlowLLM:
        api_kind = "openai-chat"
        provider_id = "test"
        model_name = "test-model"
        last_retry_stats = (0, 0)
        last_param_fallback_count = 0
        last_retry_reasons: tuple[str, ...] = ()

        async def stream_turn(self, *_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(30)
            yield TurnComplete(turn=AssistantTurn(content="never"))

    agent = Agent(
        llm=_SlowLLM(),  # type: ignore[arg-type]
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(session, []),
    )
    task = asyncio.create_task(agent.run(session, "slow"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    events = _read_events(store, session.id)
    llm_ev = next(e for e in events if e.get("type") == "llm/call")
    assert llm_ev["status"] == "cancelled"
    assert llm_ev["error_kind"] == "cancelled"


# ---------- 11. remembered 审批、defer_builtin_tools 继承、harness、spill_ref、context ----------


async def test_remembered_approval_counted_separately_and_fresh_turn_harness(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    reg = ToolRegistry(tmp_path)

    class _Arg(BaseModel):
        x: str = "1"

    async def _ext(_args: _Arg, _ctx: ToolContext) -> str:
        return "ext-ok"

    reg.register(
        Tool(
            "ext_op",
            "ext",
            _Arg,
            _ext,
            source="mcp:srv",
            requires_approval=True,
            approval_reason="外部操作",
        )
    )
    session.add_approval_rule("ext_op")

    async def _never_called(request: ApprovalRequest) -> ApprovalOutcome:
        del request
        raise AssertionError("已记忆规则不应弹窗询问")

    agent = Agent(
        llm=_ScriptedLLM(
            [
                ("", [ToolCall(id="e1", name="ext_op", arguments="{}")], "tool_calls"),
                ("done1", [], "stop"),
                ("done2", [], "stop"),
            ]
        ),  # type: ignore[arg-type]
        registry=reg,
        approval_service=ApprovalService(session, [_never_called]),
        defer_builtin_tools=True,
    )
    await agent.run(session, "first")
    await agent.run(session, "second")

    events = _read_events(store, session.id)
    turn_started = [e for e in events if e.get("type") == "turn/started"]
    turn_done = [e for e in events if e.get("type") == "turn/completed"]
    assert turn_done[0]["counts"]["approvals_asked"] == 0
    assert turn_done[0]["counts"]["approvals_remembered"] == 1
    assert "unaccounted" in turn_done[0]["timing_ms"]
    # 第二回合 turn/started 不应残留上一回合的 prompt_hash/tools_hash
    assert turn_started[1]["harness"]["prompt_hash"] is None
    assert turn_started[1]["harness"]["tools_hash"] is None
    assert turn_done[1]["harness"]["prompt_hash"] is not None

    # 子代理继承 defer_builtin_tools
    child_sess = store.create(cwd=tmp_path)
    child_agent = agent._make_child_agent(
        child_sess,
        label="sub",
        llm=agent._llm,
        model=None,
        effort=None,
        registry=reg,
        notes=[],
        mcp_notes={},
        max_turns=2,
        on_status=lambda *_: None,
    )
    assert child_agent._defer_builtin_tools is True


async def test_search_tools_records_spill_ref_in_meta(tmp_path: Path) -> None:
    target = tmp_path / "big.txt"
    target.write_text(
        "\n".join(f"match_{i:04d} " + "x" * 120 for i in range(150)), encoding="utf-8"
    )
    meta = ToolExecMeta()
    reg = ToolRegistry(tmp_path)
    search_tools.register_search_tools(reg)
    from xsgent.agent.tools import _CURRENT_TELEMETRY

    tok = _CURRENT_TELEMETRY.set(meta)
    try:
        out = await reg.execute(
            "grep", json.dumps({"pattern": "match_", "output_mode": "content", "head_limit": 200})
        )
    finally:
        _CURRENT_TELEMETRY.reset(tok)
    assert "ref=out-" in out
    assert meta.spill_ref is not None and meta.spill_ref.startswith("out-")


def test_context_build_request_messages_handles_large_turn() -> None:
    history: list[Any] = [{"role": "user", "content": "start"}]
    for i in range(40):
        history.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "r"}}],
            }
        )
        history.append({"role": "tool", "tool_call_id": f"c{i}", "content": "a" * 3000})
    result = build_request_messages("sys", history, max_tokens=2000)
    assert result.shortened_tool_messages > 0 or result.dropped_messages > 0
    assert result.messages[0]["role"] == "system"
    assert result.messages[1]["role"] == "user"


# ---------- 12. Swarm token_budget 与子代理超时阶段性成果 ----------


async def test_swarm_token_budget_stops_dispatch_and_emits_event(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    coord = store.create(cwd=tmp_path)
    child = store.create(cwd=tmp_path)
    child.record_usage(TokenUsage(prompt_tokens=60, completion_tokens=50, total_tokens=110))
    board = TaskBoard(tmp_path / "board.jsonl")
    task = await board.create("t1", description="task", actor="coord")

    notices: list[str] = []
    emitted: list[tuple[str, dict[str, Any]]] = []
    worker_agent = Agent(
        llm=_ScriptedLLM([]),  # type: ignore[arg-type]
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(child, []),
    )
    runtime = SwarmRuntime(
        board=board,
        registry=ToolRegistry(tmp_path),
        experts={},
        factory=lambda *_args: asyncio.sleep(0, result=(worker_agent, child)),  # type: ignore[arg-type]
        on_notice=notices.append,
        on_event=lambda t, p: emitted.append((t, p)),
        token_budget=100,
    )
    runtime.workers["w1"] = Worker(
        name="w1", spec=None, verifier=False, agent=worker_agent, session=child
    )
    await runtime._run_worker(runtime.workers["w1"])
    assert runtime.budget_exceeded is True
    assert any(
        t == "swarm/budget_exceeded" and p == {"budget": 100, "used": 110} for t, p in emitted
    )
    assert any("token 预算" in n for n in notices)
    # task 未被领取
    assert board.tasks[task.id].status == "pending"
    assert coord.id != child.id


async def test_subagent_timeout_preserves_partial_result(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    reg = ToolRegistry(tmp_path)

    class _Arg(BaseModel):
        n: int = 1

    async def _slow_tool(_args: _Arg, _ctx: ToolContext) -> str:
        await asyncio.sleep(5)
        return "late"

    reg.register(Tool("slow", "slow", _Arg, _slow_tool, read_only=True))

    class _PartialLLM:
        api_kind = "openai-chat"
        provider_id = "test"
        model_name = "test-model"
        last_retry_stats = (0, 0)
        last_param_fallback_count = 0
        last_retry_reasons: tuple[str, ...] = ()

        async def stream_turn(self, *_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
            yield TextDelta("已完成初步定位：问题在模块 A")
            yield TurnComplete(
                turn=AssistantTurn(
                    content="已完成初步定位：问题在模块 A",
                    tool_calls=[ToolCall(id="s1", name="slow", arguments="{}")],
                ),
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                finish_reason="tool_calls",
            )

    agent = Agent(
        llm=_PartialLLM(),  # type: ignore[arg-type]
        registry=reg,
        approval_service=ApprovalService(session, []),
    )
    agent._subagents.timeout_seconds = 0.2
    call = ToolCall(
        id="sub_to",
        name="subagent",
        arguments=json.dumps({"description": "timeout test", "prompt": "investigate"}),
    )
    out = await agent._run_subagent(call, session)
    assert "SUBAGENT_TIMEOUT" in out
    assert "已完成初步定位：问题在模块 A" in out
    events = _read_events(store, session.id)
    sub_done = next(e for e in events if e.get("type") == "subagent/completed")
    assert sub_done["status"] == "timeout"
    assert sub_done["partial_result_preserved"] is True


async def test_swarm_start_passes_token_budget(tmp_path: Path) -> None:
    """swarm_start 应校验并透传 token_budget 到 SwarmRuntime。"""
    from pydantic import ValidationError

    from xsgent.agent.orchestration import StartSwarmArgs

    parsed = StartSwarmArgs.model_validate({"max_workers": 2, "token_budget": 5000})
    assert parsed.token_budget == 5000
    with pytest.raises(ValidationError):
        StartSwarmArgs.model_validate({"max_workers": 2, "token_budget": 0})
    with pytest.raises(ValidationError):
        StartSwarmArgs.model_validate({"max_workers": 2, "token_budget": True})

    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    agent = Agent(
        llm=_ScriptedLLM([]),  # type: ignore[arg-type]
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(session, []),
    )
    try:
        out = await agent._execute_tool_inner(
            ToolCall(
                id="sw_1",
                name="swarm_start",
                arguments=json.dumps({"max_workers": 2, "token_budget": 1234}),
            ),
            session,
        )
        assert "最多 2 名成员" in out
        assert session.swarm is not None
        assert session.swarm.token_budget == 1234
    finally:
        await agent._shutdown_swarm()


async def test_subagent_timeout_preserves_streamed_text_fallback(tmp_path: Path) -> None:
    """子代理在流式回复输出一半时超时，也应兜底保留已流式收到的阶段性文本。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)

    class _StreamingTimeoutLLM:
        api_kind = "openai-chat"
        provider_id = "test"
        model_name = "test-model"
        last_retry_stats = (0, 0)
        last_param_fallback_count = 0
        last_retry_reasons: tuple[str, ...] = ()

        async def stream_turn(self, *_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
            yield TextDelta("正在分析日志，已定位疑似瓶颈函数 foo()")
            await asyncio.sleep(5)
            yield TurnComplete(turn=AssistantTurn(content="never"))

    agent = Agent(
        llm=_StreamingTimeoutLLM(),  # type: ignore[arg-type]
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(session, []),
    )
    agent._subagents.timeout_seconds = 0.2
    call = ToolCall(
        id="sub_stream_to",
        name="subagent",
        arguments=json.dumps({"description": "stream timeout", "prompt": "analyze"}),
    )
    out = await agent._run_subagent(call, session)
    assert "SUBAGENT_TIMEOUT" in out
    assert "正在分析日志，已定位疑似瓶颈函数 foo()" in out
    events = _read_events(store, session.id)
    sub_done = next(e for e in events if e.get("type") == "subagent/completed")
    assert sub_done["status"] == "timeout"
    assert sub_done["partial_result_preserved"] is True
    assert "foo()" in (sub_done.get("summary") or "")

