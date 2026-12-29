"""异步决策分叉 SignalRouter Phase 2 验收测试（对照设计 0017 §7 Phase 2）。

覆盖范围：
1. 多机并行排障端到端场景（真实 Agent 步间热注入 + 标 stale + Trunk 零阻塞上报）；
2. 满槽位不失聪（独立 max_active_routers 槽位池 + 缓冲不丢信号）；
3. 防风暴、防回环、短路优化与冷却去重（Debounce 批合并、falsified/blocker 0ms 直通、
   hop=1 物理拒绝、自环/终态过滤进 skipped、idle 满槽降级 wake=False、零目标短路、冷却去重）；
4. 剪枝策略切换（mark_stale / auto_stop / disabled，真实 git worktree 保留）与 Snapshot Fork；
5. 路由异常降级（超时 / StructuredOutputError / 运行时异常）与全局 token_budget 遥测记账。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, cast

from _runtime_factories import make_agent, make_branch_engine
from pydantic import BaseModel

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import (
    BranchHandle,
    BranchSpec,
    BranchTurnResult,
    Signal,
    SignalRouter,
    load_graph_events,
)
from xsgent.agent.session import Session, create_child_session
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry
from xsgent.agent.worktrees import WorktreeStore
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete


class _RouterFakeLLM:
    """无工具结构化输出假模型：记录收到的 messages / tools / response_format。"""

    def __init__(self, handler: Any, *, model_name: str = "router-mini") -> None:
        self._handler = handler
        self.model_name = model_name
        self.calls: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        messages: Sequence[Any],
        tools: Sequence[Any] = (),
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[Any]:
        self.calls.append(
            {
                "messages": [dict(cast(dict[str, Any], m)) for m in messages],
                "tools": list(tools),
                "response_format": response_format,
            }
        )
        # 硬护栏验证：SignalRouter 绝不允许挂载任何工具
        assert not tools
        out = self._handler(len(self.calls), messages)
        if asyncio.iscoroutine(out):
            out = await out
        text, usage = out
        if text:
            yield TextDelta(text)
        yield TurnComplete(turn=AssistantTurn(content=text), usage=usage)

    async def aclose(self) -> None:
        pass


class _AgentStepLLM:
    """供真实 Agent 步间热注入测试使用的流式假模型。"""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls = 0

    async def stream_turn(
        self,
        messages: Sequence[Any],
        tools: Sequence[Any] = (),
    ) -> AsyncIterator[Any]:
        del tools
        self.calls += 1
        turn, usage = self._handler(self.calls, [dict(cast(dict[str, Any], m)) for m in messages])
        if turn.content:
            yield TextDelta(turn.content)
        yield TurnComplete(turn=turn, usage=usage)

    async def aclose(self) -> None:
        pass


def _route_json(
    *,
    deliver: list[dict[str, Any]] | None = None,
    mark_stale: list[dict[str, Any]] | None = None,
    escalate: dict[str, Any] | None = None,
    reason: str = "routing decision",
) -> str:
    return json.dumps(
        {
            "deliver": deliver or [],
            "mark_stale": mark_stale or [],
            "escalate_to_trunk": escalate
            or {"should_escalate": False, "urgency": "soft", "summary": ""},
            "reason": reason,
        },
        ensure_ascii=False,
    )


def _git_init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)


# ---- 用例 1：多机并行排障端到端场景 -------------------------------------------------


async def test_e2e_multi_host_triage_hot_injects_and_marks_stale(tmp_path: Path) -> None:
    """验收 1：h1-nic 非阻塞发信号，Router 异步热注入 h2-kern 并标 h3-app stale，Trunk 零阻塞。"""
    kern_step1_ready = asyncio.Event()
    router_finished = asyncio.Event()
    h1_done = asyncio.Event()
    h3_done = asyncio.Event()
    kern_injected: list[str] = []
    telemetry: list[tuple[str, dict[str, Any]]] = []

    def router_handler(call_no: int, messages: Sequence[Any]) -> tuple[str, TokenUsage]:
        del call_no
        user_text = str(cast(dict[str, Any], messages[-1]).get("content") or "")
        assert "rx_missed_errors=42108" in user_text
        assert "h2-kern" in user_text and "h3-app" in user_text
        return (
            _route_json(
                deliver=[
                    {
                        "target": "h2-kern",
                        "urgency": "soft",
                        "wake": False,
                        "adapted_hint": "优先排查驱动 RX ring buffer 与 PCIe 带宽",
                    }
                ],
                mark_stale=[
                    {
                        "target": "h3-app",
                        "confidence": "medium",
                        "reason": "丢包已在 NIC 硬件层发生，非应用层线程阻塞",
                    }
                ],
                escalate={
                    "should_escalate": True,
                    "urgency": "soft",
                    "summary": "h1-nic 已确认 RX ring 溢出，已定向同步 h2-kern 并标 h3-app stale",
                },
                reason="网卡硬证据指向底层驱动，与内核分支强相关",
            ),
            TokenUsage(prompt_tokens=600, completion_tokens=120, total_tokens=720),
        )

    router_llm = _RouterFakeLLM(router_handler)
    engine = make_branch_engine(
        parent_session_id="root-e2e",
        trunk_goal="定位多机业务丢包根因",
        snapshot_dir=tmp_path / "branches",
        max_active_branches=4,
        prune_policy="mark_stale",
        on_event=lambda etype, payload: telemetry.append((etype, payload)),
    )
    router = SignalRouter(
        engine=engine,
        llm=cast(Any, router_llm),
        debounce_ms=0,
        on_usage=lambda _u, _m, _ms: router_finished.set(),
    )

    root_session = Session(id="root-e2e", created_at="2026-12-25T22:00:00+08:00", cwd=str(tmp_path))

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del initial_messages
        bid = handle.snapshot.branch_id
        if bid == "h1-nic":
            await asyncio.wait_for(kern_step1_ready.wait(), timeout=5.0)
            res = engine.emit_signal(
                "h1-nic",
                kind="evidence",
                summary="rx_missed_errors=42108，NIC ring 溢出先于软中断",
                source="node-a ethtool -S eth0",
                fact_key="node-a:drop-layer",
                confidence="high",
                route="auto",
            )
            assert res["signal_id"] == "sig-1"
            assert res["router_status"] == "queued"
            h1_done.set()
            return BranchTurnResult(status="completed", answer="h1 完成")

        if bid == "h3-app":
            await asyncio.wait_for(h3_done.wait(), timeout=5.0)
            envs = handle.drain_inbox()
            assert any(e.kind == "branch_stale" for e in envs)
            return BranchTurnResult(status="completed", answer="h3 收到 stale 提前收敛")

        # h2-kern：运行真实 Agent 循环
        def on_llm(call_no: int, msgs: list[dict[str, Any]]) -> tuple[AssistantTurn, TokenUsage]:
            if call_no == 1:
                return (
                    AssistantTurn(
                        content="",
                        tool_calls=[ToolCall(id="k1", name="probe", arguments='{"cmd":"dmesg"}')],
                    ),
                    TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                )
            for m in msgs:
                content = str(m.get("content") or "")
                if "分支情报 #sig-1" in content:
                    kern_injected.append(content)
            return (
                AssistantTurn(content="h2 已结合热注入排查 RX ring"),
                TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            )

        class _ProbeArgs(BaseModel):
            cmd: str = ""

        async def _probe(args: _ProbeArgs, ctx: ToolContext) -> str:
            del args, ctx
            kern_step1_ready.set()
            # 等后台 Router 完成投递后再结算工具返回，验证下一步边界立刻看到注入
            await asyncio.wait_for(router_finished.wait(), timeout=5.0)
            return "dmesg ok"

        child_session = create_child_session(root_session, label="h2-kern")
        reg = ToolRegistry(tmp_path)
        reg.register(Tool("probe", "探测", _ProbeArgs, _probe, read_only=True))
        agent = make_agent(
            llm=cast(Any, _AgentStepLLM(on_llm)),
            registry=reg,
            approval_service=ApprovalService(child_session),
            auto_compact=False,
            take_interjections=handle.drain_inbox,
            hard_steer_event=handle.hard_steer_event,
            on_envelope_injected=handle.record_envelope_injected,
            on_step_action=handle.record_action,
        )
        ans = await agent.run(child_session, prompt)
        return BranchTurnResult(status="completed", answer=ans)

    engine.set_runner(runner)
    await engine.spawn(
        BranchSpec(
            name="h1-nic",
            description="查网卡",
            prompt="ethtool",
            hypothesis="NIC ring",
            wait=False,
        )
    )
    await engine.spawn(
        BranchSpec(
            name="h2-kern",
            description="查内核",
            prompt="dmesg",
            hypothesis="驱动队列",
            wait=False,
        )
    )
    await engine.spawn(
        BranchSpec(
            name="h3-app",
            description="查应用",
            prompt="pstack",
            hypothesis="应用阻塞",
            wait=False,
        )
    )

    await asyncio.wait_for(h1_done.wait(), timeout=5.0)
    await asyncio.wait_for(router_finished.wait(), timeout=5.0)
    await router.drain_pending()
    h3_done.set()
    await engine.wait(["h1-nic", "h2-kern", "h3-app"], until="done", timeout_seconds=5)

    assert kern_injected
    assert "[分支情报 #sig-1 · 来自 @h1-nic · 经路由分叉筛选]" in kern_injected[0]
    assert "优先排查驱动 RX ring buffer 与 PCIe 带宽" in kern_injected[0]
    assert engine.status("h3-app")["stale"] is True
    assert engine.status("h3-app")["state"] == "completed"  # mark_stale 不强杀
    assert any(m.kind == "branch_escalation" for m in engine.drain_trunk_inbox())

    graph_types = [ev["type"] for ev in load_graph_events(tmp_path / "branches" / "graph.jsonl")]
    assert "router/decided" in graph_types
    assert "branch/stale" in graph_types
    assert "branch/injected" in graph_types
    assert any(et == "llm/call" and pl.get("purpose") == "branch_router" for et, pl in telemetry)
    await engine.aclose()


# ---- 用例 2：满槽位不失聪 & 路由槽位缓冲不丢信号 ------------------------------------


async def test_router_independent_slots_when_branch_pool_is_full(tmp_path: Path) -> None:
    """验收 2：分支槽位占满时 SignalRouter 照常运行；路由自身满槽时缓冲不丢信号。"""
    gate = asyncio.Event()
    first_router_in = asyncio.Event()
    release_first_router = asyncio.Event()
    seen_signals: list[str] = []

    async def router_handler(call_no: int, messages: Sequence[Any]) -> tuple[str, TokenUsage]:
        payload = json.loads(str(cast(dict[str, Any], messages[-1])["content"]))
        for sig in payload["signals"]:
            seen_signals.append(sig["id"])
        if call_no == 1:
            first_router_in.set()
            await asyncio.wait_for(release_first_router.wait(), timeout=5.0)
        return _route_json(reason="ok"), TokenUsage(total_tokens=100)

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, initial_messages
        await gate.wait()
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(
        snapshot_dir=tmp_path / "branches",
        max_active_branches=2,
        runner=runner,
    )
    router = SignalRouter(
        engine=engine,
        llm=cast(Any, _RouterFakeLLM(router_handler)),
        max_active_routers=1,
        debounce_ms=0,
    )
    await engine.spawn(BranchSpec(name="w1", description="w1", prompt="p", wait=False))
    await engine.spawn(BranchSpec(name="w2", description="w2", prompt="p", wait=False))
    assert engine.active_count == 2  # 分支槽位 100% 占满

    engine.emit_signal("w1", kind="evidence", summary="s1", source="src1", route="auto")
    await asyncio.wait_for(first_router_in.wait(), timeout=5.0)
    assert router.active_routers == 1

    # 路由槽位也满时，新信号留在缓冲区不丢失
    engine.emit_signal("w2", kind="evidence", summary="s2", source="src2", route="auto")
    engine.emit_signal("w1", kind="evidence", summary="s3", source="src3", route="auto")
    assert router.buffered_count == 2

    release_first_router.set()
    await router.drain_pending(timeout=5.0)
    assert seen_signals == ["sig-1", "sig-2", "sig-3"]
    assert router.buffered_count == 0
    assert router.active_routers == 0

    gate.set()
    await engine.wait(["w1", "w2"], until="done", timeout_seconds=5)


# ---- 用例 3：Debounce / 高优直通 / 单跳防回环 / 二次核验 / 短路 / 冷却 ---------------


async def test_debounce_priority_anti_loop_short_circuit_and_cooldown(tmp_path: Path) -> None:
    """验收 3：合并窗口、falsified 0ms、hop=1 拒收、自环/终态过滤、满槽降级、短路与冷却。"""
    gate = asyncio.Event()
    calls_seen: list[list[str]] = []

    def handler(call_no: int, messages: Sequence[Any]) -> tuple[str, TokenUsage]:
        del call_no
        payload = json.loads(str(cast(dict[str, Any], messages[-1])["content"]))
        calls_seen.append([s["id"] for s in payload["signals"]])
        return (
            _route_json(
                deliver=[
                    # 自环（针对 w1 发出的信号）应被过滤
                    {"target": "w1", "urgency": "soft", "wake": False, "adapted_hint": "self"},
                    # 已终态目标应被过滤
                    {"target": "w-done", "urgency": "soft", "wake": False, "adapted_hint": "done"},
                    # 不存在目标应被过滤
                    {"target": "ghost", "urgency": "soft", "wake": False, "adapted_hint": "ghost"},
                    # idle 目标 wake=True 但满槽时降级 wake=False 不丢情报
                    {"target": "w-idle", "urgency": "soft", "wake": True, "adapted_hint": "keep"},
                ],
                reason="batch routed",
            ),
            TokenUsage(total_tokens=80),
        )

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del prompt, initial_messages
        if handle.snapshot.branch_id in ("w1", "w2"):
            await gate.wait()
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(
        snapshot_dir=tmp_path / "branches",
        max_active_branches=2,
        runner=runner,
    )
    router = SignalRouter(
        engine=engine,
        llm=cast(Any, _RouterFakeLLM(handler)),
        debounce_ms=250,
        cooldown_seconds=5.0,
    )

    await engine.spawn(BranchSpec(name="w-done", description="d", prompt="p", wait=True))
    await engine.spawn(
        BranchSpec(name="w-idle", description="i", prompt="p", keep_alive=True, wait=True)
    )
    await engine.spawn(BranchSpec(name="w1", description="1", prompt="p", wait=False))
    await engine.spawn(BranchSpec(name="w2", description="2", prompt="p", wait=False))

    # 1) 3 条普通信号在 debounce 窗口内合并为 1 次路由调用
    engine.emit_signal("w1", kind="evidence", summary="e1", source="s", fact_key="k1", route="auto")
    # 同源同 fact_key 同摘要冷却去重：不进入路由批次
    engine.emit_signal("w1", kind="evidence", summary="e1", source="s", fact_key="k1", route="auto")
    engine.emit_signal("w1", kind="fact", summary="e2", source="s", route="auto")
    engine.emit_signal("w1", kind="pivot", summary="e3", source="s", route="auto")
    # hop=1 物理拒绝再次入队
    router.enqueue(
        Signal(id="sig-hop", source_branch="w1", kind="evidence", summary="loop", source="s", hop=1)
    )
    # 尚未超过 250ms debounce 窗口，不应发起 LLM 调用
    await asyncio.sleep(0.05)
    assert len(calls_seen) == 0

    # 等待 debounce 自动触发合并批次（不含冷却重复 sig-2 与 hop=1 的 sig-hop）
    await asyncio.sleep(0.30)
    await router.drain_pending()
    assert len(calls_seen) == 1
    assert calls_seen[0] == ["sig-1", "sig-3", "sig-4"]

    # w-idle 满槽 wake=True 应降级为 wake=False 入队保留情报
    idle_snap = engine.status("w-idle")
    assert idle_snap["state"] == "idle"
    assert idle_snap["pending_inbox"] == 1

    # 校验 skipped 字段记录了 self_loop / terminal / not_found
    decided = [
        ev
        for ev in load_graph_events(tmp_path / "branches" / "graph.jsonl")
        if ev["type"] == "router/decided"
    ]
    skip_reasons = {item["target"]: item["reason"] for item in decided[-1]["skipped"]}
    assert skip_reasons["w1"] == "self_loop"
    assert skip_reasons["w-done"].startswith("terminal:")
    assert skip_reasons["ghost"] == "not_found"

    # 2) falsified 高优信号 0ms 立即刷新（合并正在等待的普通信号）
    router.debounce_ms = 5000
    engine.emit_signal("w2", kind="evidence", summary="normal", source="s", route="auto")
    engine.emit_signal("w2", kind="falsified", summary="boom", source="s", route="auto")
    await asyncio.sleep(0.05)
    assert len(calls_seen) == 2
    assert len(calls_seen[1]) == 2  # normal + falsified 合并发出，未等 5s

    gate.set()
    await engine.wait(["w1", "w2"], until="done", timeout_seconds=5)

    # 3) 零活跃目标短路（零 LLM 调用）
    prev_calls = len(calls_seen)
    await engine.stop("w-idle", close=True)
    engine.emit_signal("trunk", kind="fact", summary="solo fact", source="s", route="auto")
    await router.drain_pending()
    assert len(calls_seen) == prev_calls

    # 仅剩一个活跃子分支时，高价值信号短路直转 Trunk（零 LLM 调用）
    gate2 = asyncio.Event()

    async def solo_runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, initial_messages
        await gate2.wait()
        return BranchTurnResult(status="completed", answer="ok")

    engine.set_runner(solo_runner)
    await engine.spawn(BranchSpec(name="solo", description="s", prompt="p", wait=False))
    engine.emit_signal("solo", kind="blocker", summary="卡住了", source="ssh", route="auto")
    await router.drain_pending()
    assert len(calls_seen) == prev_calls
    trunk_msgs = engine.drain_trunk_inbox()
    assert any("无其他活跃兄弟分支" in m.text and "卡住了" in m.text for m in trunk_msgs)
    gate2.set()
    await engine.wait(["solo"], until="done", timeout_seconds=5)


# ---- 用例 4：剪枝策略三档切换 + Snapshot Fork ---------------------------------------


async def test_prune_policies_preserve_worktree_and_snapshot_fork_is_readonly(
    tmp_path: Path,
) -> None:
    """验收 4：auto_stop 仅高置信度+falsified 剪枝并保留 worktree；Snapshot Fork 不污染 Trunk。"""
    repo = tmp_path / "repo"
    _git_init_repo(repo)
    wt_store = WorktreeStore(repo)
    wt_rec = wt_store.create("wt-prune")
    (Path(wt_rec.path) / "app.py").write_text("x = 999\n", encoding="utf-8")

    parent_messages: list[dict[str, Any]] = [
        {"role": "user", "content": "复杂主线排查"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "open-1",
                    "type": "function",
                    "function": {"name": "probe", "arguments": "{}"},
                }
            ],
        },
    ]
    parent_backup = json.dumps(parent_messages, ensure_ascii=False)
    gate = asyncio.Event()

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, initial_messages
        await gate.wait()
        return BranchTurnResult(status="completed", answer="ok")

    def router_handler(call_no: int, messages: Sequence[Any]) -> tuple[str, TokenUsage]:
        if call_no == 1:
            # Snapshot Fork：必须剥离末尾未闭合 tool_call，且包含主线消息
            assert cast(dict[str, Any], messages[0])["content"] == "复杂主线排查"
            assert not any(cast(dict[str, Any], m).get("tool_calls") for m in messages)
            return (
                _route_json(
                    mark_stale=[
                        {"target": "target-wt", "confidence": "medium", "reason": "中置信度"}
                    ],
                    reason="medium should degrade",
                ),
                TokenUsage(total_tokens=100),
            )
        if call_no == 2:
            return (
                _route_json(
                    mark_stale=[
                        {"target": "target-wt", "confidence": "high", "reason": "假设彻底证伪"}
                    ],
                    reason="high+falsified auto stop",
                ),
                TokenUsage(total_tokens=100),
            )
        return (
            _route_json(
                mark_stale=[
                    {"target": "target-dis", "confidence": "high", "reason": "应被忽略"}
                ],
                reason="disabled policy",
            ),
            TokenUsage(total_tokens=50),
        )

    engine = make_branch_engine(
        trunk_messages_provider=lambda: parent_messages,
        snapshot_dir=tmp_path / "branches",
        prune_policy="auto_stop",
        worktree_store=wt_store,
        runner=runner,
    )
    router = SignalRouter(
        engine=engine,
        llm=cast(Any, _RouterFakeLLM(router_handler)),
        debounce_ms=0,
    )
    await engine.spawn(
        BranchSpec(
            name="src", description="s", prompt="p", wait=False
        )
    )
    await engine.spawn(
        BranchSpec(
            name="target-wt",
            description="t",
            prompt="p",
            isolation="worktree",
            worktree_id=wt_rec.id,
            wait=False,
        )
    )

    # 1) medium 置信度 + fork_context=True：降级为 mark_stale，不强杀，不污染父消息
    engine.emit_signal(
        "src",
        kind="falsified",
        summary="初步反证",
        source="log",
        fork_context=True,
        route="auto",
    )
    await router.drain_pending()
    assert json.dumps(parent_messages, ensure_ascii=False) == parent_backup
    assert engine.status("target-wt")["stale"] is True
    assert engine.status("target-wt")["state"] in ("starting", "running")

    # 2) high 置信度 + falsified：触发 auto_stop -> pruned，且脏 worktree 保留完好
    engine.emit_signal("src", kind="falsified", summary="铁证", source="dmesg", route="auto")
    await router.drain_pending()
    assert engine.status("target-wt")["state"] == "pruned"
    assert (Path(wt_rec.path) / "app.py").read_text(encoding="utf-8") == "x = 999\n"

    # 3) disabled 策略：忽略 mark_stale
    engine.prune_policy = "disabled"
    await engine.spawn(BranchSpec(name="target-dis", description="d", prompt="p", wait=False))
    engine.emit_signal("src", kind="falsified", summary="again", source="dmesg", route="auto")
    await router.drain_pending()
    assert engine.status("target-dis")["stale"] is False
    assert engine.status("target-dis")["state"] in ("starting", "running")

    gate.set()
    await engine.wait(["src", "target-dis"], until="done", timeout_seconds=5)


# ---- 用例 5：路由异常降级与全局预算透明记账 -----------------------------------------


async def test_router_failure_degrades_safely_and_accounts_budget(tmp_path: Path) -> None:
    """验收 5：超时、StructuredOutputError 与异常均不拖垮主干/分支；token 计入全局预算。"""
    gate = asyncio.Event()
    usage_records: list[tuple[int, str | None]] = []

    async def router_handler(call_no: int, messages: Sequence[Any]) -> tuple[str, TokenUsage]:
        del messages
        if call_no in (1, 2):
            # 连续非法 JSON 触发 StructuredOutputError（max_attempts=2）
            return (
                "not-json-at-all",
                TokenUsage(prompt_tokens=40, completion_tokens=10, total_tokens=50),
            )
        if call_no == 3:
            await asyncio.sleep(5.0)
            return _route_json(), TokenUsage(total_tokens=1)
        raise RuntimeError("boom router crash")

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, initial_messages
        await gate.wait()
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(
        snapshot_dir=tmp_path / "branches",
        token_budget=200,  # 足够跑完 3 种异常路径（第 1 次耗 100 tokens）；超限前置拦截另行验证
        runner=runner,
    )
    router = SignalRouter(
        engine=engine,
        llm=cast(Any, _RouterFakeLLM(router_handler, model_name="fast-router")),
        debounce_ms=0,
        timeout_seconds=0.08,
        max_attempts=2,
        on_usage=lambda u, m, _ms: usage_records.append((u.total_tokens, m)),
    )
    await engine.spawn(BranchSpec(name="a", description="a", prompt="p", wait=False))
    await engine.spawn(BranchSpec(name="b", description="b", prompt="p", wait=False))

    # 1) StructuredOutputError（仍计入 100 token 并保留 FactLedger）
    engine.emit_signal(
        "a",
        kind="fact",
        summary="可靠事实",
        source="cmd",
        fact_key="f:1",
        route="auto",
    )
    await router.drain_pending()
    # 2) TimeoutError
    engine.emit_signal("a", kind="evidence", summary="超时测试", source="cmd", route="auto")
    await router.drain_pending()
    # 3) RuntimeError
    engine.emit_signal("a", kind="pivot", summary="异常测试", source="cmd", route="auto")
    await router.drain_pending()

    assert engine.read_facts()["facts"][0]["value"] == "可靠事实"
    assert engine.total_tokens_used() == 100
    assert usage_records == [(100, "fast-router")]
    assert engine.status("a")["state"] in ("starting", "running")
    assert engine.status("b")["state"] in ("starting", "running")

    failed_events = [
        ev
        for ev in load_graph_events(tmp_path / "branches" / "graph.jsonl")
        if ev["type"] == "router/failed"
    ]
    assert len(failed_events) == 3
    assert "StructuredOutputError" in failed_events[0]["error"]
    assert "TimeoutError" in failed_events[1]["error"]
    assert "RuntimeError" in failed_events[2]["error"]

    gate.set()
    await engine.wait(["a", "b"], until="done", timeout_seconds=5)
    await engine.aclose()
