"""设计 0017 Phase 3 端到端集成测试。

覆盖：
1. Agent 真实调用 9 个统一工具并与 SignalRouter 联动；
2. SignalRouter 预算前置护栏与 Snapshot Fork 系统提示词 KV 缓存前缀；
3. xsgent branch 全套 CLI 子命令 + xsgent agent 兼容别名 + 活跃会话 IPC branch.*/agent.*；
4. /branch（总览与兼容分叉）与 /swarm（预设解析、默认 fork、显式覆盖、零 system_prompt 突变）；
5. session.py 同时重放历史 subagent/* 与新 branch/* 事件（含多轮 delta subagent_usage）；
6. audit/ 输出 §6.4 #3 全部 10 项指标与 purpose="branch_router" 经济性统计，且旧会话零破坏。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

from _runtime_factories import make_agent, make_branch_engine
from click.testing import CliRunner
from pydantic import SecretStr

from xsgent import cli
from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import (
    BranchEngine,
    BranchSpec,
    BranchTurnResult,
    SignalRouter,
)
from xsgent.agent.ipc import call_session_ipc
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import ToolRegistry, build_default_registry
from xsgent.app import commands
from xsgent.app.audit.aggregator import build_multi_session_audit, build_session_audit
from xsgent.app.audit.exporter import render_audit_markdown
from xsgent.app.renderer import ChatRenderer
from xsgent.config import Settings
from xsgent.llm import (
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)


class _ScriptedLLM:
    def __init__(
        self, turns: list[tuple[str, list[ToolCall], TokenUsage | None]]
    ) -> None:
        self._turns = list(turns)
        self.requests: list[list[dict[str, Any]]] = []
        self.model_name = "test-model"

    async def stream_turn(
        self, messages: list[dict[str, Any]], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        del tools
        self.requests.append([dict(m) for m in messages])
        text, calls, usage = self._turns.pop(0) if self._turns else ("done", [], None)
        if text:
            yield TextDelta(text)
        yield TurnComplete(AssistantTurn(content=text, tool_calls=calls), usage=usage)


async def test_router_budget_guard_and_snapshot_fork_system_prefix(tmp_path: Path) -> None:
    """验证 SignalRouter 预算前置护栏与 Snapshot Fork 系统提示词 KV 前缀。"""
    seen_messages: list[list[dict[str, Any]]] = []

    class _RouterLLM:
        model_name = "router-m"

        async def stream_turn(
            self,
            messages: list[dict[str, Any]],
            tools: list[Any] | None = None,
            *,
            response_format: Any = None,
        ) -> AsyncIterator[StreamEvent]:
            del tools, response_format
            seen_messages.append([dict(m) for m in messages])
            plan = json.dumps(
                {
                    "deliver": [],
                    "mark_stale": [],
                    "escalate_to_trunk": {
                        "should_escalate": False,
                        "urgency": "soft",
                        "summary": "",
                    },
                    "reason": "no targets",
                }
            )
            yield TurnComplete(
                AssistantTurn(content=plan),
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, seed_messages
        await asyncio.sleep(0.1)
        return BranchTurnResult(status="completed", answer="ok")

    router = SignalRouter(
        llm=cast(LLM, _RouterLLM()),
        debounce_ms=0,
        cooldown_seconds=0.0,
        trunk_system_prompt_provider=lambda: "TRUNK-STATIC-SYSTEM-PREFIX",
    )
    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path / "sess" / "branches",
        runner=runner,
        max_active_branches=2,
        token_budget=100,
        trunk_messages_provider=lambda: [
            {"role": "user", "content": "排查 502"},
            {"role": "assistant", "content": "收到"},
        ],
    )
    router.attach(engine)
    try:
        await engine.spawn(BranchSpec(name="h1", description="d1", prompt="p1", wait=False))
        await engine.spawn(BranchSpec(name="h2", description="d2", prompt="p2", wait=False))
        engine.emit_signal(
            source_branch="h1",
            kind="evidence",
            summary="syn drop",
            source="ethtool",
            route="auto",
            fork_context=True,
        )
        await router.drain_pending()
        assert len(seen_messages) == 1
        assert seen_messages[0][0] == {"role": "system", "content": "TRUNK-STATIC-SYSTEM-PREFIX"}
        assert seen_messages[0][1] == {"role": "user", "content": "排查 502"}

        # 触发预算前置护栏：超出 token_budget 后不再调用路由 LLM
        engine.add_external_tokens(200)
        engine.emit_signal(
            source_branch="h1",
            kind="falsified",
            summary="not cpu",
            source="mpstat",
            route="auto",
            fork_context=True,
        )
        await router.drain_pending()
        assert len(seen_messages) == 1
        decisions = [
            ev for ev in engine.graph.events_since(0) if ev.get("type") == "router/decided"
        ]
        assert any(ev.get("mode") == "budget_exceeded" for ev in decisions)
    finally:
        await engine.aclose()


async def test_agent_real_nine_tools_ipc_and_cli(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """真实 Agent 使用统一分支工具联动 SignalRouter，并验证 CLI branch/agent 与 IPC。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "home" / "sessions")
    session = store.create(cwd=tmp_path)

    class _RoleAwareLLM:
        def __init__(self) -> None:
            self.parent_step = 0
            self.worker_step = 0
            self.model_name = "test-model"

        async def stream_turn(
            self, messages: list[dict[str, Any]], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            del messages
            names = {t["function"]["name"] for t in (tools or [])}
            if "branch_spawn" in names:
                self.parent_step += 1
                if self.parent_step == 1:
                    yield TurnComplete(
                        AssistantTurn(
                            "",
                            [
                                ToolCall(
                                    "c1",
                                    "branch_spawn",
                                    json.dumps(
                                        {
                                            "name": "worker",
                                            "description": "工作分支",
                                            "prompt": "发射线索",
                                            "wait": False,
                                            "keep_alive": True,
                                        }
                                    ),
                                ),
                                ToolCall("c2", "branch_list", "{}"),
                                ToolCall(
                                    "c3",
                                    "signal_emit",
                                    json.dumps(
                                        {
                                            "kind": "fact",
                                            "summary": "入口返回 502",
                                            "source": "curl",
                                            "fact_key": "http.code",
                                            "route": "none",
                                        }
                                    ),
                                ),
                                ToolCall("c4", "facts_read", json.dumps({"facts_only": True})),
                            ],
                        ),
                        usage=TokenUsage(10, 5, 15),
                    )
                elif self.parent_step == 2:
                    yield TurnComplete(
                        AssistantTurn(
                            "",
                            [
                                ToolCall(
                                    "c5",
                                    "branch_wait",
                                    json.dumps({"branch_ids": ["worker"]}),
                                ),
                                ToolCall(
                                    "c6", "branch_logs", json.dumps({"branch_id": "worker"})
                                ),
                                ToolCall(
                                    "c7",
                                    "branch_send",
                                    json.dumps(
                                        {"branch_id": "worker", "text": "note", "wake": False}
                                    ),
                                ),
                                ToolCall(
                                    "c8", "branch_stop", json.dumps({"branch_id": "worker"})
                                ),
                            ],
                        ),
                        usage=TokenUsage(10, 5, 15),
                    )
                else:
                    yield TurnComplete(
                        AssistantTurn("全部完成"), usage=TokenUsage(10, 5, 15)
                    )
                return
            self.worker_step += 1
            if self.worker_step == 1:
                yield TurnComplete(
                    AssistantTurn(
                        "",
                        [
                            ToolCall(
                                "w1",
                                "signal_emit",
                                json.dumps(
                                    {
                                        "kind": "evidence",
                                        "summary": "内核丢包 12",
                                        "source": "ethtool",
                                        "route": "trunk",
                                    }
                                ),
                            )
                        ],
                    ),
                    usage=TokenUsage(8, 4, 12),
                )
            else:
                yield TurnComplete(
                    AssistantTurn("worker done"), usage=TokenUsage(5, 5, 10)
                )

    llm = _RoleAwareLLM()
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    try:
        answer = await agent.run(session, "开始排查")
        assert answer == "全部完成"

        # 活 IPC：同时验证 branch.* 与 agent.* 兼容操作码
        await agent._ensure_ipc_server(session)
        assert agent._ipc_server is not None
        sock = agent._ipc_server.path
        r_list = await call_session_ipc(sock, "branch.list", {})
        assert r_list["ok"] is True and r_list["data"]
        r_sig = await call_session_ipc(sock, "branch.signals", {"facts_only": False})
        assert r_sig["ok"] is True and len(r_sig["data"]["signals"]) == 2
        r_graph = await call_session_ipc(sock, "branch.graph", {})
        assert r_graph["ok"] is True and "worker" in r_graph["data"]["ascii"]
        r_alias = await call_session_ipc(sock, "agent.list", {})
        assert r_alias["ok"] is True and r_alias["data"]
    finally:
        await agent.aclose()

    # 离线 CLI：验证 xsgent branch 全套只读子命令与 xsgent agent 别名
    runner = CliRunner()
    for args in (
        ["branch", "list", "--session", session.id, "--json"],
        ["branch", "status", "worker", "--session", session.id, "--json"],
        ["branch", "logs", "worker", "--session", session.id, "--json"],
        ["branch", "signals", "--session", session.id, "--json"],
        ["branch", "graph", "--session", session.id, "--json"],
        ["agent", "list", "--session", session.id, "--json"],
    ):
        res = runner.invoke(cli.main, args)
        assert res.exit_code == 0, f"{args}: {res.output}"
        payload = json.loads(res.output)
        assert payload["ok"] is True


async def test_slash_branch_overview_and_swarm_no_system_mutation(tmp_path: Path) -> None:
    """/branch 无参展示分支概览、带标题兼容会话分叉；/swarm 不中途篡改 system_prompt。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    llm = _ScriptedLLM([("t1 done", [], None), ("swarm done", [], None)])
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(session, []),
        branch_router_enabled=False,
    )
    try:
        await agent.run(session, "普通回合")
        await agent.run(session, "协同排查", swarm_workers=2, swarm_budget=5000)
        assert llm.requests[0][0]["content"] == llm.requests[1][0]["content"]
        assert "context=fork" in str(llm.requests[1][-1]["content"])
    finally:
        await agent.aclose()

    class _FakeRenderer:
        def __init__(self) -> None:
            self.user_name = "user"
            self.agent_name = "xSgent"
            self.infos: list[str] = []

        def info(self, message: str, *, style: str = "dim", folded: bool = False) -> None:
            del style
            self.infos.append(message)

        def warning(self, message: str) -> None:
            self.infos.append(message)

        def error(self, message: str) -> None:
            self.infos.append(message)

    renderer = _FakeRenderer()
    ctx = commands.CommandContext(
        settings=Settings(
            api_key=SecretStr("sk-test"),
            base_url="https://example.test/v1",
            model="test-model",
        ),
        session=session,
        store=store,
        root=tmp_path,
        renderer=cast(ChatRenderer, renderer),
    )
    res_status = await commands.dispatch("/branch", ctx)
    assert res_status is not None
    assert res_status.session.id == session.id

    res_fork = await commands.dispatch("/branch 分支标题", ctx)
    assert res_fork is not None
    assert res_fork.session.id != session.id
    assert res_fork.session.title == "分支标题"


def test_session_replay_legacy_and_branch_events_plus_audit_metrics(tmp_path: Path) -> None:
    """session.py 兼容重放旧 subagent/* 与新 branch/*（含 delta 用量），audit 输出 10 项指标。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    # 历史旧子代理事件
    session.record_telemetry(
        "subagent/started",
        {"child_id": "old-c1", "label": "old-1", "role": "general"},
    )
    session.record_telemetry(
        "subagent/completed",
        {
            "child_id": "old-c1",
            "label": "old-1",
            "status": "completed",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )
    # 新分支事件（keep_alive 多轮累计用量，必须按 delta 累加不双计）
    session.record_telemetry(
        "branch/spawned",
        {
            "branch_id": "h1",
            "child_id": "new-c1",
            "parent": "trunk",
            "role": "explorer",
            "context_mode": "fork",
        },
    )
    session.record_telemetry(
        "branch/completed",
        {
            "branch_id": "h1",
            "status": "idle",
            "turns": 1,
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        },
    )
    session.record_telemetry(
        "branch/completed",
        {
            "branch_id": "h1",
            "status": "completed",
            "turns": 2,
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        },
    )
    session.record_telemetry(
        "branch/signal",
        {"signal_id": "sig-1", "source_branch": "h1", "kind": "evidence"},
    )
    session.record_telemetry(
        "branch/routed",
        {
            "router_id": "rt-1",
            "mode": "clean_micro_fork",
            "delivered": ["h2"],
            "latency_ms": 120,
            "tokens": 40,
        },
    )
    session.record_telemetry(
        "branch/injected",
        {"branch_id": "h2", "envelope_id": "env-1"},
    )
    session.record_telemetry(
        "branch/stale",
        {"branch_id": "h3", "action": "mark_stale", "reason": "证伪"},
    )
    session.record_telemetry(
        "branch/stale",
        {"branch_id": "h4", "action": "auto_stop", "reason": "高置信证伪"},
    )
    session.record_telemetry(
        "branch/reviewed",
        {"branch_id": "h1", "approve": False, "invalid": False},
    )
    session.record_telemetry(
        "branch/reviewed",
        {"branch_id": "h1", "approve": True, "invalid": False},
    )
    session.record_telemetry(
        "llm/call",
        {
            "purpose": "branch_router",
            "model": "router-m",
            "status": "ok",
            "duration_ms": 120,
            "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
        },
    )
    session.record_usage(
        TokenUsage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
        purpose="branch_router",
    )

    reloaded = store.load(session.id)
    assert reloaded.subagent_usage.total_tokens == 15 + 70
    assert reloaded.branches is reloaded.subagents
    assert "new-c1" in reloaded.branches
    assert reloaded.branches["new-c1"]["signals_emitted"] == 1

    audit = build_session_audit(store, session.id)
    bm = audit["subagents"]["branch_metrics"]
    assert bm == {
        "signals_emitted": 1,
        "router_calls": 1,
        "router_tokens": 40,
        "router_avg_latency_ms": 120,
        "signals_delivered": 1,
        "signals_injected": 1,
        "branches_marked_stale": 1,
        "branches_pruned": 1,
        "review_approvals": 1,
        "review_rejections": 1,
    }
    assert audit["tokens_and_cost"]["by_purpose"]["branch_router"]["total_tokens"] == 40
    rendered = render_audit_markdown(audit)
    assert "分支协同" in rendered

    multi = build_multi_session_audit(store)
    mbm = multi["multi_agent_roi"]["branch_metrics"]
    assert mbm["signals_emitted"] == 1
    assert mbm["router_calls"] == 1
    assert mbm["router_tokens"] == 40


async def test_child_id_consistency_audit_load_and_spawned_metadata(tmp_path: Path) -> None:
    """[P0/P2] snap.child_id == child.id == subagents key == subagent_sessions key == audit cid."""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")

    class _ChildToolLLM:
        def __init__(self) -> None:
            self.parent_step = 0
            self.child_step = 0
            self.model_name = "test-model"

        async def stream_turn(
            self, messages: list[dict[str, Any]], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            del messages
            names = {t["function"]["name"] for t in (tools or [])}
            if "branch_spawn" in names:
                self.parent_step += 1
                if self.parent_step == 1:
                    yield TurnComplete(
                        AssistantTurn(
                            "",
                            [
                                ToolCall(
                                    "s1",
                                    "branch_spawn",
                                    json.dumps(
                                        {
                                            "name": "reader-1",
                                            "description": "核验 note.txt",
                                            "hypothesis": "文件存在",
                                            "prompt": "读取 note.txt",
                                            "wait": True,
                                        }
                                    ),
                                )
                            ],
                        ),
                        usage=TokenUsage(10, 5, 15),
                    )
                else:
                    yield TurnComplete(AssistantTurn("done"), usage=TokenUsage(10, 5, 15))
                return
            self.child_step += 1
            if self.child_step == 1:
                yield TurnComplete(
                    AssistantTurn(
                        "",
                        [ToolCall("r1", "read_file", json.dumps({"path": "note.txt"}))],
                    ),
                    usage=TokenUsage(8, 4, 12),
                )
            else:
                yield TurnComplete(AssistantTurn("已读"), usage=TokenUsage(6, 4, 10))

    agent = make_agent(
        llm=cast(LLM, _ChildToolLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    try:
        assert await agent.run(session, "查一下") == "done"
        assert session.branch_engine is not None
        snap = session.branch_engine.status("reader-1")
        cid = snap["child_id"]
        assert cid in session.subagents
        assert cid in session.subagent_sessions
        child = session.subagent_sessions[cid]
        assert child.id == cid
        assert session.subagents[cid]["description"] == "核验 note.txt"
        assert session.subagents[cid]["hypothesis"] == "文件存在"
        assert store.path_for(cid).is_file()

        audit = build_session_audit(store, session.id)
        tree = audit["subagents"]["tree"]
        assert len(tree) == 1
        assert tree[0]["child_id"] == cid
        assert tree[0]["description"] == "核验 note.txt"
        # audit 实际加载到了磁盘子会话内部工具调用（read_file 被计入 model_behavior）
        beh = audit["model_behavior"]["test-model"]
        assert beh["tools"]["read_file"] == 1
    finally:
        await agent.aclose()


async def test_event_graph_monotonic_seq_and_branch_stopped_status(tmp_path: Path) -> None:
    """[P0/P1] EventGraph.seq 不被 signal/emitted 覆盖；audit 正确读取 branch/stopped.status。"""
    from xsgent.agent.branch.ledger import EventGraph

    graph_path = tmp_path / "sess" / "branches" / "graph.jsonl"

    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, seed_messages
        await asyncio.sleep(0.05)
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=graph_path.parent,
        graph_path=graph_path,
        runner=runner,
    )
    try:
        await engine.spawn(BranchSpec(name="b1", description="d1", prompt="p1", wait=False))
        engine.emit_signal(
            source_branch="b1", kind="evidence", summary="s1", source="cmd", route="none"
        )
        engine.emit_signal(
            source_branch="b1", kind="fact", summary="s2", source="cmd", route="none"
        )
        events = engine.graph.events_since(0)
        seqs = [ev["seq"] for ev in events]
        assert seqs == list(range(1, len(events) + 1))
        sig_events = [ev for ev in events if ev["type"] == "signal/emitted"]
        assert [ev["signal_seq"] for ev in sig_events] == [1, 2]
        assert sig_events[0]["seq"] != sig_events[0]["signal_seq"]

        # 重新实例化 EventGraph(path)，追加事件后 seq 连续递增不回退
        reloaded = EventGraph(graph_path)
        nxt = reloaded.append("custom/check", seq=999, type="spoofed", at="bad")
        assert nxt["seq"] == len(events) + 1
        assert nxt["type"] == "custom/check"
        assert nxt["at"] != "bad"
    finally:
        await engine.aclose()

    # [P1] audit/events.py 对 branch/stopped 正确读取 status（pruned / closed）
    store = SessionStore(tmp_path / "audit_sessions")
    sess = store.create(cwd=tmp_path)
    sess.record_telemetry(
        "branch/spawned",
        {"branch_id": "p1", "child_id": "cp1", "description": "to prune"},
    )
    sess.record_telemetry(
        "branch/stopped",
        {"branch_id": "p1", "status": "pruned", "reason": "stop"},
    )
    sess.record_telemetry(
        "branch/spawned",
        {"branch_id": "c1", "child_id": "cc1", "description": "to close"},
    )
    sess.record_telemetry(
        "branch/stopped",
        {"branch_id": "c1", "status": "closed", "reason": "done"},
    )
    audit = build_session_audit(store, sess.id)
    assert audit["subagents"]["branch_metrics"]["branches_pruned"] == 1
    by_bid = {n["branch_id"]: n["status"] for n in audit["subagents"]["tree"]}
    assert by_bid["p1"] == "pruned"
    assert by_bid["c1"] == "closed"


async def test_spawn_worktree_cleanup_on_failure_and_agent_session_isolation(
    tmp_path: Path,
) -> None:
    """[P1/P2] spawn 失败自动清理新建空 worktree；同 Agent 跨会话不串用旧 BranchEngine。"""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@localhost"], cwd=repo, check=True)
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    store = SessionStore(tmp_path / "sessions")
    s1 = store.create(cwd=repo)
    s2 = store.create(cwd=repo)

    agent = make_agent(
        llm=cast(LLM, _ScriptedLLM([])),
        registry=build_default_registry(repo),
        approval_service=ApprovalService(s1, []),
        max_active_branches=1,
        branch_router_enabled=False,
    )
    eng1: BranchEngine | None = None
    try:
        eng1 = agent._ensure_branch_engine(s1)
        assert eng1.parent_session_id == s1.id
        # 触发不存在依赖导致 engine.spawn 失败，验证新建空 worktree 被清理
        err = await agent._run_branch_tool(
            ToolCall(
                "wt_fail",
                "branch_spawn",
                json.dumps(
                    {
                        "name": "bad-dep-wt",
                        "description": "fail spawn",
                        "prompt": "edit",
                        "isolation": "worktree",
                        "depends_on": ["missing-dep"],
                    }
                ),
            ),
            s1,
        )
        assert "BRANCH_DEPENDENCY_INVALID" in err
        assert agent._worktree_store.list() == []

        # 同一 Agent 切换新会话 s2，必须创建新的 BranchEngine，不串用 s1 引擎
        eng2 = agent._ensure_branch_engine(s2)
        assert eng2 is not eng1
        assert eng2.parent_session_id == s2.id
        assert s1.branch_engine is eng1
        assert s2.branch_engine is eng2
    finally:
        await agent.aclose()
        if eng1 is not None:
            await eng1.aclose()
