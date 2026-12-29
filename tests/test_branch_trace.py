"""分支遥测应忠实反映工具消息中的结果。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

from _runtime_factories import make_agent, make_branch_engine

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import BranchSpec, BranchTurnResult, InboxEnvelope
from xsgent.agent.branch.trace import BranchTrace
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.app.session_tree import SessionTree
from xsgent.llm import LLM, AssistantTurn, StreamEvent, ToolCall, TurnComplete


class _LLM:
    model_name = "worker-model"
    step = 0

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        if not any(t["function"]["name"] == "branch_spawn" for t in tools or []):
            yield TurnComplete(AssistantTurn("结果" * 180, response_model="vendor/fallback"))
            return
        self.step += 1
        if self.step == 1:
            calls = [
                ToolCall(
                    name,
                    "branch_spawn",
                    json.dumps(dict(name=name, description="定位", prompt="排查", wait=wait)),
                )
                for name, wait in [("sync", True), ("later", False)]
            ]
        elif self.step <= 3:
            calls = [ToolCall(f"w{self.step}", "branch_wait", '{"branch_ids":["sync","later"]}')]
        else:
            calls = []
        yield TurnComplete(AssistantTurn("" if calls else "完成", calls))


async def test_receipts_follow_tool_messages(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    agent = make_agent(
        llm=cast(LLM, _LLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    try:
        assert await agent.run(session, "开始") == "完成"
    finally:
        await agent.aclose()
    events = store.read_events(session.id)
    spawned = [e for e in events if e["type"] == "branch/spawned"]
    assert {e["call_id"] for e in spawned} == {"sync", "later"}
    assert len({e["batch_id"] for e in spawned}) == 1 and spawned[0]["batch_id"]
    assert all(e["step"] == 1 and e["worktree_origin"] == "" for e in spawned)
    models = [e for e in events if e["type"] == "branch/model"]
    assert {e["branch_id"] for e in models if e["model"] == "worker-model"} == {"sync", "later"}
    assert all(row["response_model"] == "vendor/fallback" for row in session.subagents.values())
    receipts = [e for e in events if e["type"] == "branch/received"]
    assert [e["method"] for e in receipts] == ["branch_spawn", "branch_wait"]
    assert [e["call_id"] for e in receipts] == ["sync", "w2"]
    for step, (receipt, branch) in enumerate(zip(receipts, ["sync", "later"], strict=True), 1):
        assert receipt["branch_id"] == "trunk" and receipt["step"] == step
        assert receipt["sources"] == [
            {"branch_id": branch, "turns": 1, "status": "completed", "summary": "结果" * 120}
        ]
        assert any(
            e.get("message", {}).get("tool_call_id") == receipt["call_id"]
            for e in events[: events.index(receipt)]
        )


def test_truncated_wait_and_previous_turn_preview() -> None:
    events: list[dict[str, Any]] = []
    trace = BranchTrace(lambda _, payload: events.append(payload))
    trace.answers.update({("a", 1), ("b", 1), ("c", 1)})
    rows = [
        {"branch_id": branch, "turns": turn, "state": "idle", "result_preview": "结果"}
        for branch, turn in [("a", 2), ("b", 1), ("c", 1)]
    ]
    content = json.dumps({"reached": rows}, indent=2, ensure_ascii=False)
    trace.received("parent", 3, "wait", content[:-12], wait=True)
    assert [s["branch_id"] for s in events[0]["sources"]] == ["b"]
    trace.received("parent", 4, "next", content, wait=True)
    assert [s["branch_id"] for s in events[1]["sources"]] == ["c"]


async def test_trunk_signal_injection_is_recorded(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    async def runner(handle: Any, prompt: str, messages: list[Any]) -> BranchTurnResult:
        return BranchTurnResult(status="completed", answer="完成")

    engine = make_branch_engine(
        parent_session_id=session.id,
        snapshot_dir=tmp_path / "branches",
        runner=runner,
        on_event=session.record_telemetry,
    )
    engine.enqueue_trunk_envelope(
        InboxEnvelope(
            id="env-1",
            kind="branch_escalation",
            sender="branch-1",
            text="需要主干处理的证据",
            urgency="hard",
            signal_id="sig-1",
        )
    )

    class _FinalLLM:
        model_name = "main-model"

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            yield TurnComplete(AssistantTurn("完成"))

    agent = make_agent(
        llm=cast(LLM, _FinalLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        branch_engine=engine,
    )
    try:
        assert await agent.run(session, "开始") == "完成"
    finally:
        await agent.aclose()
        await engine.aclose()
    events = store.read_events(session.id)
    injected = [
        event
        for event in events
        if event.get("type") == "branch/injected" and event.get("branch_id") == "trunk"
    ]
    assert len(injected) == 1
    assert injected[0]["kind"] == "branch_escalation"
    assert injected[0]["sender"] == "branch-1" and injected[0]["signal_id"] == "sig-1"
    signals = [
        event
        for event in SessionTree().read(store, session.id)
        if event["kind"] == "signal" and event["branch"] == "trunk"
    ]
    assert [event["title"] for event in signals] == ["收到升级信号"]


async def test_verifier_retry_has_start_and_end(tmp_path: Path) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def runner(handle: Any, prompt: str, messages: list[Any]) -> BranchTurnResult:
        if handle.reviewer_of and handle.snapshot.turns == 2:
            engine.submit_review(
                handle.reviewer_of,
                approve=True,
                feedback="通过",
                reviewer=handle.snapshot.branch_id,
            )
        return BranchTurnResult(status="completed", answer="完成")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path,
        runner=runner,
        on_event=lambda name, data: events.append((name, data)),
    )
    try:
        await engine.spawn(
            BranchSpec(
                name="worker", description="排查", prompt="排查", verify=True, acceptance="通过"
            )
        )
    finally:
        await engine.aclose()
    verifier = next(
        data["branch_id"]
        for name, data in events
        if name == "branch/spawned" and data.get("reviewer_of") == "worker"
    )
    assert [
        (name, data["turns"])
        for name, data in events
        if data.get("branch_id") == verifier and name in ("branch/started", "branch/completed")
    ] == [("branch/started", 1), ("branch/started", 2), ("branch/completed", 2)]
