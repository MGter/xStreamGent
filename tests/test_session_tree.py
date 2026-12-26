"""只按会话日志中的派发、判断和接收证据画树。"""

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.session import Session, SessionStore
from xsgent.app.session_tree import SessionTree
from xsgent.app.view.branch_names import branch_names, model_label
from xsgent.app.view.display import subagent_state
from xsgent.config import Settings
from xsgent.web.hub import Client, Hub, HubError
from xsgent.web.protocol import SessionTreeResponse


def spawn(session: Session, branch: str, **extra: Any) -> None:
    session.record_telemetry(
        "branch/spawned",
        {
            "branch_id": branch,
            "child_id": f"child-{branch}",
            "description": "验证构建",
            "step": 3,
            "batch_id": "parallel",
            "parent": "trunk",
            **extra,
        },
    )


def test_tree_replay_and_incremental_receipts(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    emit = session.record_telemetry
    tree = SessionTree()
    emit("turn/started", {})
    spawn(session, "a", context_mode="clean", state="queued", model="group/team")
    spawn(session, "b", context_mode="fork", worktree_id="wt-b", worktree_origin="new")
    first = tree.read(store, session.id)
    assert first[1]["batch"] == first[2]["batch"]
    assert first[1]["modelLabel"] == "计划模型 · group/team"
    emit("branch/started", {"branch_id": "a", "turns": 1})
    emit("branch/model", {"branch_id": "a", "model": "group/team", "response_model": "vendor/real"})
    emit("branch/usage", {"branch_id": "a", "model": "group/team"})
    emit("tool/executed", {"arguments": "私有参数"})
    for branch in ("a", "b"):
        emit("branch/completed", {"branch_id": branch, "status": "idle"})
    before = tree.read(store, session.id)
    assert [row["kind"] for row in before] == ["turn", "spawn", "spawn", "end", "end"]
    assert (
        before[1]["modelLabel"]
        == before[3]["modelLabel"]
        == "执行模型 · vendor/real（请求 · group/team）"
    )
    assert first[1]["status"] == "queued"
    assert "私有参数" not in str(before)
    for _ in range(2):
        emit(
            "branch/received",
            {
                "branch_id": "trunk",
                "step": 8,
                "method": "branch_wait",
                "sources": [
                    {"branch_id": b, "turns": 1, "status": "idle", "summary": b} for b in ("a", "b")
                ],
            },
        )
    for ok, check in ((True, True), (False, False), (True, False)):
        emit("worktree/applied", {"ok": ok, "worktree_id": "wt-b", "check_only": check})
    emit("turn/completed", {})
    emit("turn/started", {})
    emit("branch/started", {"branch_id": "a", "turns": 2})
    emit("branch/model", {"branch_id": "a", "model": "vendor/next"})
    emit(
        "branch/received",
        {
            "branch_id": "trunk",
            "step": 2,
            "sources": [{"branch_id": "a", "turns": 2, "status": "failed", "summary": "失败"}],
        },
    )
    rows = tree.read(store, session.id)
    assert rows == SessionTree().read(store, session.id)
    assert [row["kind"] for row in rows[len(before) :]] == [
        "join",
        "apply",
        "answer",
        "turn",
        "resume",
        "join",
    ]
    assert rows[5]["summaries"] == ["a", "b"] and rows[5]["method"] == "branch_wait"
    assert rows[-1]["summaries"] == ["收到错误 · 失败"]
    assert rows[-2]["run"] == 2 and rows[-2]["model"] == "vendor/next"
    assert rows[1] == before[1]
    assert store.load(session.id).subagents["child-b"]["worktree_state"] == "applied"
    SessionTreeResponse.model_validate({"events": rows})


def test_received_across_turns_tracks_spawn_and_received_turns(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.active_turn_id = "turn-1"
    session.record_telemetry("turn/started", {})
    spawn(session, "a")
    session.record_telemetry(
        "branch/received",
        {
            "branch_id": "trunk",
            "step": 8,
            "sources": [{"branch_id": "a", "turns": 1, "summary": "x"}],
        },
    )
    row = session.subagents["child-a"]
    assert (row["spawn_turn"], row["received_turn"], row["received_step"]) == (
        "turn-1",
        "turn-1",
        8,
    )
    session.active_turn_id = "turn-2"
    session.record_telemetry("turn/started", {})
    session.record_telemetry("branch/started", {"branch_id": "a", "turns": 2})
    assert "received_turn" not in session.subagents["child-a"]
    session.record_telemetry(
        "branch/received",
        {
            "branch_id": "trunk",
            "step": 2,
            "sources": [{"branch_id": "a", "turns": 2, "summary": "y"}],
        },
    )
    assert session.subagents["child-a"]["received_turn"] == "turn-2"
    assert session.subagents["child-a"]["received_step"] == 2
    reloaded = store.load(session.id).subagents["child-a"]
    assert (reloaded["spawn_turn"], reloaded["received_turn"]) == ("turn-1", "turn-2")


def test_signal_titles_and_legacy_routed_decision(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    emit = session.record_telemetry
    tree = SessionTree()
    kinds = {
        "branch_steer": "收到指令",
        "branch_signal": "收到信号",
        "branch_escalation": "收到升级信号",
        "branch_review": "收到验收退回意见",
    }
    for kind in kinds:
        emit("branch/injected", {"branch_id": "a", "sender": "trunk", "kind": kind, "step": 2})
    emit(
        "branch/injected",
        {"branch_id": "trunk", "sender": "a", "kind": "branch_escalation", "step": 3},
    )
    emit("branch/signal", {"signal_id": "sig-1", "source_branch": "a", "kind": "evidence"})
    emit(
        "branch/routed",
        {
            "router_id": "r1",
            "signal_ids": ["sig-1"],
            "mode": "micro_fork",
            "delivered": ["b"],
            "escalated": True,
            "latency_ms": 123,
            "reason": "需要主干",
        },
    )
    emit(
        "decision/started",
        {
            "decision_id": "d2",
            "router_id": "r2",
            "kind": "branch_router",
            "mode": "micro_fork",
            "model": "m",
            "sources": ["a"],
        },
    )
    emit(
        "branch/routed",
        {"router_id": "r2", "signal_ids": [], "delivered": ["b"], "escalated": False},
    )
    emit(
        "decision/completed",
        {"decision_id": "d2", "router_id": "r2", "kind": "branch_router", "status": "completed"},
    )
    rows = tree.read(store, session.id)
    signals = [row for row in rows if row["kind"] == "signal"]
    assert [row["title"] for row in signals[:4]] == list(kinds.values())
    assert all(row["sources"] == ["trunk"] and row["step"] == 2 for row in signals[:4])
    assert [row["method"] for row in signals[:4]] == list(kinds)
    assert signals[4]["branch"] == "trunk" and signals[4]["title"] == "收到升级信号"
    decisions = [row for row in rows if row["kind"] == "decision"]
    assert len(decisions) == 2
    legacy = next(
        row
        for row in decisions
        if row["sources"] == ["a"] and row["title"] == "判断信号去向 · 微路由"
    )
    end = next(row for row in rows if row["kind"] == "end" and row["branch"] == legacy["branch"])
    assert "投递 b" in end["summary"] and "升级主干" in end["summary"]
    assert "需要主干" in end["summary"] and end["durationMs"] == 123
    join = next(
        row for row in rows if row["kind"] == "join" and row["sources"] == [legacy["branch"]]
    )
    assert join["branch"] == "trunk"
    assert not session.subagents


def test_subagent_state_labels() -> None:
    assert subagent_state({"status": "idle"})[0] == "已完成·驻留"
    assert subagent_state({"status": "starting"})[0] == "已派发"
    assert subagent_state({"status": "unknown"})[0] == "结束未记录"


def test_tree_handles_partial_logs_and_session_changes(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    a, b = store.create(tmp_path), store.create(tmp_path)
    tree = SessionTree()
    a.record_telemetry("subagent/started", {"child_id": "subagent-1", "role": "explorer"})
    path = store.path_for(a.id)
    with path.open("ab") as out:
        out.write(b'bad-json\n{"type":"turn/started"')
    first = tree.read(store, a.id)
    assert len(first) == 1 and first[0]["title"] == "调研代理 · 1"
    assert "step" not in first[0] and "batch" not in first[0]
    with path.open("ab") as out:
        out.write(b"}\n")
    assert len(tree.read(store, a.id)) == 2
    assert not tree.read(store, b.id)
    assert len(tree.read(store, a.id)) == 2
    path.write_bytes(b'{"type":"turn/started"}\n')
    assert [e["kind"] for e in tree.read(store, a.id)] == ["turn"]


def test_names_and_models() -> None:
    assert list(
        branch_names(
            {
                "1": {"branch_id": "branch-1", "description": "验证构建"},
                "2": {"branch_id": "branch-2", "description": "验证构建"},
                "3": {"role": "verifier", "description": "验收 branch-2 (r1)"},
                "4": {"label": "fix-panel", "description": "执行任务"},
            }
        ).values()
    ) == ["验证构建", "验证构建 · 2", "验收「验证构建 · 2」· 第 1 轮", "fix-panel"]
    assert "未记录" in model_label({})
    assert "待分配" in model_label({"status": "queued"})
    assert "实际模型未返回" in model_label({"model": "group/router"})
    assert model_label({"model": "provider/x", "response_model": "x"}) == "执行模型 · provider/x"


async def test_session_tree_rpc_scopes_decisions_and_nested_branches(tmp_path: Path) -> None:
    settings = Settings(
        api_key=SecretStr("test"), model="test-model", base_url="http://test.example/v1"
    )
    store = SessionStore(tmp_path / "sessions")
    hub, client = Hub(settings=settings, root=tmp_path, store=store), Client()
    try:
        unopened = store.create(tmp_path)
        with pytest.raises(HubError, match="没打开"):
            await hub.handle(client, "session.tree", {"session": unopened.id})
        snap = await hub.handle(client, "session.open", {"session": ""})
        sid = snap["meta"]["id"]
        session = hub.views[sid].session
        emit = session.record_telemetry
        decision = {
            "kind": "branch_router",
            "mode": "snapshot_fork",
            "decision_id": "x",
            "model": "group/team",
        }
        emit("decision/started", decision)
        emit(
            "decision/completed",
            {**decision, "status": "completed", "returned": True, "response_model": "actual"},
        )
        data = await hub.handle(client, "session.tree", {"session": sid})
        assert [e["kind"] for e in data["events"]] == ["decision", "end", "join"]
        assert data["events"][0]["title"] == "判断信号去向 · 快照路由"
        assert "actual" in data["events"][1]["modelLabel"]
        assert not session.subagents
        spawn(session, "a")
        spawn(session, "b", parent="a")
        emit(
            "branch/received",
            {"branch_id": "a", "sources": [{"branch_id": "b", "turns": 1, "summary": "结果"}]},
        )
        nested = (await hub.handle(client, "session.tree", {"session": sid}))["events"]
        assert nested[-1]["branch"] == nested[-2]["parent"] == "a"
        assert session.subagents["child-b"]["parent_id"] == "child-a"
        assert store.load(sid).subagents["child-b"]["depth"] == 2
    finally:
        await hub.aclose()
