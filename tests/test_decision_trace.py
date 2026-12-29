"""从根会话日志回放真实判断，检查配对及短路。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_branch_engine
from test_auto_review import _FakeLLM, _NextRecorder, _request, _runtime
from test_branch_router import _route_json, _RouterFakeLLM
from test_goal import JudgeLLM, _llm

from xsgent.agent.auto_review import AutoReviewHook
from xsgent.agent.branch import BranchSpec, SignalRouter
from xsgent.agent.goal import GoalEvaluationError, evaluate_goal
from xsgent.agent.session import Session, SessionStore
from xsgent.agent.tool_pipeline import ToolGateDecision
from xsgent.llm import TokenUsage


def _pairs(session: Session, kind: str, *statuses: str) -> list[dict[str, Any]]:
    assert session.store
    events = [e for e in session.store.read_events(session.id) if e["type"].startswith("decision/")]
    assert len(events) == 2 * len(statuses)
    assert "PRIVATE" not in str(events)
    assert len({e["decision_id"] for e in events}) == len(statuses)
    for start, end, status in zip(events[::2], events[1::2], statuses, strict=True):
        assert (start["type"], end["type"]) == ("decision/started", "decision/completed")
        assert start["kind"] == kind
        for key in ("decision_id", "kind", "parent", "model"):
            assert start[key] == end[key]
        assert end["status"] == status and end["summary"]
        assert end["returned"] is (status != "cancelled")
    return events[1::2]


async def test_review_separate_from_audit(tmp_path: Path) -> None:
    session = SessionStore(tmp_path).create(tmp_path)
    audits: list[dict[str, Any]] = []
    runtime = replace(
        _runtime(_FakeLLM(['{"verdict":"low","reason":"ok"}', "invalid"]), on_audit=audits.append),
        on_event=session.record_telemetry,
    )
    hook = AutoReviewHook(runtime)
    await hook(_request(read_only=True), _NextRecorder())
    await hook(_request(agent="child", arguments='{"cmd":"PRIVATE"}'), _NextRecorder())
    denied = await hook(_request(), _NextRecorder())
    assert denied.decision == ToolGateDecision.DENY
    assert [e["type"] for e in audits] == ["auto_review/decided"] * 2
    child, main = _pairs(session, "auto_review", "completed", "failed")
    assert child["parent"] == "child" and child["tool"] == "run_command"
    assert main["parent"] == "trunk"


async def test_goal_errors_and_cancellation(tmp_path: Path) -> None:
    session = SessionStore(tmp_path).create(tmp_path)
    session.set_goal("PRIVATE")
    assert session.goal
    judge = _llm(
        JudgeLLM(['{"verdict":"complete","reason":"ok"}', "invalid", RuntimeError("PRIVATE")])
    )
    await evaluate_goal(judge, session, session.goal)
    for _ in range(2):
        with pytest.raises(GoalEvaluationError):
            await evaluate_goal(judge, session, session.goal)
    with pytest.raises(asyncio.CancelledError):
        await evaluate_goal(cast(Any, _RouterFakeLLM(_cancel)), session, session.goal)
    _pairs(session, "goal_eval", "completed", "failed", "failed", "cancelled")


def _cancel(*args: Any) -> None:
    raise asyncio.CancelledError


async def test_router_budget_and_failure(tmp_path: Path) -> None:
    session = SessionStore(tmp_path).create(tmp_path)

    async def runner(*args: Any) -> Any:
        await asyncio.Event().wait()

    def respond(number: int, messages: Any) -> tuple[str, TokenUsage]:
        if number == 1:
            raise RuntimeError("PRIVATE")
        return _route_json(), TokenUsage(total_tokens=10)

    engine = make_branch_engine(
        snapshot_dir=tmp_path / "branches",
        runner=runner,
        token_budget=10,
        on_event=session.record_telemetry,
    )
    router = SignalRouter(engine=engine, llm=cast(Any, _RouterFakeLLM(respond)), debounce_ms=0)
    try:
        for name in ("a", "b"):
            await engine.spawn(BranchSpec(name=name, description=name, prompt="p", wait=False))
        for text in ("first", "second", "skipped"):
            engine.emit_signal("a", kind="evidence", summary=text, source="cmd", route="auto")
            await router.drain_pending()
        _pairs(session, "branch_router", "failed", "completed")
    finally:
        await engine.aclose()
