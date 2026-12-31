"""统一分支协作引擎 Phase 1 验收测试（对照设计 0017 §7 Phase 1）。

覆盖范围：
1. wait=True, keep_alive=False 一步完成，无额外仪式感；
2. wait=False 并发 3 分支 + 真实 Agent 步间 soft 热注入 + hard 流式打断重算 + sleep 提前唤醒；
3. context="fork" 未闭合 tool_calls 安全清洗、不污染父会话、长 tool 输出头尾截断；
4. depends_on DAG 排队自动拉起、上游交接注入、失败级联 blocked 上报 Trunk、满槽位守卫；
5. verify=True 自动验收闭环：拒绝自然语言放行（重试+branch/review_invalid）、退回复用同一上下文
   与同一真实 git worktree 续修、超 max_review_rounds 上报 Trunk；
6. 默认上下文策略（branch_default_context）与 /swarm 预设覆盖；
7. signal_emit / facts_read 去重与游标 / branch_wait(until=signal|review|any|done)；
8. LRU 回收、token_budget、错误码、离线快照与 graph.jsonl 树重建、schemas 矩阵、config 键与回退。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from _runtime_factories import make_agent, make_branch_engine
from pydantic import ValidationError

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import (
    ACTIVE_STATES,
    BRANCH_AMBIGUOUS,
    BRANCH_BUDGET_EXCEEDED,
    BRANCH_DEPENDENCY_INVALID,
    BRANCH_DEPTH_EXCEEDED,
    BRANCH_LIMIT_REACHED,
    BRANCH_NAME_CONFLICT,
    BRANCH_NOT_FOUND,
    BRANCH_NOT_RESUMABLE,
    MAX_REVIEW_SUMMARY_CHARS,
    ROUTE_PLAN_SCHEMA,
    SIGNAL_INVALID,
    VERIFIER_NOTE,
    BranchControlError,
    BranchEngine,
    BranchHandle,
    BranchReviewArgs,
    BranchSnapshot,
    BranchSpawnArgs,
    BranchSpec,
    BranchTurnResult,
    InboxEnvelope,
    allowed_worktree_tools,
    branch_tool_schemas,
    find_branch_snapshot,
    format_action_summary,
    format_verifier_note,
    load_branch_snapshots,
    load_graph_events,
    reconstruct_branch_tree,
    render_graph_ascii,
    resolve_context_mode,
    sanitize_fork_messages,
)
from xsgent.agent.session import Session, SessionStore, create_child_session, fork_session
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry
from xsgent.agent.worktrees import WorktreeStore
from xsgent.app.turns import swarm_command
from xsgent.config import (
    DEFAULT_BRANCH_DEFAULT_CONTEXT,
    DEFAULT_BRANCH_MAX_ACTIVE_ROUTERS,
    DEFAULT_BRANCH_PRUNE_POLICY,
    DEFAULT_BRANCH_ROUTER_DEBOUNCE_MS,
    DEFAULT_BRANCH_ROUTER_EFFORT,
    DEFAULT_BRANCH_ROUTER_ENABLED,
    DEFAULT_MAX_ACTIVE_BRANCHES,
    DEFAULT_MAX_BRANCH_DEPTH,
    DEFAULT_MAX_IDLE_BRANCHES,
    ConfigError,
    load_settings,
)
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete


class _StepLLM:
    """可编程流式假模型：每次调用按脚本产出工具调用、文本或慢流（供 hard 转向打断）。"""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.seen_messages: list[list[dict[str, Any]]] = []
        self.calls = 0

    async def stream_turn(
        self,
        messages: Sequence[Any],
        tools: Sequence[Any] = (),
    ) -> AsyncIterator[Any]:
        del tools
        snapshot = [dict(cast(dict[str, Any], m)) for m in messages]
        self.seen_messages.append(snapshot)
        self.calls += 1
        result = self._handler(self.calls, snapshot)
        if asyncio.iscoroutine(result):
            result = await result
        if hasattr(result, "__aiter__"):
            async for ev in result:
                yield ev
            return
        turn, usage = result
        if turn.content:
            yield TextDelta(turn.content)
        yield TurnComplete(turn=turn, usage=usage)

    async def aclose(self) -> None:
        pass


def _make_registry(tmp_path: Path, extra: Sequence[Tool] = ()) -> ToolRegistry:
    from pydantic import BaseModel

    class _NoopArgs(BaseModel):
        tag: str = ""

    async def _noop(args: _NoopArgs, ctx: ToolContext) -> str:
        del ctx
        return f"ok:{args.tag}"

    reg = ToolRegistry(tmp_path)
    for tool in [Tool("probe", "探测工具", _NoopArgs, _noop, read_only=True), *extra]:
        reg.register(tool)
    return reg


def _make_session(tmp_path: Path, session_id: str = "root-1") -> Session:
    return Session(
        id=session_id,
        created_at="2026-12-25T22:00:00+08:00",
        cwd=str(tmp_path),
    )


def _git_init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)


def _has_broken_tool_pairing(messages: Sequence[dict[str, Any]]) -> bool:
    idx = 0
    while idx < len(messages):
        msg = messages[idx]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            expected = {
                str(tc["id"]) for tc in msg["tool_calls"] if isinstance(tc, dict) and tc.get("id")
            }
            end = idx + 1
            seen: set[str] = set()
            while end < len(messages) and messages[end].get("role") == "tool":
                seen.add(str(messages[end].get("tool_call_id") or ""))
                end += 1
            if not expected.issubset(seen):
                return True
            idx = end
            continue
        if msg.get("role") == "tool":
            return True
        idx += 1
    return False


def test_swarm_model_is_session_local_and_replayed(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = store.create(tmp_path)
    root.set_model("main")
    renderer = Mock()
    assert swarm_command("model group/swam", root, renderer) is None
    assert root.model == "main"
    assert store.load(root.id).branch_model == "group/swam"
    assert fork_session(root, 0).branch_model == "group/swam"
    assert store.create(tmp_path).branch_model is None
    swarm_command("model invalid name", root, renderer)
    renderer.error.assert_called_once()
    assert root.branch_model == "group/swam"
    swarm_command("model reset", root, renderer)
    assert store.load(root.id).branch_model is None
    assert store.load(root.id).model == "main"


async def test_cancelled_branch_reports_child_usage(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def handler(step: int, messages: Any) -> Any:
        if step == 1:
            return (
                AssistantTurn(
                    content="", tool_calls=[ToolCall(id="p", name="probe", arguments='{"tag":"a"}')]
                ),
                TokenUsage(
                    prompt_tokens=100, completion_tokens=20, total_tokens=120, cached_tokens=40
                ),
            )
        started.set()
        await asyncio.Event().wait()

    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    agent = make_agent(
        llm=cast(Any, _StepLLM(handler)),
        registry=_make_registry(tmp_path),
        approval_service=ApprovalService(session),
        auto_compact=False,
    )
    engine = agent._ensure_branch_engine(session)
    try:
        await engine.spawn(BranchSpec(name="worker", description="d", prompt="p", wait=False))
        await asyncio.wait_for(started.wait(), 5)
        await engine.stop("worker")
        snap = engine.resolve("worker").snapshot
        assert snap.state == "cancelled"
        assert snap.usage["total_tokens"] == engine.total_tokens_used() == 120
        assert snap.usage["cached_tokens"] == 40
        assert session.path is not None
        events = [json.loads(line) for line in session.path.read_text().splitlines()]
        assert [e["usage"] for e in events if e["type"] == "branch/completed"] == [snap.usage]
    finally:
        await agent.aclose()


@pytest.mark.parametrize("reason", ["user", "urgent"])
async def test_explicit_wait_interrupts_without_consuming_input(
    tmp_path: Path, reason: str
) -> None:
    session = _make_session(tmp_path)
    agent = make_agent(
        llm=cast(Any, _StepLLM(None)),
        registry=_make_registry(tmp_path),
        approval_service=ApprovalService(session),
    )
    engine = agent._ensure_branch_engine(session)

    async def runner(*args: Any) -> BranchTurnResult:
        await asyncio.Event().wait()
        raise AssertionError

    engine.set_runner(runner)
    try:
        await engine.spawn(BranchSpec(name="busy", description="d", prompt="p", wait=False))
        call = ToolCall(id="w", name="branch_wait", arguments='{"until":"any"}')
        task = asyncio.create_task(agent._run_branch_tool(call, session))
        await asyncio.sleep(0)
        engine.emit_signal("busy", kind="fact", summary="普通", source="test", route="trunk")
        assert (await engine.wait(interruptible=True, timeout_seconds=0))["timed_out"]
        if reason == "user":
            engine.notify_user_input()
        else:
            engine.emit_signal("busy", kind="blocker", summary="紧急", source="test", route="trunk")
        result = json.loads(await asyncio.wait_for(task, 2))
        assert result["interrupted_by"] == reason and not result["timed_out"]
        assert result["pending"] and not result["reached"]
        assert (await engine.wait(timeout_seconds=0))["timed_out"]
        assert engine.has_pending_trunk_inbox()
        agent._inject_interjections(session)
        assert (await engine.wait(interruptible=True, timeout_seconds=0))["timed_out"]
    finally:
        await agent.aclose()


# ---- 用例 1：wait=True, keep_alive=False 一步完成 ------------------------------------


async def test_spawn_wait_true_completes_in_one_step(tmp_path: Path) -> None:
    """验收 1：wait=True, keep_alive=False 一步返回精简结果文本，无多余仪式感。"""

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        assert initial_messages == []
        assert "核查 eth0 统计" in prompt
        return BranchTurnResult(
            status="completed",
            answer="eth0 无丢包计数，排除驱动溢出。",
            usage={"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
        )

    engine = make_branch_engine(
        parent_session_id="root-1",
        snapshot_dir=tmp_path / "branches",
        runner=runner,
    )
    out = await engine.spawn(
        BranchSpec(
            name="quick-check",
            description="快速核查网卡",
            prompt="核查 eth0 统计",
            wait=True,
            keep_alive=False,
        )
    )
    assert isinstance(out, str)
    assert out == "eth0 无丢包计数，排除驱动溢出。"
    row = engine.status("quick-check")
    assert row["state"] == "completed"
    assert row["usage"]["total_tokens"] == 150
    assert row["usage"]["cached_tokens"] == 0
    assert row["usage"]["reasoning_tokens"] == 0


# ---- 用例 2：并发 3 分支 + 真实 Agent 步间热注入 + hard 转向 + sleep 唤醒 -----------


async def test_concurrent_branches_soft_hot_injection_on_real_agent(tmp_path: Path) -> None:
    """验收 2：wait=False 并发 3 分支，运行中长循环分支在下一步工具边界立刻看到 soft 注入。"""
    step1_done = asyncio.Event()
    steer_sent = asyncio.Event()
    observed_injection: list[str] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del initial_messages
        if handle.snapshot.branch_id != "h-long":
            return BranchTurnResult(
                status="completed",
                answer=f"{handle.snapshot.branch_id} done",
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            )

        def on_llm(call_no: int, msgs: list[dict[str, Any]]) -> tuple[AssistantTurn, TokenUsage]:
            if call_no == 1:
                return (
                    AssistantTurn(
                        content="",
                        tool_calls=[ToolCall(id="c1", name="probe", arguments='{"tag":"s1"}')],
                    ),
                    TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                )
            for msg in msgs:
                content = str(msg.get("content") or "")
                if "立刻改查 PCIe 链路" in content:
                    observed_injection.append(content)
            assert observed_injection, f"第 {call_no} 步未看到步间热注入：{msgs}"
            return (
                AssistantTurn(content="已根据步间注入改查 PCIe 并完成。"),
                TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            )

        class _SyncProbeTool:
            def __init__(self) -> None:
                from pydantic import BaseModel

                class _Args(BaseModel):
                    tag: str = ""

                async def _exec(args: _Args, ctx: ToolContext) -> str:
                    del ctx
                    step1_done.set()
                    await asyncio.wait_for(steer_sent.wait(), timeout=5.0)
                    return f"probed:{args.tag}"

                self.tool = Tool("probe", "同步探测", _Args, _exec, read_only=True)

        child_session = create_child_session(
            _make_session(tmp_path), label=handle.snapshot.branch_id
        )
        handle.session_obj = child_session
        llm = _StepLLM(on_llm)
        reg = ToolRegistry(tmp_path)
        reg.register(_SyncProbeTool().tool)
        agent = make_agent(
            llm=cast(Any, llm),
            registry=reg,
            approval_service=ApprovalService(child_session),
            auto_compact=False,
            take_interjections=handle.drain_inbox,
            hard_steer_event=handle.hard_steer_event,
            on_envelope_injected=handle.record_envelope_injected,
            on_step_action=handle.record_action,
        )
        answer = await agent.run(child_session, prompt)
        return BranchTurnResult(
            status="completed",
            answer=answer,
            usage={
                "prompt_tokens": child_session.usage.prompt_tokens,
                "completion_tokens": child_session.usage.completion_tokens,
                "total_tokens": child_session.usage.total_tokens,
            },
        )

    engine = make_branch_engine(
        parent_session_id="root-1",
        snapshot_dir=tmp_path / "branches",
        max_active_branches=3,
        runner=runner,
    )
    r1 = await engine.spawn(
        BranchSpec(name="h-long", description="长线分支", prompt="持续排查", wait=False)
    )
    r2 = await engine.spawn(
        BranchSpec(name="h-fast-a", description="快速分支 A", prompt="快查 A", wait=False)
    )
    r3 = await engine.spawn(
        BranchSpec(name="h-fast-b", description="快速分支 B", prompt="快查 B", wait=False)
    )
    assert isinstance(r1, dict) and r1["state"] in ("starting", "running")
    assert isinstance(r2, dict) and isinstance(r3, dict)

    await asyncio.wait_for(step1_done.wait(), timeout=5.0)
    send_res = engine.send("h-long", "立刻改查 PCIe 链路", urgency="soft")
    assert send_res["queued"] is True
    assert send_res["woken"] is False
    steer_sent.set()

    wait_res = await engine.wait(
        ["h-long", "h-fast-a", "h-fast-b"], until="done", timeout_seconds=5
    )
    assert not wait_res["timed_out"]
    assert observed_injection and "[父级指令 · 来自 @trunk]" in observed_injection[0]

    long_status = engine.status("h-long")
    assert long_status["signals_received"] == 1
    assert any("probe(tag=s1)" in a for a in long_status["recent_actions"])
    graph_events = load_graph_events(tmp_path / "branches" / "graph.jsonl")
    assert any(
        ev["type"] == "branch/injected" and ev["branch_id"] == "h-long" for ev in graph_events
    )


async def test_hard_steer_interrupts_streaming_without_breaking_pairing(tmp_path: Path) -> None:
    """urgency=hard 在 LLM 流式阶段打断当前未落盘生成并立刻注入新指令重算，工具协议零撕裂。"""
    streaming_started = asyncio.Event()
    steer_event = asyncio.Event()
    inbox: list[InboxEnvelope] = []
    injected_events: list[tuple[InboxEnvelope, int]] = []
    saw_hard_on_rerun = False

    def handler(call_no: int, msgs: list[dict[str, Any]]) -> Any:
        nonlocal saw_hard_on_rerun
        if call_no == 1:
            return (
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="t1", name="probe", arguments='{"tag":"init"}')],
                ),
                TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )
        if call_no == 2:

            async def _slow_stream() -> AsyncIterator[Any]:
                streaming_started.set()
                yield TextDelta("正在盲查旧方向...")
                await asyncio.sleep(10.0)
                yield TurnComplete(
                    turn=AssistantTurn(content="不应该执行到这里"),
                    usage=TokenUsage(total_tokens=1),
                )

            return _slow_stream()
        # 第 3 次请求：断言没有未闭合 tool_call，且立刻看到 hard 指令
        assert not _has_broken_tool_pairing(msgs)
        saw_hard_on_rerun = any(
            "硬转向" in str(m.get("content") or "")
            and "改查内核 pstore" in str(m.get("content") or "")
            for m in msgs
        )
        return (
            AssistantTurn(content="已转向排查内核 pstore。"),
            TokenUsage(prompt_tokens=15, completion_tokens=8, total_tokens=23),
        )

    def drain() -> list[InboxEnvelope]:
        items = list(inbox)
        inbox.clear()
        return items

    llm = _StepLLM(handler)
    session = _make_session(tmp_path)
    agent = make_agent(
        llm=cast(Any, llm),
        registry=_make_registry(tmp_path),
        approval_service=ApprovalService(session),
        auto_compact=False,
        take_interjections=drain,
        hard_steer_event=steer_event,
        on_envelope_injected=lambda env, step: injected_events.append((env, step)),
    )
    run_task = asyncio.create_task(agent.run(session, "开始排查"))
    await asyncio.wait_for(streaming_started.wait(), timeout=5.0)
    inbox.append(
        InboxEnvelope(
            id="env-hard-1",
            kind="branch_steer",
            sender="trunk",
            text="改查内核 pstore",
            urgency="hard",
        )
    )
    steer_event.set()
    answer = await asyncio.wait_for(run_task, timeout=5.0)
    assert answer == "已转向排查内核 pstore。"
    assert saw_hard_on_rerun is True
    assert not _has_broken_tool_pairing(cast(list[dict[str, Any]], session.messages))
    assert len(injected_events) == 1 and injected_events[0][0].urgency == "hard"
    assert not steer_event.is_set()


async def test_sleep_wakes_on_inbox_envelope_not_system_permission(tmp_path: Path) -> None:
    """sleep 工具可被非 system_permission 的 InboxEnvelope 提前唤醒。"""
    queue: list[InboxEnvelope] = [
        InboxEnvelope(
            id="env-perm",
            kind="system_permission",
            sender="system",
            text="[系统权限变更] read-only",
        )
    ]

    def drain() -> list[InboxEnvelope]:
        items = list(queue)
        queue.clear()
        return items

    agent = make_agent(
        llm=cast(Any, _StepLLM(lambda _c, _m: (AssistantTurn("ok"), TokenUsage()))),
        registry=_make_registry(tmp_path),
        approval_service=ApprovalService(_make_session(tmp_path)),
        take_interjections=drain,
    )
    assert agent._has_pending_user_interjection() is False
    queue.append(
        InboxEnvelope(
            id="env-sig",
            kind="branch_signal",
            sender="router",
            text="关键线索到达",
            signal_id="sig-1",
            hop=1,
        )
    )
    assert agent._has_pending_user_interjection() is True


def test_recent_actions_bounded_to_five_and_120_chars() -> None:
    snap = BranchSnapshot(branch_id="b1", child_id="c1", parent_session_id="root")
    for step in range(1, 8):
        summary = format_action_summary(
            step, "run_command", '{"command": "' + "x" * 100 + '"}', "r" * 200
        )
        snap.append_action(summary)
    assert len(snap.recent_actions) == 5
    assert snap.recent_actions[0].startswith("step 3:")
    assert all(len(line) <= 120 for line in snap.recent_actions)


# ---- 用例 3：context="fork" 安全前缀清洗与防污染 ------------------------------------


def test_sanitize_fork_messages_strips_unclosed_tool_calls_and_truncates() -> None:
    """验收 3：剥离末尾未闭合 assistant(tool_calls) 与部分 tool 消息，不污染父会话并截断。"""
    huge_output = "HEAD-" + ("A" * 5000) + "-TAIL"
    parent_messages: list[dict[str, Any]] = [
        {"role": "user", "content": "问题 1"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "done-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "done-1", "content": huge_output},
        {"role": "assistant", "content": "已完成第一轮分析"},
        # 末尾未闭合批次（2 个 call 只回答了 1 个，另 1 个是正在触发 branch_spawn 的调用）
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "open-1",
                    "type": "function",
                    "function": {"name": "probe", "arguments": "{}"},
                },
                {
                    "id": "open-2",
                    "type": "function",
                    "function": {"name": "branch_spawn", "arguments": "{}"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "open-1", "content": "partial result"},
    ]
    parent_copy = json.dumps(parent_messages, ensure_ascii=False)

    forked = sanitize_fork_messages(
        parent_messages,
        max_context_tokens=1000,  # 50% 预算 = 500 tokens，逼触发长 tool 截断
        instruction="独立排查 H2 假设",
    )

    # 父会话完全未被修改
    assert json.dumps(parent_messages, ensure_ascii=False) == parent_copy
    # 未闭合末尾被剥离，只剩闭合前缀 + [分支起点]
    assert not _has_broken_tool_pairing(forked)
    assert all(m.get("tool_call_id") not in ("open-1", "open-2") for m in forked)
    assert forked[-1]["role"] == "user"
    assert forked[-1]["content"].startswith("[分支起点]\n独立排查 H2 假设")
    # 过长历史 tool 输出在子副本内被截断（保留头尾或替换为占位符）
    tool_msg = next(m for m in forked if m.get("role") == "tool")
    assert len(tool_msg["content"]) < len(huge_output)


# ---- 用例 4：depends_on DAG 依赖唤醒与失败级联 blocked -------------------------------


async def test_depends_on_queues_hands_off_and_cascades_blocked(tmp_path: Path) -> None:
    """验收 4：前置完成自动拉起下游并注入摘要；前置失败时下游转 blocked 并上报 Trunk。"""
    upstream_gate = asyncio.Event()
    received_downstream_prompt: list[str] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del initial_messages
        bid = handle.snapshot.branch_id
        if bid == "up-ok":
            await upstream_gate.wait()
            return BranchTurnResult(status="completed", answer="已定位根因：rx_missed 溢出")
        if bid == "down-ok":
            received_downstream_prompt.append(prompt)
            return BranchTurnResult(status="completed", answer="修复补丁已验证")
        if bid == "up-fail":
            return BranchTurnResult(status="failed", error="远端节点不可达")
        return BranchTurnResult(status="completed", answer="should not run")

    engine = make_branch_engine(
        parent_session_id="root-1",
        snapshot_dir=tmp_path / "branches",
        max_active_branches=1,
        runner=runner,
    )
    up = await engine.spawn(
        BranchSpec(
            name="up-ok",
            description="上游排查",
            prompt="查根因",
            wait=False,
            worktree_id="wt-up",
        )
    )
    assert isinstance(up, dict)
    # 直接非 queued 的 spawn 满槽位必须立即报 BRANCH_LIMIT_REACHED（不排队防死锁）
    with pytest.raises(BranchControlError) as exc_limit:
        engine.spawn_handle(
            BranchSpec(name="overflow", description="超额", prompt="立刻跑", wait=False)
        )
    assert exc_limit.value.code == BRANCH_LIMIT_REACHED

    # depends_on 未就绪 -> queued（不占槽位、零 token）
    down = await engine.spawn(
        BranchSpec(
            name="down-ok",
            description="下游修复",
            prompt="根据根因修复",
            depends_on=("up-ok",),
            wait=True,
        )
    )
    assert isinstance(down, dict) and down["state"] == "queued"
    assert engine.active_count == 1

    upstream_gate.set()
    wait_ok = await engine.wait(["up-ok", "down-ok"], until="done", timeout_seconds=5)
    assert not wait_ok["timed_out"]
    assert engine.status("down-ok")["state"] == "completed"
    assert received_downstream_prompt
    assert "rx_missed 溢出" in received_downstream_prompt[0]
    assert "wt-up" in received_downstream_prompt[0]

    # 前置失败 -> 下游转 blocked 并向 Trunk 投递 branch_escalation
    fail_up_gate = asyncio.Event()

    async def runner_fail(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del prompt, initial_messages
        if handle.snapshot.branch_id == "up-fail":
            await fail_up_gate.wait()
            return BranchTurnResult(status="failed", error="远端节点不可达")
        return BranchTurnResult(status="completed", answer="unreachable")

    engine2 = make_branch_engine(
        parent_session_id="root-2",
        snapshot_dir=tmp_path / "branches-fail",
        runner=runner_fail,
    )
    await engine2.spawn(BranchSpec(name="up-fail", description="会失败", prompt="x", wait=False))
    down_blocked = await engine2.spawn(
        BranchSpec(
            name="down-wait",
            description="下游",
            prompt="y",
            depends_on=("up-fail",),
            wait=False,
        )
    )
    assert isinstance(down_blocked, dict) and down_blocked["state"] == "queued"
    fail_up_gate.set()
    await engine2.wait(["up-fail", "down-wait"], until="done", timeout_seconds=5)
    assert engine2.status("down-wait")["state"] == "blocked"
    trunk_msgs = engine2.drain_trunk_inbox()
    assert any(m.kind == "branch_escalation" and "down-wait" in m.text for m in trunk_msgs)

    # 引用已失败/不存在依赖报 BRANCH_DEPENDENCY_INVALID
    with pytest.raises(BranchControlError) as exc_dep:
        engine2.spawn_handle(
            BranchSpec(name="bad-dep", description="bad", prompt="p", depends_on=("up-fail",))
        )
    assert exc_dep.value.code == BRANCH_DEPENDENCY_INVALID
    with pytest.raises(BranchControlError) as exc_missing:
        engine2.spawn_handle(
            BranchSpec(name="bad-dep2", description="bad", prompt="p", depends_on=("nope",))
        )
    assert exc_missing.value.code == BRANCH_DEPENDENCY_INVALID


# ---- 用例 5：verify=True 自动验收闭环 + 真实 git worktree 复用 -----------------------


async def test_verify_loop_rejects_prose_reuses_context_and_worktree(tmp_path: Path) -> None:
    """验收 5：verify=True 拒绝自然语言放行；approve=False 复用同一上下文与同一 worktree 续修。"""
    repo = tmp_path / "repo"
    _git_init_repo(repo)
    wt_store = WorktreeStore(repo)
    wt_rec = wt_store.create("fix-wt", write_scopes=["app.py"])

    worker_sessions: list[int] = []
    worker_worktrees: list[str | None] = []
    worker_prompts: list[str] = []
    verifier_calls = 0

    engine_holder: list[BranchEngine] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        nonlocal verifier_calls
        del initial_messages
        engine = engine_holder[0]
        if handle.reviewer_of is None:
            if handle.session_obj is None:
                handle.session_obj = object()
            worker_sessions.append(id(handle.session_obj))
            worker_worktrees.append(handle.worktree_id)
            worker_prompts.append(prompt)
            wt_path = Path(wt_rec.path)
            if len(worker_sessions) == 1:
                (wt_path / "app.py").write_text("value = 2\n", encoding="utf-8")
                return BranchTurnResult(status="completed", answer="已改 value=2")
            (wt_path / "app.py").write_text("value = 42\n", encoding="utf-8")
            return BranchTurnResult(status="completed", answer="已按验收意见改为 value=42")

        # verifier 分支
        verifier_calls += 1
        if verifier_calls in (1, 2):
            # 第 1 轮首次 + 第 1 轮追问重试均不调 branch_review，只说自然语言通过 -> 必须安全退回！
            return BranchTurnResult(status="completed", answer="LGTM! 看起来完全通过了！")
        assert "app.py" in prompt and "diff_stat" in prompt
        engine.submit_review(
            handle.reviewer_of,
            approve=True,
            feedback="value=42 符合验收标准",
            reviewer=handle.snapshot.branch_id,
        )
        return BranchTurnResult(status="completed", answer="验收通过")

    engine = make_branch_engine(
        parent_session_id="root-wt",
        snapshot_dir=tmp_path / "branches",
        max_active_branches=1,  # 证明 target 释放槽位后 verifier 不会死锁
        worktree_store=wt_store,
        runner=runner,
    )
    engine_holder.append(engine)

    result = await engine.spawn(
        BranchSpec(
            name="fix-1",
            description="修改 app.py",
            prompt="把 value 改为 42",
            isolation="worktree",
            worktree_id=wt_rec.id,
            acceptance="app.py 中 value 改为 42",
            verify=True,
            wait=True,
        )
    )
    assert isinstance(result, str) and "value=42" in result
    assert engine.status("fix-1")["state"] == "completed"
    # 同一上下文对象、同一 worktree_id 被复用！
    assert len(worker_sessions) == 2
    assert worker_sessions[0] == worker_sessions[1]
    assert worker_worktrees == [wt_rec.id, wt_rec.id]
    assert "验收退回意见" in worker_prompts[1]
    assert engine.status("fix-1")["review_rounds"] == 1
    assert verifier_calls == 3

    graph_events = load_graph_events(tmp_path / "branches" / "graph.jsonl")
    etypes = [ev["type"] for ev in graph_events]
    assert "branch/review_missing" in etypes
    assert "branch/review_retry" in etypes
    assert "branch/review_invalid" in etypes
    assert "branch/reviewed" in etypes


async def test_verify_max_review_rounds_escalates_to_trunk(tmp_path: Path) -> None:
    """超过 max_review_rounds=3 后停止循环、置为 blocked 并通知 Trunk。"""
    engine_holder: list[BranchEngine] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del prompt, initial_messages
        if handle.reviewer_of is None:
            return BranchTurnResult(status="completed", answer="尝试修复")
        engine_holder[0].submit_review(
            handle.reviewer_of,
            approve=False,
            feedback="仍未通过单测",
            reviewer=handle.snapshot.branch_id,
        )
        return BranchTurnResult(status="completed", answer="退回")

    engine = make_branch_engine(
        parent_session_id="root-rev",
        snapshot_dir=tmp_path / "branches",
        max_review_rounds=3,
        runner=runner,
    )
    engine_holder.append(engine)
    out = await engine.spawn(
        BranchSpec(
            name="fix-loop",
            description="反复退回",
            prompt="fix",
            acceptance="修复后通过单测",
            verify=True,
            wait=True,
        )
    )
    assert isinstance(out, str) and "blocked" in out
    assert engine.status("fix-loop")["state"] == "blocked"
    assert engine.status("fix-loop")["review_rounds"] == 3
    msgs = engine.drain_trunk_inbox()
    assert any(m.kind == "branch_escalation" and "max_review_rounds=3" in m.text for m in msgs)


# ---- 用例 6：默认上下文策略与 /swarm 预设覆盖 ---------------------------------------


async def test_context_mode_defaults_and_swarm_preset_override(tmp_path: Path) -> None:
    """验收 6：默认 summary（受配置控制）；/swarm 默认 fork；显式覆盖最优先。"""
    assert resolve_context_mode(None) == "summary"
    assert resolve_context_mode(None, default_context="clean") == "clean"
    assert resolve_context_mode(None, default_context="summary", mode_default="fork") == "fork"
    assert (
        resolve_context_mode("clean", default_context="summary", mode_default="fork") == "clean"
    )
    assert (
        resolve_context_mode("summary", default_context="clean", mode_default="fork") == "summary"
    )
    assert resolve_context_mode("fork", default_context="clean", mode_default="clean") == "fork"

    parent_history = [{"role": "user", "content": "深度排障历史"}]
    seen_ctx: dict[str, tuple[str, list[dict[str, Any]], str]] = {}

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        seen_ctx[handle.snapshot.branch_id] = (
            handle.snapshot.context_mode,
            initial_messages,
            prompt,
        )
        return BranchTurnResult(status="completed", answer="ok")

    normal = make_branch_engine(
        trunk_goal="定位丢包根因",
        trunk_messages_provider=lambda: parent_history,
        branch_default_context="summary",
        runner=runner,
    )
    await normal.spawn(BranchSpec(name="def-normal", description="d", prompt="task", wait=True))
    await normal.spawn(
        BranchSpec(name="exp-clean", description="d", prompt="task", context="clean", wait=True)
    )
    await normal.spawn(
        BranchSpec(name="exp-fork", description="d", prompt="task", context="fork", wait=True)
    )
    assert seen_ctx["def-normal"][0] == "summary"
    assert "主干核心目标" in seen_ctx["def-normal"][2]
    assert seen_ctx["exp-clean"][0] == "clean"
    assert "主干核心目标" not in seen_ctx["exp-clean"][2]
    assert seen_ctx["exp-fork"][0] == "fork"
    assert len(seen_ctx["exp-fork"][1]) == 1

    swarm = make_branch_engine(
        trunk_goal="协同排查",
        trunk_messages_provider=lambda: parent_history,
        branch_default_context="summary",
        mode_default_context="fork",
        runner=runner,
    )
    await swarm.spawn(BranchSpec(name="sw-def", description="d", prompt="task", wait=True))
    await swarm.spawn(
        BranchSpec(name="sw-summary", description="d", prompt="task", context="summary", wait=True)
    )
    assert seen_ctx["sw-def"][0] == "fork"
    assert len(seen_ctx["sw-def"][1]) == 1
    assert seen_ctx["sw-summary"][0] == "summary"
    assert seen_ctx["sw-summary"][1] == []


# ---- 补充验收：signal / facts / wait / LRU / budget / 错误码 / 离线图 / schemas / config ----


async def test_signal_emit_facts_ledger_and_wait_until_signal(tmp_path: Path) -> None:
    gate = asyncio.Event()
    hook_seen: list[str] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, initial_messages
        await gate.wait()
        return BranchTurnResult(status="completed", answer="done")

    async def router_hook(sig: Any) -> None:
        hook_seen.append(sig.id)

    engine = make_branch_engine(
        parent_session_id="root-sig",
        snapshot_dir=tmp_path / "branches",
        runner=runner,
        router_hook=router_hook,
    )
    await engine.spawn(BranchSpec(name="h1", description="d", prompt="p", wait=False))

    # 校验 SIGNAL_INVALID
    with pytest.raises(BranchControlError) as bad_sig:
        engine.emit_signal("h1", kind="evidence", summary="   ", source="ethtool")
    assert bad_sig.value.code == SIGNAL_INVALID
    with pytest.raises(BranchControlError) as bad_src:
        engine.emit_signal("h1", kind="evidence", summary="发现", source="")
    assert bad_src.value.code == SIGNAL_INVALID

    # wait(until="signal") 应在新信号发出时立刻返回
    wait_task = asyncio.create_task(engine.wait(until="signal", timeout_seconds=5))
    await asyncio.sleep(0.02)
    r_none = engine.emit_signal(
        "h1",
        kind="fact",
        summary="网卡型号 ixGBE",
        source="lspci",
        fact_key="node-a:nic",
        route="none",
    )
    assert r_none["signal_id"] == "sig-1" and r_none["routed"] is False
    w_res = await asyncio.wait_for(wait_task, timeout=2.0)
    assert not w_res["timed_out"]
    assert len(w_res["new_signals"]) == 1 and w_res["new_signals"][0]["id"] == "sig-1"

    # 同 fact_key 更新递增 revision
    r_trunk = engine.emit_signal(
        "h1",
        kind="evidence",
        summary="ixGBE RX ring 溢出",
        source="ethtool -S eth0",
        fact_key="node-a:nic",
        confidence="high",
        route="trunk",
    )
    assert r_trunk["fact_revision"] == 2 and r_trunk["routed"] == "trunk"
    assert engine.has_pending_trunk_inbox()
    assert engine.drain_trunk_inbox()[0].signal_id == "sig-2"

    # route="auto" 触发预留异步 router_hook
    r_auto = engine.emit_signal(
        "h1", kind="pivot", summary="转查 PCIe", source="dmesg", route="auto"
    )
    assert r_auto["router_status"] == "queued"
    await asyncio.sleep(0.02)
    assert hook_seen == ["sig-3"]

    facts_only = engine.read_facts(facts_only=True)
    assert len(facts_only["facts"]) == 1
    assert facts_only["facts"][0]["revision"] == 2
    assert facts_only["signals"] == []
    with_sigs = engine.read_facts(facts_only=False, since_signal=1)
    assert [s["id"] for s in with_sigs["signals"]] == ["sig-2", "sig-3"]
    assert len(engine.ledger.render_summary(max_chars=120)) <= 120

    gate.set()
    await engine.wait(["h1"], until="done", timeout_seconds=5)


async def test_governance_lru_budget_errors_and_offline_graph(tmp_path: Path) -> None:
    gate = asyncio.Event()

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del prompt, initial_messages
        if handle.snapshot.branch_id == "blocker":
            await gate.wait()
        return BranchTurnResult(
            status="completed",
            answer=f"ok {handle.snapshot.branch_id}",
            usage={"prompt_tokens": 300, "completion_tokens": 200, "total_tokens": 500},
        )

    sessions_dir = tmp_path / "sessions"
    snap_dir = sessions_dir / "sess-1" / "branches"
    engine = make_branch_engine(
        parent_session_id="sess-1",
        snapshot_dir=snap_dir,
        max_active_branches=2,
        max_branch_depth=1,
        max_idle_branches=2,
        token_budget=1500,
        runner=runner,
    )

    # 命名冲突、不存在、深度超限
    await engine.spawn(
        BranchSpec(name="alpha", description="d", prompt="p", keep_alive=True, wait=True)
    )
    with pytest.raises(BranchControlError) as e_conflict:
        engine.spawn_handle(BranchSpec(name="alpha", description="d", prompt="p"))
    assert e_conflict.value.code == BRANCH_NAME_CONFLICT

    with pytest.raises(BranchControlError) as e_missing:
        engine.resolve("does-not-exist")
    assert e_missing.value.code == BRANCH_NOT_FOUND

    with pytest.raises(BranchControlError) as e_depth:
        engine.spawn_handle(
            BranchSpec(
                name="nested", description="d", prompt="p", parent_branch_id="alpha", depth=2
            )
        )
    assert e_depth.value.code == BRANCH_DEPTH_EXCEEDED

    # idle 分支 wake=False 只入队不烧 token
    send_idle = engine.send("alpha", "背景信息", wake=False)
    assert send_idle["queued"] is True and send_idle["woken"] is False
    assert engine.status("alpha")["state"] == "idle"
    assert engine.status("alpha")["pending_inbox"] == 1

    # LRU 回收：max_idle_branches=2，第 3 个 idle 触发回收最早的 alpha -> closed
    await engine.spawn(
        BranchSpec(name="beta", description="d", prompt="p", keep_alive=True, wait=True)
    )
    await engine.spawn(
        BranchSpec(name="gamma", description="d", prompt="p", keep_alive=True, wait=True)
    )
    assert engine.status("alpha")["state"] == "closed"
    assert engine.status("beta")["state"] == "idle"
    assert engine.status("gamma")["state"] == "idle"

    # 向终态发送报 BRANCH_NOT_RESUMABLE
    with pytest.raises(BranchControlError) as e_closed:
        engine.send("alpha", "hi")
    assert e_closed.value.code == BRANCH_NOT_RESUMABLE

    # 累计 3*500 = 1500 已达预算 -> 下一次 spawn 报 BRANCH_BUDGET_EXCEEDED
    with pytest.raises(BranchControlError) as e_budget:
        engine.spawn_handle(BranchSpec(name="over", description="d", prompt="p"))
    assert e_budget.value.code == BRANCH_BUDGET_EXCEEDED

    # 离线快照与 graph.jsonl 重建 + ASCII 树渲染
    snaps = load_branch_snapshots(session_id="sess-1", sessions_dir=sessions_dir)
    assert len(snaps) == 3
    found = find_branch_snapshot("beta", session_id="sess-1", sessions_dir=sessions_dir)
    assert found["branch_id"] == "beta"
    assert BranchSnapshot.from_dict(found).state == "idle"
    events = load_graph_events(snap_dir / "graph.jsonl")
    tree = reconstruct_branch_tree(events)
    assert "alpha" in tree["nodes"] and tree["nodes"]["alpha"]["state"] == "closed"
    ascii_tree = render_graph_ascii(events)
    assert "trunk" in ascii_tree and "gamma" in ascii_tree

    # BRANCH_AMBIGUOUS：两个分支共享同一 worktree_id 时解析报歧义
    engine_amb = make_branch_engine(runner=runner)
    await engine_amb.spawn(
        BranchSpec(name="w1", description="d", prompt="p", worktree_id="wt-shared", wait=True)
    )
    await engine_amb.spawn(
        BranchSpec(name="w2", description="d", prompt="p", worktree_id="wt-shared", wait=True)
    )
    with pytest.raises(BranchControlError) as e_amb:
        engine_amb.resolve("wt-shared")
    assert e_amb.value.code == BRANCH_AMBIGUOUS
    assert set(ACTIVE_STATES) == {"starting", "running", "awaiting_approval"}
    gate.set()


def test_schemas_visibility_matrix_and_validators() -> None:
    def names(role: Any, **kw: Any) -> list[str]:
        return [str(t["function"]["name"]) for t in branch_tool_schemas(role, **kw)]  # type: ignore[index]

    assert names("router") == []
    assert allowed_worktree_tools("router") == frozenset()

    trunk_tools = names("trunk", depth=0, max_branch_depth=2)
    assert "branch_spawn" in trunk_tools and "signal_emit" in trunk_tools
    assert "facts_read" in trunk_tools and "branch_review" not in trunk_tools
    assert "worktree_apply" in allowed_worktree_tools("trunk", read_only=False)
    assert "worktree_apply" not in allowed_worktree_tools("trunk", read_only=True)

    explorer_tools = names("explorer", depth=1, max_branch_depth=2)
    assert explorer_tools == ["signal_emit", "facts_read"]

    verifier_tools = names("verifier", depth=1, max_branch_depth=2)
    assert verifier_tools == ["signal_emit", "facts_read", "branch_review"]

    branch_nested = names("branch", depth=1, max_branch_depth=2)
    assert "branch_spawn" in branch_nested
    branch_leaf = names("branch", depth=2, max_branch_depth=2)
    assert branch_leaf == ["signal_emit", "facts_read"]

    # branch_review approve=False 必须提供 feedback
    with pytest.raises(ValidationError):
        BranchReviewArgs(branch_id="fix-1", approve=False, feedback="  ")
    assert BranchReviewArgs(branch_id="fix-1", approve=True).approve is True
    assert BranchSpawnArgs(description="d", prompt="p").context is None
    assert ROUTE_PLAN_SCHEMA["required"] == ["deliver", "mark_stale", "escalate_to_trunk", "reason"]


def test_config_branch_keys_and_legacy_fallback(tmp_path: Path) -> None:
    defaults = load_settings(env={"XSGENT_API_KEY": "k"}, path=tmp_path / "missing.toml")
    assert defaults.max_active_branches == DEFAULT_MAX_ACTIVE_BRANCHES
    assert defaults.max_branch_depth == DEFAULT_MAX_BRANCH_DEPTH
    assert defaults.max_idle_branches == DEFAULT_MAX_IDLE_BRANCHES
    assert defaults.branch_default_context == DEFAULT_BRANCH_DEFAULT_CONTEXT
    assert defaults.branch_router_enabled == DEFAULT_BRANCH_ROUTER_ENABLED
    assert defaults.branch_router_effort == DEFAULT_BRANCH_ROUTER_EFFORT
    assert defaults.branch_max_active_routers == DEFAULT_BRANCH_MAX_ACTIVE_ROUTERS
    assert defaults.branch_router_debounce_ms == DEFAULT_BRANCH_ROUTER_DEBOUNCE_MS
    assert defaults.branch_prune_policy == DEFAULT_BRANCH_PRUNE_POLICY

    # 平滑回退旧 subagent_* 键
    legacy_cfg = tmp_path / "legacy.toml"
    legacy_cfg.write_text(
        'api_key = "k"\n'
        "max_active_subagents = 6\n"
        "max_subagent_depth = 3\n"
        "subagent_max_turns = 42\n"
        "subagent_timeout_seconds = 333\n"
        'subagent_model = "legacy-m"\n'
        'subagent_reasoning_effort = "high"\n'
        "subagent_inherit_mcp = true\n",
        encoding="utf-8",
    )
    legacy = load_settings(env={}, path=legacy_cfg)
    assert legacy.max_active_branches == 6
    assert legacy.max_branch_depth == 3
    assert legacy.branch_max_turns == 42
    assert legacy.branch_timeout_seconds == 333
    assert legacy.branch_model == "legacy-m"
    assert legacy.branch_reasoning_effort == "high"
    assert legacy.branch_inherit_mcp is True

    # 新键覆盖旧键 + env 覆盖文件 + 合法边界（debounce=0）
    override = load_settings(
        env={
            "XSGENT_MAX_ACTIVE_BRANCHES": "8",
            "XSGENT_BRANCH_DEFAULT_CONTEXT": "fork",
            "XSGENT_BRANCH_ROUTER_ENABLED": "0",
            "XSGENT_BRANCH_ROUTER_MODEL": "fast-mini",
            "XSGENT_BRANCH_ROUTER_EFFORT": "auto",
            "XSGENT_BRANCH_ROUTER_DEBOUNCE_MS": "0",
            "XSGENT_BRANCH_PRUNE_POLICY": "auto_stop",
        },
        path=legacy_cfg,
    )
    assert override.max_active_branches == 8
    assert override.branch_default_context == "fork"
    assert override.branch_router_enabled is False
    assert override.branch_router_model == "fast-mini"
    assert override.branch_router_effort is None
    assert override.branch_router_debounce_ms == 0
    assert override.branch_prune_policy == "auto_stop"

    with pytest.raises(ConfigError, match="branch_default_context"):
        load_settings(
            env={"XSGENT_API_KEY": "k", "XSGENT_BRANCH_DEFAULT_CONTEXT": "bad"},
            path=tmp_path / "missing.toml",
        )
    with pytest.raises(ConfigError, match="branch_prune_policy"):
        load_settings(
            env={"XSGENT_API_KEY": "k", "XSGENT_BRANCH_PRUNE_POLICY": "kill"},
            path=tmp_path / "missing.toml",
        )


# ---- Phase 1 验收必改项回归测试 -----------------------------------------------------


async def test_wait_true_preserves_full_long_answer_while_preview_capped(tmp_path: Path) -> None:
    """回归 1：spawn(wait=True) 返回完整长回答（>1200 字），status.result_preview 保持 ≤800 字。"""
    full_report = "排障结论：" + ("关键证据链-" * 250) + "【完】"
    assert len(full_report) > 1200

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, initial_messages
        return BranchTurnResult(status="completed", answer=full_report)

    engine = make_branch_engine(snapshot_dir=tmp_path / "branches", runner=runner)
    out = await engine.spawn(
        BranchSpec(name="long-report", description="长报告", prompt="输出详情", wait=True)
    )
    assert out == full_report
    assert len(engine.resolve("long-report").snapshot.result_preview) == 800
    assert len(engine.status("long-report")["result_preview"]) == 240


def test_trunk_read_only_schema_keeps_all_branch_tools_byte_identical() -> None:
    """回归 2：READ_ONLY 下 Trunk 仍保留全部 6 个 branch_* 工具，Schema 与可写模式字节一致。"""
    ro = branch_tool_schemas("trunk", depth=0, max_branch_depth=2, read_only=True)
    rw = branch_tool_schemas("trunk", depth=0, max_branch_depth=2, read_only=False)
    assert json.dumps(ro, sort_keys=True, ensure_ascii=False) == json.dumps(
        rw, sort_keys=True, ensure_ascii=False
    )
    names = [str(t["function"]["name"]) for t in ro]  # type: ignore[index]
    assert "branch_stop" in names and "branch_spawn" in names


async def test_branch_caller_isolation_blocks_sibling_and_parent_access(tmp_path: Path) -> None:
    """回归 3：普通分支仅可查看/操作自身后代，无权访问兄弟或父级分支。"""
    gate = asyncio.Event()

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del prompt, initial_messages
        if handle.snapshot.branch_id in ("b-parent", "b-sibling", "b-child"):
            await gate.wait()
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(max_active_branches=4, max_branch_depth=3, runner=runner)
    await engine.spawn(BranchSpec(name="b-parent", description="p", prompt="p", wait=False))
    await engine.spawn(BranchSpec(name="b-sibling", description="s", prompt="s", wait=False))
    await engine.spawn(
        BranchSpec(
            name="b-child",
            description="c",
            prompt="c",
            parent_branch_id="b-parent",
            depth=2,
            wait=False,
        )
    )

    visible = [r["branch_id"] for r in engine.list(caller_branch_id="b-parent")]
    assert visible == ["b-child"]
    assert engine.status("b-child", caller_branch_id="b-parent")["branch_id"] == "b-child"
    assert engine.logs("b-child", caller_branch_id="b-parent")["branch_id"] == "b-child"

    for forbidden in ("b-sibling", "b-parent"):
        with pytest.raises(BranchControlError) as exc_st:
            engine.status(forbidden, caller_branch_id="b-parent")
        assert exc_st.value.code == BRANCH_NOT_FOUND
        with pytest.raises(BranchControlError) as exc_send:
            engine.send(forbidden, "越权消息", caller_branch_id="b-parent")
        assert exc_send.value.code == BRANCH_NOT_FOUND
        with pytest.raises(BranchControlError) as exc_stop:
            await engine.stop(forbidden, caller_branch_id="b-parent")
        assert exc_stop.value.code == BRANCH_NOT_FOUND

    wait_res = await engine.wait(caller_branch_id="b-parent", timeout_seconds=0.02)
    assert [r["branch_id"] for r in wait_res["pending"]] == ["b-child"]

    gate.set()
    await engine.wait(["b-parent", "b-sibling", "b-child"], until="done", timeout_seconds=5)


async def test_stop_awaiting_review_cancels_verifier_and_prevents_resurrection(
    tmp_path: Path,
) -> None:
    """回归 4：停止 awaiting_review 分支同步取消 verifier，迟到验收结果绝不复活已停分支。"""
    verifier_started = asyncio.Event()
    engine_holder: list[BranchEngine] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del prompt, initial_messages
        if handle.reviewer_of is None:
            return BranchTurnResult(status="completed", answer="first draft")
        verifier_started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            raise
        return BranchTurnResult(status="completed", answer="late approve")

    engine = make_branch_engine(
        snapshot_dir=tmp_path / "branches",
        max_active_branches=2,
        runner=runner,
    )
    engine_holder.append(engine)
    await engine.spawn(
        BranchSpec(
            name="rev-target",
            description="d",
            prompt="p",
            acceptance="完成目标改动",
            verify=True,
            wait=False,
        )
    )
    await asyncio.wait_for(verifier_started.wait(), timeout=5.0)
    assert engine.status("rev-target")["state"] == "awaiting_review"
    v_id = engine.resolve("rev-target").verifier_branch_id
    assert v_id is not None

    stopped = await engine.stop("rev-target", reason="用户主动中止")
    assert stopped["state"] == "cancelled"
    assert engine.status(v_id)["state"] == "cancelled"
    assert engine.active_count == 0

    # 即使直接调用 _handle_verifier_turn_done 模拟迟到回调，也不得复活目标分支
    v_handle = engine.resolve(v_id)
    v_handle.review_submitted = True
    v_handle.last_review_approved = True
    await engine._handle_verifier_turn_done(
        v_handle, BranchTurnResult(status="completed", answer="late")
    )
    assert engine.status("rev-target")["state"] == "cancelled"


async def test_nested_fork_uses_parent_messages_and_idle_wake_counts_all_envelopes(
    tmp_path: Path,
) -> None:
    """回归 5：嵌套 fork 读父分支 session_obj.messages 且保留 FactLedger；idle wake 计全部信封。"""
    seen_prefix: list[dict[str, Any]] = []
    seen_prompt: list[str] = []

    class _FakeSession:
        def __init__(self, msgs: list[dict[str, Any]]) -> None:
            self.messages = msgs

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        bid = handle.snapshot.branch_id
        if bid == "parent-b":
            handle.session_obj = _FakeSession(
                [
                    {"role": "user", "content": "父分支专属上下文"},
                    {"role": "assistant", "content": "父结论"},
                ]
            )
            return BranchTurnResult(status="completed", answer="parent ready")
        if bid == "child-fork":
            seen_prefix.extend(initial_messages)
            seen_prompt.append(prompt)
            return BranchTurnResult(status="completed", answer="child done")
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(
        trunk_messages_provider=lambda: [{"role": "user", "content": "Trunk 主干上下文"}],
        snapshot_dir=tmp_path / "branches",
        max_branch_depth=2,
        runner=runner,
    )
    engine.emit_signal(
        "trunk",
        kind="fact",
        summary="核心事实 A",
        source="cmd",
        fact_key="k:a",
        route="none",
    )
    await engine.spawn(
        BranchSpec(name="parent-b", description="d", prompt="p", keep_alive=True, wait=True)
    )
    await engine.spawn(
        BranchSpec(
            name="child-fork",
            description="d",
            prompt="深入分析",
            context="fork",
            parent_branch_id="parent-b",
            depth=2,
            wait=True,
        )
    )
    assert any("父分支专属上下文" in str(m.get("content")) for m in seen_prefix)
    assert not any("Trunk 主干上下文" in str(m.get("content")) for m in seen_prefix)
    assert "核心事实 A" in seen_prompt[0]

    # idle 分支先收到 2 条 wake=False，再收到 wake=True：signals_received 必须累计为 3
    engine.send("parent-b", "排队 1", wake=False)
    engine.send("parent-b", "排队 2", wake=False)
    engine.send("parent-b", "唤醒 3", wake=True)
    await engine.wait(["parent-b"], until="done", timeout_seconds=5)
    assert engine.status("parent-b")["signals_received"] == 3

    # branch_signal 经路由转发（hop=1）时保留原 sender 且带“经路由分叉筛选”标记
    env = InboxEnvelope(
        id="e1",
        kind="branch_signal",
        sender="h1-nic",
        text="RX ring 溢出",
        signal_id="sig-1",
        hop=1,
    )
    assert env.format_for_prompt().startswith(
        "[分支情报 #sig-1 · 来自 @h1-nic · 经路由分叉筛选]"
    )
    # 确认 graph.jsonl 里记录了全部 3 条 branch/injected
    injected = [
        ev
        for ev in load_graph_events(tmp_path / "branches" / "graph.jsonl")
        if ev["type"] == "branch/injected" and ev["branch_id"] == "parent-b"
    ]
    assert len(injected) == 3


# ---- 设计 0026 Phase 1：验收意图与熵增门禁 --------------------------------------------


async def test_verify_true_requires_acceptance(tmp_path: Path) -> None:
    """verify=True 必须提供非空 acceptance：schema、spec_from_args 与 spawn_handle 三处均拦截。"""
    with pytest.raises(ValidationError):
        BranchSpawnArgs(description="d", prompt="p", verify=True)
    with pytest.raises(ValidationError):
        BranchSpawnArgs(description="d", prompt="p", verify=True, acceptance="   ")

    spawned: list[str] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del prompt, initial_messages
        spawned.append(handle.snapshot.branch_id)
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(
        parent_session_id="root-verify", snapshot_dir=tmp_path / "branches", runner=runner
    )
    try:
        bad = BranchSpawnArgs.model_construct(
            name="v-bad", description="d", prompt="p", verify=True, acceptance=""
        )
        with pytest.raises(BranchControlError) as spec_exc:
            engine.spec_from_args(bad)
        assert spec_exc.value.code == SIGNAL_INVALID

        with pytest.raises(BranchControlError) as spawn_exc:
            await engine.spawn(
                BranchSpec(
                    name="v-empty",
                    description="d",
                    prompt="p",
                    verify=True,
                    acceptance="",
                )
            )
        assert spawn_exc.value.code == SIGNAL_INVALID
        assert engine.list() == []
        assert spawned == []
        assert engine.graph.events_since(0) == []

        # verify=false 不受 acceptance 约束
        assert not BranchSpawnArgs(description="d", prompt="p").verify
    finally:
        await engine.aclose()


async def test_verifier_prompt_forbids_rerunning_reported_checks(tmp_path: Path) -> None:
    """VERIFIER_NOTE 与自动生成的 verifier 提示词均禁止重跑已报检查，并要求结构化 reason_class。"""
    note = format_verifier_note("verify-impl-r1", "impl", acceptance="读取路径正确")
    for text in (VERIFIER_NOTE, note):
        assert "Do NOT re-run full test/lint/type suites" in text
        assert "pytest/ruff/pyright" in text
        assert "do NOT write new test scripts" in text
        assert "reason_class" in text and "reran_checks" in text

    prompts: dict[str, str] = {}
    holder: list[BranchEngine] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del initial_messages
        prompts[handle.snapshot.branch_id] = prompt
        if handle.reviewer_of is not None:
            holder[0].submit_review(
                handle.reviewer_of,
                approve=True,
                feedback="已核对 diff，验收通过",
                reviewer=handle.snapshot.branch_id,
            )
        return BranchTurnResult(
            status="completed",
            answer="开发摘要：已运行 pytest 全部通过，ruff/pyright 无告警",
        )

    engine = make_branch_engine(
        parent_session_id="root-prompt",
        snapshot_dir=tmp_path / "branches",
        max_active_branches=1,
        runner=runner,
    )
    holder.append(engine)
    try:
        await engine.spawn(
            BranchSpec(
                name="impl",
                description="实现功能",
                prompt="do it",
                acceptance="读取路径正确",
                verify=True,
                wait=True,
            )
        )
    finally:
        await engine.aclose()

    v_id = next(bid for bid in prompts if bid.startswith("verify-") and bid != "impl")
    v_prompt = prompts[v_id]
    assert "不要重复执行" in v_prompt
    assert "全量测试/检查" in v_prompt and "pytest/ruff/pyright" in v_prompt
    assert "不要编写新测试脚本" in v_prompt
    assert "reason_class" in v_prompt and "reran_checks" in v_prompt
    assert "branch_review" in v_prompt
    assert "开发摘要：已运行 pytest 全部通过" in v_prompt


async def test_submit_review_records_reason_class_and_telemetry(tmp_path: Path) -> None:
    """submit_review 记录 reason_class/reran_checks，approve/reject 均写快照摘要与验收历史。"""
    events: list[tuple[str, dict[str, Any]]] = []
    holder: list[BranchEngine] = []
    verifier_ids: list[str] = []
    verifier_runs = 0
    worker_runs = 0
    after_reject: dict[str, Any] = {}

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        nonlocal verifier_runs, worker_runs
        del prompt, initial_messages
        engine = holder[0]
        if handle.reviewer_of is None:
            worker_runs += 1
            if worker_runs == 2:
                snap = engine.resolve("t").snapshot
                after_reject.update(
                    approved=snap.last_review_approved,
                    reason_class=snap.last_review_reason_class,
                    summary=snap.last_review_summary,
                    history=[dict(item) for item in snap.review_history],
                )
            return BranchTurnResult(status="completed", answer=f"实现轮次 {worker_runs}")
        verifier_runs += 1
        vid = handle.snapshot.branch_id
        verifier_ids.append(vid)
        if verifier_runs == 1:
            engine.submit_review(
                handle.reviewer_of,
                approve=False,
                feedback="缺少边界用例覆盖",
                reviewer=vid,
                reason_class="missing_item",
                reran_checks=False,
            )
            return BranchTurnResult(status="completed", answer="退回")
        engine.submit_review(
            handle.reviewer_of,
            approve=True,
            feedback="已补齐边界并通过验收",
            reviewer=vid,
            reason_class=None,
            reran_checks=False,
        )
        return BranchTurnResult(status="completed", answer="通过")

    engine = make_branch_engine(
        parent_session_id="root-review",
        snapshot_dir=tmp_path / "branches",
        runner=runner,
        max_active_branches=1,
        max_review_rounds=2,
        on_event=lambda t, p: events.append((t, dict(p))),
    )
    holder.append(engine)
    try:
        await engine.spawn(
            BranchSpec(
                name="t",
                description="实现 T",
                prompt="do t",
                acceptance="边界行为正确且测试覆盖",
                verify=True,
                wait=True,
            )
        )
        handle = engine.resolve("t")
        snap = handle.snapshot
        assert snap.state == "completed"
        assert snap.review_rounds == 1

        assert after_reject["approved"] is False
        assert after_reject["reason_class"] == "missing_item"
        assert after_reject["summary"].startswith("[missing_item] 缺少边界用例覆盖")
        assert len(after_reject["history"]) == 1
        assert after_reject["history"][0]["round_num"] == 1
        assert after_reject["history"][0]["reviewer"] == verifier_ids[0]
        assert after_reject["history"][0]["approve"] is False
        assert after_reject["history"][0]["invalid"] is False
        assert after_reject["history"][0]["reran_checks"] is False

        assert snap.last_review_approved is True
        assert snap.last_review_reason_class is None
        assert snap.last_review_summary == "[PASS] 已补齐边界并通过验收"
        assert len(snap.review_history) == 2
        second = snap.review_history[1]
        assert second["round_num"] == 2
        assert second["reviewer"] == verifier_ids[1]
        assert second["approve"] is True
        assert second["reason_class"] is None
        assert second["reran_checks"] is False
        assert second["invalid"] is False

        v1 = engine.resolve(verifier_ids[0])
        assert v1.last_review_reason_class == "missing_item"
        assert v1.last_review_reran_checks is False
        v2 = engine.resolve(verifier_ids[1])
        assert v2.last_review_reason_class is None
        assert v2.last_review_reran_checks is False

        row = engine.status("t")
        assert row["last_review_approved"] is True
        assert row["last_review_reason_class"] is None
        assert row["last_review_summary"] == "[PASS] 已补齐边界并通过验收"
        assert len(row["last_review_summary"]) <= MAX_REVIEW_SUMMARY_CHARS

        reviewed_graph = [
            ev
            for ev in load_graph_events(tmp_path / "branches" / "graph.jsonl")
            if ev.get("type") == "branch/reviewed" and ev.get("branch_id") == "t"
        ]
        assert len(reviewed_graph) == 2
        assert reviewed_graph[0]["approve"] is False
        assert reviewed_graph[0]["reason_class"] == "missing_item"
        assert reviewed_graph[0]["reran_checks"] is False
        assert reviewed_graph[1]["approve"] is True
        assert reviewed_graph[1]["reason_class"] is None
        assert reviewed_graph[1]["reran_checks"] is False

        reviewed_tel = [(t, p) for t, p in events if t == "branch/reviewed"]
        assert len(reviewed_tel) == 2
        assert reviewed_tel[0][1]["reason_class"] == "missing_item"
        assert reviewed_tel[0][1]["reran_checks"] is False
        assert reviewed_tel[1][1]["reason_class"] is None
        assert reviewed_tel[1][1]["reran_checks"] is False

        with pytest.raises(BranchControlError) as exc_info:
            engine.submit_review(
                "t",
                approve=False,
                feedback="x",
                reason_class=cast(Any, "not_a_class"),
            )
        assert exc_info.value.code == SIGNAL_INVALID

        result = engine.submit_review("t", approve=False, feedback="旧格式退回")
        assert result["reason_class"] is None and result["reran_checks"] is None

        legacy = BranchSnapshot.from_dict(
            {"child_id": "legacy", "last_review_reason_class": "bogus"}
        )
        assert legacy.last_review_approved is None
        assert legacy.last_review_reason_class is None
        assert legacy.last_review_summary == ""
        assert legacy.review_history == []

        from xsgent.agent.branch.continuation import SavedBranch

        restored = SavedBranch.model_validate(
            {
                "snapshot": {
                    "branch_id": "legacy",
                    "child_id": "legacy",
                    "parent_session_id": "root-review",
                },
                "spec": {"description": "d", "prompt": "p"},
                "inbox": [],
                "pending_resume_prompt": None,
                "reviewer_of": None,
                "verifier_branch_id": None,
                "review_submitted": False,
                "last_review_approved": None,
                "last_review_feedback": "",
                "review_retry_count": 0,
            }
        )
        assert restored.last_review_reason_class is None
        assert restored.last_review_reran_checks is None
        assert restored.snapshot.last_review_approved is None
        assert restored.snapshot.last_review_summary == ""
        assert restored.snapshot.review_history == []
    finally:
        await engine.aclose()


async def test_branch_usage_and_completed_telemetry_include_role_and_is_verifier(
    tmp_path: Path,
) -> None:
    """branch/usage 与 branch/completed（graph 与 telemetry）统一带 role 与 is_verifier。"""
    events: list[tuple[str, dict[str, Any]]] = []
    holder: list[BranchEngine] = []

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del prompt, initial_messages
        engine = holder[0]
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        if handle.reviewer_of is None:
            engine.record_usage(handle, usage, run_id=handle.current_run_id)
            return BranchTurnResult(status="completed", answer="完成")
        engine.record_usage(handle, usage, run_id=handle.current_run_id)
        engine.submit_review(
            handle.reviewer_of,
            approve=True,
            feedback="验收通过",
            reviewer=handle.snapshot.branch_id,
        )
        return BranchTurnResult(status="completed", answer="验收通过")

    engine = make_branch_engine(
        parent_session_id="root-role",
        snapshot_dir=tmp_path / "branches",
        runner=runner,
        max_active_branches=1,
        on_event=lambda t, p: events.append((t, dict(p))),
    )
    holder.append(engine)
    try:
        await engine.spawn(
            BranchSpec(
                name="plain",
                description="普通分支",
                prompt="p",
                role="explorer",
                model="group/swam",
                wait=True,
            )
        )
        await engine.spawn(
            BranchSpec(
                name="t",
                description="待验收分支",
                prompt="work",
                acceptance="验收通过",
                verify=True,
                wait=True,
            )
        )
    finally:
        await engine.aclose()

    def payloads(event_type: str, bid: str) -> list[dict[str, Any]]:
        return [p for t, p in events if t == event_type and p.get("branch_id") == bid]

    plain_usage = payloads("branch/usage", "plain")
    assert plain_usage and plain_usage[-1]["role"] == "explorer"
    assert plain_usage[-1]["is_verifier"] is False

    verifier_id = next(
        p["branch_id"] for t, p in events if t == "branch/usage" and p.get("is_verifier") is True
    )
    verifier_usage = payloads("branch/usage", verifier_id)
    assert verifier_usage and verifier_usage[-1]["role"] == "verifier"
    assert verifier_usage[-1]["is_verifier"] is True

    plain_done = payloads("branch/completed", "plain")
    assert plain_done and plain_done[-1]["role"] == "explorer"
    assert plain_done[-1]["is_verifier"] is False
    assert plain_done[-1]["model"] == "group/swam"
    target_done = payloads("branch/completed", "t")
    assert target_done and target_done[-1]["role"] is None
    assert target_done[-1]["is_verifier"] is False
    assert "model" in target_done[-1]

    graph_events = load_graph_events(tmp_path / "branches" / "graph.jsonl")

    def graph_completed(bid: str) -> list[dict[str, Any]]:
        return [
            ev
            for ev in graph_events
            if ev.get("type") == "branch/completed" and ev.get("branch_id") == bid
        ]

    v_done = graph_completed(verifier_id)
    assert v_done and v_done[-1]["role"] == "verifier"
    assert v_done[-1]["is_verifier"] is True
    assert "model" in v_done[-1]
    p_done = graph_completed("plain")
    assert p_done and p_done[-1]["role"] == "explorer"
    assert p_done[-1]["is_verifier"] is False
    assert p_done[-1]["model"] == "group/swam"
    t_done = graph_completed("t")
    assert t_done and t_done[-1]["role"] is None
    assert t_done[-1]["is_verifier"] is False
    assert "model" in t_done[-1]
