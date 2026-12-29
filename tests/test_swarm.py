"""/swarm 预设与统一分支引擎 DAG/验收/只读契约测试（取代旧 TaskBoard/SwarmRuntime 测试）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from _runtime_factories import make_agent, make_branch_engine

from xsgent.agent.branch import (
    BRANCH_DEPENDENCY_INVALID,
    BRANCH_NAME_CONFLICT,
    BranchControlError,
    BranchEngine,
    BranchSpec,
    BranchTurnResult,
    parse_swarm_preset,
)
from xsgent.agent.branch.schemas import BranchSpawnArgs
from xsgent.agent.tools import build_default_registry


def test_parse_swarm_preset() -> None:
    assert parse_swarm_preset("-n 5 重构 parser") == ("重构 parser", 5, None, "fork")
    assert parse_swarm_preset("修 bug") == ("修 bug", 3, None, "fork")
    assert parse_swarm_preset("-n 99 x")[1] == 8
    assert parse_swarm_preset("--budget 5000 --context summary 排查") == (
        "排查",
        3,
        5000,
        "summary",
    )
    assert parse_swarm_preset("-n 2 --budget 1200 --context clean 目标") == (
        "目标",
        2,
        1200,
        "clean",
    )


async def test_dag_depends_on_handoff_and_failure_cascade(tmp_path: Path) -> None:
    prompts: dict[str, str] = {}

    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del seed_messages
        prompts[handle.snapshot.branch_id] = prompt
        await asyncio.sleep(0.01)
        if handle.snapshot.branch_id == "bad-dep":
            return BranchTurnResult(status="failed", error="boom")
        return BranchTurnResult(status="completed", answer=f"ok:{handle.snapshot.branch_id}")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path / "sess" / "branches",
        runner=runner,
        max_active_branches=2,
    )
    try:
        await engine.spawn(BranchSpec(name="parse", description="parse", prompt="p1", wait=False))
        await engine.spawn(
            BranchSpec(
                name="tests",
                description="tests",
                prompt="p2",
                depends_on=("parse",),
                wait=False,
            )
        )
        assert engine.resolve("tests").snapshot.state in ("queued", "running")
        await engine.wait(["tests"], until="done", timeout_seconds=5)
        assert engine.resolve("tests").snapshot.state == "completed"
        assert "ok:parse" in prompts["tests"]

        await engine.spawn(
            BranchSpec(name="bad-dep", description="fail", prompt="p", wait=False)
        )
        await engine.spawn(
            BranchSpec(
                name="downstream",
                description="blocked",
                prompt="p",
                depends_on=("bad-dep",),
                wait=False,
            )
        )
        await engine.wait(["downstream"], until="done", timeout_seconds=5)
        assert engine.resolve("downstream").snapshot.state == "blocked"
        inbox = engine.drain_trunk_inbox()
        assert any(env.kind == "branch_escalation" for env in inbox)
    finally:
        await engine.aclose()


async def test_branch_name_validation_and_duplicate_conflict(tmp_path: Path) -> None:
    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, seed_messages
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path / "sess" / "branches",
        runner=runner,
        max_active_branches=2,
    )
    try:
        with pytest.raises(ValueError):
            BranchSpawnArgs.model_validate({"name": "Bad Name", "description": "d", "prompt": "p"})
        with pytest.raises(BranchControlError) as bad_dep:
            await engine.spawn(
                BranchSpec(
                    name="orphan",
                    description="d",
                    prompt="p",
                    depends_on=("does-not-exist",),
                    wait=False,
                )
            )
        assert bad_dep.value.code == BRANCH_DEPENDENCY_INVALID

        await engine.spawn(
            BranchSpec(name="dup-a", description="d", prompt="p", keep_alive=True, wait=True)
        )
        with pytest.raises(BranchControlError) as conflict:
            await engine.spawn(BranchSpec(name="dup-a", description="d", prompt="p", wait=False))
        assert conflict.value.code == BRANCH_NAME_CONFLICT
    finally:
        await engine.aclose()


async def test_verify_loop_reject_resumes_and_approves(tmp_path: Path) -> None:
    worker_runs = 0
    verifier_runs = 0
    engine_ref: list[BranchEngine] = []

    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        nonlocal worker_runs, verifier_runs
        del prompt, seed_messages
        eng = engine_ref[0]
        if handle.snapshot.role == "verifier":
            verifier_runs += 1
            target_id = handle.reviewer_of
            assert target_id is not None
            if verifier_runs == 1:
                eng.submit_review(
                    target_id, approve=False, feedback="缺测试", reviewer=handle.snapshot.branch_id
                )
                return BranchTurnResult(status="completed", answer="已退回")
            eng.submit_review(
                target_id, approve=True, feedback="通过", reviewer=handle.snapshot.branch_id
            )
            return BranchTurnResult(status="completed", answer="已通过")
        worker_runs += 1
        return BranchTurnResult(status="completed", answer=f"attempt-{worker_runs}")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path / "sess" / "branches",
        runner=runner,
        max_active_branches=2,
        max_review_rounds=3,
    )
    engine_ref.append(engine)
    try:
        await engine.spawn(
            BranchSpec(
                name="impl",
                description="实现",
                prompt="do",
                acceptance="实现并通过测试",
                verify=True,
                wait=False,
            )
        )
        await engine.wait(["impl"], until="done", timeout_seconds=5)
        snap = engine.resolve("impl").snapshot
        assert snap.state == "completed"
        assert worker_runs == 2
        assert verifier_runs == 2
        assert snap.review_rounds == 1
    finally:
        await engine.aclose()


async def test_facts_ledger_dedup_and_summary_truncation(tmp_path: Path) -> None:
    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del handle, prompt, seed_messages
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(
        parent_session_id="root",
        snapshot_dir=tmp_path / "sess" / "branches",
        runner=runner,
    )
    try:
        engine.emit_signal(
            source_branch="trunk",
            kind="fact",
            summary="old value",
            source="a.log",
            fact_key="net.drop",
            route="none",
        )
        engine.emit_signal(
            source_branch="trunk",
            kind="fact",
            summary="new value",
            source="b.log",
            fact_key="net.drop",
            route="none",
        )
        facts = engine.read_facts(facts_only=True)
        values = [f["value"] for f in facts["facts"]]
        assert "new value" in values
        assert "old value" not in values
        assert facts["facts"][0]["revision"] == 2
    finally:
        await engine.aclose()


async def test_agent_read_only_blocks_worktree_branch_and_apply(tmp_path: Path) -> None:
    import json

    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.permissions import PermissionState
    from xsgent.agent.session import Session
    from xsgent.llm import ToolCall

    session = Session(
        id="ro-sess",
        created_at="now",
        cwd=str(tmp_path),
        permission=PermissionState.from_preset("read-only"),
    )
    agent = make_agent(
        llm=object(),  # type: ignore[arg-type]
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
    )
    try:
        err = await agent._run_branch_tool(
            ToolCall(
                "c1",
                "branch_spawn",
                json.dumps({"description": "w", "prompt": "p", "isolation": "worktree"}),
            ),
            session,
        )
        assert "只读模式" in err
        err_apply = await agent._run_worktree_tool(
            ToolCall(
                "c2",
                "worktree_apply",
                json.dumps({"worktree_id": "w1", "check_only": False}),
            ),
            session,
        )
        assert "只读模式" in err_apply
    finally:
        await agent.aclose()
