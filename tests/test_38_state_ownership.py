"""State ownership guards: request facts, per-round repeat state and branch phase authority."""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, cast

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import BranchEngine, BranchHandle, BranchSpec, BranchTurnResult
from xsgent.agent.kernel.round_state import RoundTransaction
from xsgent.agent.loop import Agent
from xsgent.agent.runtime_config import AgentCallbacks, AgentDependencies
from xsgent.agent.session import SessionStore
from xsgent.agent.stats import SessionStats
from xsgent.agent.tools import build_default_registry
from xsgent.llm import LLM, AssistantTurn, TokenUsage, ToolCall, TurnComplete
from xsgent.status import StatusPhase


def test_round_transactions_do_not_share_repeat_guard() -> None:
    first, second = RoundTransaction(), RoundTransaction()
    call = ToolCall("a", "read_file", '{"path":"one"}')
    assert first.repeats.observe(call) == 1
    assert first.repeats.observe(call) == 2
    assert second.repeats.observe(call) == 1


def test_prompt_stats_are_single_source_of_changed_sections() -> None:
    stats = SessionStats()
    assert stats.record_prompt("base\n\n# Rules\nv1", []) == (None, [])
    note, changed = stats.record_prompt("base\n\n# Rules\nv2", [])
    assert note and changed == ["Rules"]
    note, changed = stats.record_prompt("base", [])
    assert note and "（末尾段被移除）" in changed


class _Model:
    model_name = "before"

    async def stream_turn(self, *_args: Any, **_kwargs: Any):
        yield TurnComplete(
            AssistantTurn("done"),
            usage=TokenUsage(prompt_tokens=5, completion_tokens=2, total_tokens=7),
        )


async def test_settlement_records_request_model_even_if_callback_switches_model(tmp_path: Path):
    """A UI callback cannot relabel an already completed model call."""
    model = _Model()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=cast(LLM, model), registry=build_default_registry(tmp_path),
            approval_service=ApprovalService(session),
        ),
        callbacks=AgentCallbacks(on_step_usage=lambda *_: setattr(model, "model_name", "after")),
    )
    try:
        assert await agent.run(session, "question") == "done"
        reloaded = store.load(session.id)
        assert reloaded.usage.total_tokens == 7
        assert reloaded.usage_history[-1].model == "before"
        events = store.read_events(session.id)
        calls = [e for e in events if e["type"] == "llm/call"]
        assert calls[-1]["model"] == "before"
    finally:
        await agent.aclose()


async def test_branch_engine_ignores_stale_phase_and_usage(tmp_path: Path) -> None:
    async def runner(handle: BranchHandle, _prompt: str, _messages: list[dict[str, Any]]):
        run_id = handle.current_run_id
        assert not engine.record_phase(handle, "previous-run", StatusPhase.AWAITING_APPROVAL, "")
        assert handle.snapshot.state == "running"
        assert not engine.record_run_model(handle, "previous-run", "stale-model")
        assert engine.record_run_model(handle, run_id, "resolved-model")
        assert handle.snapshot.model == "resolved-model"
        assert engine.record_run_model(handle, run_id, "next-model")
        assert handle.snapshot.model == "resolved-model"
        assert engine.record_phase(handle, run_id, StatusPhase.AWAITING_APPROVAL, "approve")
        assert handle.snapshot.state == "awaiting_approval"
        assert engine.record_phase(handle, run_id, StatusPhase.THINKING, "")
        assert handle.snapshot.state == "running"
        assert not engine.record_worktree_state(handle, "previous-run", "broken")
        assert engine.record_worktree_state(handle, run_id, "active")
        assert not engine.record_usage(handle, {"total_tokens": 999}, run_id="previous-run")
        assert engine.record_usage(handle, {"total_tokens": 8}, run_id=run_id)
        return BranchTurnResult(status="completed", answer="done", usage={"total_tokens": 8})

    from xsgent.agent.runtime_config import BranchRuntimeBindings

    bindings = BranchRuntimeBindings(runner=runner, snapshot_dir=tmp_path / "branches")
    engine = BranchEngine.from_runtime(bindings=bindings)
    try:
        await engine.spawn(BranchSpec(name="worker", description="test", prompt="work", wait=True))
        handle = engine.resolve("worker")
        assert handle.snapshot.state == "completed"
        assert not engine.record_phase(
            handle, handle.current_run_id, StatusPhase.AWAITING_APPROVAL, "late"
        )
        assert not engine.record_usage(
            handle, {"total_tokens": 999}, run_id=handle.current_run_id
        )
        assert not engine.record_run_model(handle, handle.current_run_id, "late-model")
        assert handle.snapshot.model == "resolved-model"
        assert handle.snapshot.state == "completed"
        assert handle.snapshot.usage["total_tokens"] == 8
        assert handle.snapshot.worktree_state == "active"
        old_run_id = handle.current_run_id
    finally:
        await engine.aclose()

    restored = BranchEngine.from_runtime(bindings=bindings)
    try:
        assert restored.restore_state()
        recovered = restored.resolve("worker")
        assert recovered.snapshot.state == "completed"
        assert recovered.snapshot.usage["total_tokens"] == 8
        assert not restored.record_phase(handle, old_run_id, StatusPhase.AWAITING_APPROVAL, "late")
        assert not restored.reconcile_usage(handle, old_run_id, {"total_tokens": 1000})
        assert recovered.snapshot.usage["total_tokens"] == 8
    finally:
        await restored.aclose()


def test_settlement_phases_do_not_reach_into_agent_private_state() -> None:
    path = Path(__file__).resolve().parents[1] / "src/xsgent/agent/round_phases.py"
    nodes = ast.parse(path.read_text(encoding="utf-8"))
    names = {"record_round_usage_and_budget", "handle_no_tool_turn", "handle_truncated_tool_calls"}
    for node in nodes.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            assert not any(arg.arg == "agent" for arg in node.args.args + node.args.kwonlyargs)
            assert not any(
                isinstance(n, ast.Name) and n.id == "agent" for n in ast.walk(node)
            )


def test_branch_turn_phases_cannot_write_engine_snapshot_fields() -> None:
    path = Path(__file__).resolve().parents[1] / "src/xsgent/agent/branch_turn_phases.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    aliases = {"snap"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Store):
            continue
        target = node.value
        is_snapshot = (
            isinstance(target, ast.Name) and target.id in aliases
        ) or (
            isinstance(target, ast.Attribute) and target.attr == "snapshot"
        )
        assert not is_snapshot, f"direct snapshot write: {node.attr} at line {node.lineno}"
