"""设计 0030 A1（P0-5）：run 身份、取消归因、事件去重与完成宣称旁路。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent, make_branch_engine

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import BranchSpec, BranchTurnResult
from xsgent.agent.branch.run_trace import RunTrace, normalize_cancel_reason
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.agent.verification.claims import evaluate_claim_check
from xsgent.app.audit.cancellations import attribute_cancellations, summarize_cancellations
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TurnComplete


async def test_engine_run_trace_and_first_terminal_wins(tmp_path: Path) -> None:
    """branch/run_started 必填字段齐全；首个终止控制事件胜出，不被后续 stop 覆盖。"""
    events: list[tuple[str, dict[str, Any]]] = []
    started = asyncio.Event()

    async def runner(handle: Any, prompt: str, messages: list[Any]) -> BranchTurnResult:
        started.set()
        await asyncio.sleep(3600)
        return BranchTurnResult(status="completed", answer="never")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path / "branches",
        runner=runner,
        on_event=lambda name, data: events.append((name, data)),
        parent_turn_provider=lambda: "turn-parent",
        budget_resolver=lambda _handle: (120_000, 120_000),
    )
    initial = engine.spawn_handle(BranchSpec(name="w", description="排查", prompt="排查"))
    await asyncio.wait_for(started.wait(), 1)
    runs = [data for name, data in events if name == "branch/run_started"]
    assert len(runs) == 1
    required = {
        "run_id",
        "branch_id",
        "parent_turn_id",
        "child_id",
        "worktree_id",
        "base_commit",
        "effective_budget_ms",
        "hard_cap_ms",
        "policy_version",
    }
    assert required <= set(runs[0])
    assert runs[0]["parent_turn_id"] == "turn-parent"
    assert runs[0]["effective_budget_ms"] == 120_000
    assert runs[0]["hard_cap_ms"] == 120_000
    run_id = runs[0]["run_id"]

    assert engine.mark_cancel(initial, "timeout", "timeout") == ("timeout", "timeout")
    # 后续 branch_stop 清理不能覆盖已确认的超时，并计一次冲突
    assert engine.mark_cancel(initial, "branch_stop", "branch_engine") == ("timeout", "timeout")
    trace = engine.trace_for(run_id)
    assert trace is not None and trace.terminal == ("timeout", "timeout")
    assert trace.conflicts == 1
    await engine.stop(initial.snapshot.branch_id, reason="stop after timeout")
    completed = [data for name, data in events if name == "branch/completed"]
    assert completed and completed[-1]["run_id"] == run_id
    assert completed[-1]["status"] == "cancelled"
    assert completed[-1]["cancel_reason"] == "timeout"
    await engine.aclose()


async def test_resident_wake_gets_new_run_id(tmp_path: Path) -> None:
    """驻留分支唤醒生成新 run_id，并关联 parent_run_id。"""
    events: list[tuple[str, dict[str, Any]]] = []

    async def runner(handle: Any, prompt: str, messages: list[Any]) -> BranchTurnResult:
        return BranchTurnResult(status="completed", answer="完成")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path / "branches",
        runner=runner,
        on_event=lambda name, data: events.append((name, data)),
    )
    handle = engine.spawn_handle(
        BranchSpec(name="w", description="驻留任务", prompt="做", keep_alive=True)
    )
    await engine.wait([handle.snapshot.branch_id], until="done", timeout_seconds=2)
    assert handle.snapshot.state == "idle"
    engine.send(handle.snapshot.branch_id, "继续", wake=True)
    for _ in range(100):
        if len([1 for name, _ in events if name == "branch/run_started"]) >= 2:
            break
        await asyncio.sleep(0.01)
    await engine.wait([handle.snapshot.branch_id], until="done", timeout_seconds=2)
    runs = [data for name, data in events if name == "branch/run_started"]
    assert len(runs) == 2
    assert runs[0]["run_id"] != runs[1]["run_id"]
    assert runs[1]["parent_run_id"] == runs[0]["run_id"]
    await engine.aclose()


class _HangLLM:
    model_name = "test-model"

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        await asyncio.sleep(3600)
        yield TurnComplete(AssistantTurn("never"))


class _ClaimLLM:
    model_name = "test-model"

    def __init__(self, session: Any, report: dict[str, Any] | None = None) -> None:
        self.session = session
        self.report = report

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        if self.report is not None:
            self.session.record_telemetry("harness/verification_report", self.report)
        yield TurnComplete(AssistantTurn("测试全部通过，已完成修改"))


async def test_turn_cancel_records_user_stop_fields(tmp_path: Path) -> None:
    """用户停止时 turn/completed 写入 cancel_reason、cancel_source 与事件 v1 字段。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = make_agent(
        llm=cast(LLM, _HangLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    task = asyncio.create_task(agent.run(session, "开始"))
    await asyncio.sleep(0.05)
    session.request_cancel("user_stop", "user")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await agent.aclose()
    events = store.read_events(session.id)
    done = [e for e in events if e["type"] == "turn/completed"][-1]
    assert done["status"] == "cancelled"
    assert done["cancel_reason"] == "user_stop"
    assert done["cancel_source"] == "user"
    for event in events:
        if event.get("schema_v") == 1:
            assert event.get("event_id") and event.get("at")


async def test_claim_checked_bypass_and_verified_confirmed(tmp_path: Path) -> None:
    """完成宣称旁路记录：未验证为 insufficient，验证通过为 confirmed，且不存原文片段。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = make_agent(
        llm=cast(LLM, _ClaimLLM(session)),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    try:
        await agent.run(session, "改代码")
    finally:
        await agent.aclose()
    events = store.read_events(session.id)
    checked = [e for e in events if e["type"] == "harness/claim_checked"]
    assert len(checked) == 1
    row = checked[0]
    assert row["state"] == "insufficient"
    assert row["reason"] == "pass_claim_without_verify"
    assert row["kind"] == "pass_claim"
    for key in (
        "claim_id",
        "scope_digest",
        "revision_digest",
        "report_refs",
        "state",
        "reason",
    ):
        assert key in row
    assert "snippet" not in row

    session2 = store.create(tmp_path)
    agent2 = make_agent(
        llm=cast(
            LLM,
            _ClaimLLM(
                session2,
                {"report_id": "rep-1", "status": "passed", "tool": "pytest", "scope": "full"},
            ),
        ),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session2, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    try:
        await agent2.run(session2, "改代码")
    finally:
        await agent2.aclose()
    row2 = next(e for e in store.read_events(session2.id) if e["type"] == "harness/claim_checked")
    assert row2["state"] == "confirmed"
    assert row2["report_refs"] == ["rep-1"]


def test_event_id_dedupe_and_old_events_kept(tmp_path: Path) -> None:
    """(session_id,event_id) 去重；旧记录没有 event_id 时全部保留，不按时间戳去重。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.record_telemetry("probe/telemetry", {"event_id": "ev-same", "x": 1})
    session.record_telemetry("probe/telemetry", {"event_id": "ev-same", "x": 2})
    old = {"type": "probe/old", "at": "2026-12-25T02:12:42Z"}
    store.append_event(session.id, old)
    store.append_event(session.id, old)
    store.append_event(
        session.id, {"type": "probe/dup", "event_id": "ev-dup", "at": "2026-12-25T02:12:42Z"}
    )
    store.append_event(
        session.id, {"type": "probe/dup", "event_id": "ev-dup", "at": "2026-12-25T02:12:42Z"}
    )
    events = store.read_events(session.id)
    assert len([e for e in events if e.get("type") == "probe/telemetry"]) == 1
    assert len([e for e in events if e.get("type") == "probe/old"]) == 2
    assert len([e for e in events if e.get("type") == "probe/dup"]) == 1


def _audit(
    session_id: str, turns: list[dict[str, Any]], signals: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "session": {"id": session_id},
        "outcome_and_rework": {
            "user_friction": {"cancellation_evidence": {"turns": turns, "signals": signals}}
        },
    }


def test_cancellation_attribution_basis_and_conflict() -> None:
    """归因区分 explicit / parent_evidence / conflict / legacy_inferred 并分组用量。"""
    t = "2026-12-25T02:12:42Z"
    parent = _audit(
        "p",
        [
            {
                "at": t,
                "trigger": "user",
                "reason": "user_stop",
                "explicit": True,
                "source": "user",
                "run_id": None,
                "wall_ms": 1000,
                "tokens": 50,
            }
        ],
        [
            {"child": "c1", "at": t, "reason": "timeout", "run_id": "run-1"},
            {"child": "c2", "at": t, "reason": "timeout", "run_id": "run-2"},
            {"child": "c2", "at": t, "reason": "branch_stop", "run_id": "run-2"},
            {"child": "c3", "at": t, "reason": "timeout", "run_id": None},
        ],
    )
    c1 = _audit(
        "c1",
        [
            {
                "at": t,
                "trigger": "subagent",
                "reason": "unknown",
                "explicit": False,
                "source": "unknown",
                "run_id": "run-1",
                "wall_ms": 2000,
                "tokens": 70,
            }
        ],
        [],
    )
    c2 = _audit(
        "c2",
        [
            {
                "at": t,
                "trigger": "subagent",
                "reason": "unknown",
                "explicit": False,
                "source": "unknown",
                "run_id": "run-2",
                "wall_ms": 3000,
                "tokens": None,
            }
        ],
        [],
    )
    c3 = _audit(
        "c3",
        [
            {
                "at": t,
                "trigger": "subagent",
                "reason": "unknown",
                "explicit": False,
                "source": "unknown",
                "run_id": None,
                "wall_ms": 4000,
                "tokens": 10,
            }
        ],
        [],
    )
    result = attribute_cancellations([parent, c1, c2, c3])
    assert result["total"] == 4
    assert result["by_basis"] == {
        "explicit": 1,
        "parent_evidence": 1,
        "conflict": 1,
        "legacy_inferred": 1,
    }
    assert result["by_reason"] == {"user_stop": 1, "timeout": 2, "unknown": 1}
    assert result["conflicts"] == 1
    assert result["by_trigger_reason"]["subagent"] == {"timeout": 2, "unknown": 1}
    assert result["usage_by_reason"]["timeout"]["turns"] == 2
    assert result["usage_by_reason"]["timeout"]["wall_ms"] == 6000
    # 旧兼容汇总保持原结构
    legacy = summarize_cancellations([parent, c1])
    assert set(legacy) == {"total", "by_reason", "by_trigger"}
    assert legacy["by_reason"] == {"user_stop": 1, "timeout": 1}


def test_run_trace_claim_terminal_rules() -> None:
    """首个非泛化控制事件胜出，unknown 清理不覆盖，冲突计数。"""
    trace = RunTrace(run_id="run-x", branch_id="b")
    assert trace.claim_terminal("unknown", "system") == ("unknown", "system")
    assert trace.claim_terminal("timeout", "timeout") == ("timeout", "timeout")
    assert trace.claim_terminal("unknown", "unknown") == ("timeout", "timeout")
    assert trace.claim_terminal("timeout", "timeout") == ("timeout", "timeout")
    assert trace.terminal == ("timeout", "timeout")
    assert normalize_cancel_reason("SOMETHING_WEIRD") == "unknown"


def test_evaluate_claim_check_states() -> None:
    """宣称核对状态映射：通过=confirmed、失败=false_positive、未验证=insufficient。"""
    payload = evaluate_claim_check("全部测试通过", turn_id="t1", saw_edit=False, reports=[])
    assert payload is not None and payload["state"] == "insufficient"
    assert payload["reason"] == "pass_claim_without_verify"
    ok = evaluate_claim_check(
        "全部测试通过",
        turn_id="t1",
        saw_edit=True,
        reports=[{"report_id": "r1", "status": "passed", "tool": "pytest", "scope": "full"}],
    )
    assert ok is not None and ok["state"] == "confirmed" and ok["report_refs"] == ["r1"]
    bad = evaluate_claim_check(
        "全部测试通过",
        turn_id="t1",
        saw_edit=True,
        reports=[{"report_id": "r2", "status": "failed"}],
    )
    assert bad is not None and bad["state"] == "false_positive"
    assert bad["reason"] == "verify_failed"
    # 纯问答的完成宣称不纳入检查
    assert evaluate_claim_check("已完成说明", turn_id="t1", saw_edit=False, reports=[]) is None
    assert json.dumps(ok, ensure_ascii=False)
