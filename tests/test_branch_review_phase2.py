"""设计 0028 §7.1：acceptance_items / branch_review items 一致性与收敛闭环测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _runtime_factories import make_branch_engine
from pydantic import ValidationError

from xsgent.agent.branch import (
    SIGNAL_INVALID,
    AcceptanceItem,
    BranchControlError,
    BranchEngine,
    BranchHandle,
    BranchReviewArgs,
    BranchSpawnArgs,
    BranchSpec,
    BranchTurnResult,
    ReviewItemVerdict,
)
from xsgent.agent.branch.schemas import AcceptanceItemInput, ReviewItemVerdictInput


def _engine(tmp_path: Path, **kwargs: Any) -> BranchEngine:
    kwargs.setdefault("parent_session_id", "root-p2")
    kwargs.setdefault("snapshot_dir", tmp_path / "branches")
    return make_branch_engine(**kwargs)


def _register_target(
    engine: BranchEngine,
    *,
    items: tuple[AcceptanceItem, ...],
    branch_id: str = "t",
) -> BranchHandle:
    return engine._register_handle(
        branch_id=branch_id,
        spec=BranchSpec(
            name=branch_id,
            description="d",
            prompt="p",
            verify=True,
            acceptance="",
            acceptance_items=items,
        ),
        context_mode="clean",
        initial_state="awaiting_review",
        slot_held=False,
    )


def test_acceptance_items_schema_validation() -> None:
    """BranchSpawnArgs 校验条目 id 格式、唯一性、上限，并允许只用条目满足 verify。"""
    args = BranchSpawnArgs(
        description="d",
        prompt="p",
        verify=True,
        acceptance_items=[
            AcceptanceItemInput(id="a1", statement="行为正确"),
            AcceptanceItemInput(id="ng1", statement="不改公共接口", kind="non_goal"),
        ],
    )
    assert args.acceptance_items is not None
    assert [item.id for item in args.acceptance_items] == ["a1", "ng1"]
    assert args.acceptance_items[1].kind == "non_goal"

    with pytest.raises(ValidationError):
        BranchSpawnArgs(
            description="d",
            prompt="p",
            acceptance_items=[
                AcceptanceItemInput(id="a1", statement="x"),
                AcceptanceItemInput(id="a1", statement="y"),
            ],
        )
    with pytest.raises(ValidationError):
        BranchSpawnArgs(
            description="d",
            prompt="p",
            acceptance_items=[AcceptanceItemInput(id="Bad Id", statement="x")],
        )
    with pytest.raises(ValidationError):
        BranchSpawnArgs(description="d", prompt="p", verify=True)
    with pytest.raises(ValidationError):
        BranchSpawnArgs(
            description="d",
            prompt="p",
            acceptance_items=[AcceptanceItemInput(id=f"a{i}", statement="x") for i in range(9)],
        )


def test_branch_review_items_schema_validation() -> None:
    """BranchReviewArgs 拒绝重复 id、approve=true 伴随机非 pass 条目。"""
    ok = BranchReviewArgs(
        branch_id="t",
        approve=True,
        items=[
            ReviewItemVerdictInput(id="a1", verdict="pass", evidence="diff"),
            ReviewItemVerdictInput(id="ng1", verdict="pass"),
        ],
    )
    assert len(ok.items or []) == 2
    reject = BranchReviewArgs(
        branch_id="t",
        approve=False,
        feedback="缺少边界",
        items=[ReviewItemVerdictInput(id="a1", verdict="fail")],
    )
    assert reject.items is not None
    with pytest.raises(ValidationError):
        BranchReviewArgs(
            branch_id="t",
            approve=True,
            items=[ReviewItemVerdictInput(id="a1", verdict="fail")],
        )
    with pytest.raises(ValidationError):
        BranchReviewArgs(
            branch_id="t",
            approve=False,
            feedback="x",
            items=[
                ReviewItemVerdictInput(id="a1", verdict="fail"),
                ReviewItemVerdictInput(id="a1", verdict="pass"),
            ],
        )


def test_spec_from_args_maps_acceptance_items(tmp_path: Path) -> None:
    """spec_from_args 把验收条目规范化为 AcceptanceItem，且 verify 只要求条目即可。"""
    engine = _engine(tmp_path)
    args = BranchSpawnArgs(
        name="impl",
        description="d",
        prompt="p",
        verify=True,
        acceptance_items=[AcceptanceItemInput(id="a1", statement="行为正确")],
    )
    spec = engine.spec_from_args(args)
    assert spec.acceptance_items == (AcceptanceItem(id="a1", statement="行为正确"),)

    bad = BranchSpawnArgs.model_construct(
        name="v-bad", description="d", prompt="p", verify=True, acceptance="", acceptance_items=None
    )
    with pytest.raises(BranchControlError) as exc_info:
        engine.spec_from_args(bad)
    assert exc_info.value.code == SIGNAL_INVALID


async def test_submit_review_items_consistency(tmp_path: Path) -> None:
    """submit_review 严格校验条目 id 覆盖与结论一致性，并记录 diff 行数与失败条目数。"""
    events: list[tuple[str, dict[str, Any]]] = []
    engine = _engine(tmp_path, on_event=lambda t, p: events.append((t, dict(p))))
    try:
        items = (
            AcceptanceItem(id="a1", statement="行为正确"),
            AcceptanceItem(id="ng1", statement="不改接口", kind="non_goal"),
        )
        target = _register_target(engine, items=items)
        target.review_facts = {"diff_lines_total": 42}

        with pytest.raises(BranchControlError) as unknown:
            engine.submit_review(
                "t", approve=True, items=[ReviewItemVerdict(id="zz", verdict="pass")]
            )
        assert unknown.value.code == SIGNAL_INVALID

        with pytest.raises(BranchControlError) as missing:
            engine.submit_review(
                "t",
                approve=True,
                items=[
                    ReviewItemVerdict(id="a1", verdict="pass", evidence="pytest passed on src/a.py")
                ],
            )
        assert missing.value.code == SIGNAL_INVALID

        with pytest.raises(BranchControlError) as bad_approve:
            engine.submit_review(
                "t",
                approve=True,
                items=[
                    ReviewItemVerdict(id="a1", verdict="pass"),
                    ReviewItemVerdict(id="ng1", verdict="unverifiable"),
                ],
            )
        assert bad_approve.value.code == SIGNAL_INVALID

        result = engine.submit_review(
            "t",
            approve=True,
            items=[
                ReviewItemVerdict(id="a1", verdict="pass", evidence="diff 显示行为正确"),
                ReviewItemVerdict(id="ng1", verdict="pass", evidence="无接口改动"),
            ],
            reviewer="verify-t-r1",
        )
        assert result["failed_item_count"] == 0
        assert result["diff_lines_total"] == 42
        reviewed = [p for t, p in events if t == "branch/reviewed"]
        assert reviewed and reviewed[-1]["items"][0]["id"] == "a1"
        assert reviewed[-1]["diff_lines_total"] == 42

        rejected = engine.submit_review(
            "t",
            approve=False,
            feedback="ng1 未满足",
            reason_class="scope_creep",
            items=[
                ReviewItemVerdict(id="a1", verdict="pass"),
                ReviewItemVerdict(id="ng1", verdict="fail", evidence="改动了公共签名"),
            ],
            reviewer="verify-t-r1",
        )
        assert rejected["failed_item_count"] == 1
    finally:
        await engine.aclose()


async def test_submit_review_requires_items_according_to_config(tmp_path: Path) -> None:
    """未定义 acceptance_items 的分支拒绝 items；require_review_items 决定是否强制逐条举证。"""
    items = (AcceptanceItem(id="a1", statement="行为正确"),)
    engine_off = _engine(tmp_path / "off", require_review_items=False)
    try:
        _register_target(engine_off, items=items)
        # 默认关闭：允许不传 items
        assert engine_off.submit_review("t", approve=True)["items"] == []
    finally:
        await engine_off.aclose()

    engine_on = _engine(tmp_path / "on", require_review_items=True)
    try:
        _register_target(engine_on, items=items)
        with pytest.raises(BranchControlError) as exc_info:
            engine_on.submit_review("t", approve=True)
        assert exc_info.value.code == SIGNAL_INVALID
        ok = engine_on.submit_review(
            "t",
            approve=True,
            items=[
                ReviewItemVerdict(id="a1", verdict="pass", evidence="pytest passed on src/a.py")
            ],
        )
        assert ok["failed_item_count"] == 0
    finally:
        await engine_on.aclose()

    plain = _engine(tmp_path / "plain")
    try:
        _register_target(plain, items=())
        with pytest.raises(BranchControlError) as no_items:
            plain.submit_review(
                "t", approve=True, items=[ReviewItemVerdict(id="a1", verdict="pass")]
            )
        assert no_items.value.code == SIGNAL_INVALID
    finally:
        await plain.aclose()


async def test_restore_state_preserves_acceptance_items(tmp_path: Path) -> None:
    """跨回合恢复后 branch handle 仍保留 acceptance_items。"""
    snap_dir = tmp_path / "branches"
    items = (AcceptanceItem(id="a1", statement="行为正确"),)
    engine = _engine(tmp_path, snapshot_dir=snap_dir)
    try:
        _register_target(engine, items=items)
        engine.save_state()
    finally:
        await engine.aclose()

    restored = _engine(tmp_path, snapshot_dir=snap_dir)
    try:
        assert restored.restore_state() is True
        assert restored.resolve("t").acceptance_items == items
    finally:
        await restored.aclose()


async def test_verifier_items_and_convergence_loop(tmp_path: Path) -> None:
    """连续两轮同因退回触发收敛提示与 guard_candidate，第三轮通过。"""
    events: list[tuple[str, dict[str, Any]]] = []
    graph_events: list[dict[str, Any]] = []
    holder: list[BranchEngine] = []
    verifier_runs = 0
    worker_prompts: list[str] = []
    items = (
        AcceptanceItem(id="a1", statement="行为正确"),
        AcceptanceItem(id="ng1", statement="不改接口", kind="non_goal"),
    )

    async def runner(
        handle: BranchHandle, prompt: str, initial_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        nonlocal verifier_runs
        del initial_messages
        engine = holder[0]
        if handle.reviewer_of is None:
            worker_prompts.append(prompt)
            return BranchTurnResult(status="completed", answer="实现完成")
        verifier_runs += 1
        vid = handle.snapshot.branch_id
        if verifier_runs < 3:
            engine.submit_review(
                handle.reviewer_of,
                approve=False,
                feedback="a1 未满足",
                reviewer=vid,
                reason_class="missing_item",
                items=[
                    ReviewItemVerdict(id="a1", verdict="fail", evidence="缺失"),
                    ReviewItemVerdict(id="ng1", verdict="pass", evidence="无改动"),
                ],
            )
            return BranchTurnResult(status="completed", answer="退回")
        engine.submit_review(
            handle.reviewer_of,
            approve=True,
            feedback="逐条通过",
            reviewer=vid,
            items=[
                ReviewItemVerdict(id="a1", verdict="pass", evidence="diff"),
                ReviewItemVerdict(id="ng1", verdict="pass", evidence="diff"),
            ],
        )
        return BranchTurnResult(status="completed", answer="通过")

    def on_event(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, dict(payload)))
        if kind.startswith("branch/"):
            graph_events.append({"kind": kind, **payload})

    engine = _engine(
        tmp_path,
        runner=runner,
        max_active_branches=1,
        max_review_rounds=3,
        on_event=on_event,
    )
    holder.append(engine)
    try:
        await engine.spawn(
            BranchSpec(
                name="impl",
                description="实现",
                prompt="do",
                verify=True,
                acceptance_items=items,
                wait=True,
            )
        )
        snap = engine.resolve("impl").snapshot
        assert snap.state == "completed"
        assert snap.review_rounds == 2
        assert len(snap.review_history) == 3
        assert snap.review_history[0]["items"][0]["id"] == "a1"
        assert snap.review_history[0]["failed_item_count"] == 1
    finally:
        await engine.aclose()

    convergence = [e for e in events if e[0] == "branch/review_convergence"]
    assert convergence and convergence[0][1]["trigger"] == "same_reason_repeat"
    candidates = [e for e in events if e[0] == "harness/guard_candidate"]
    assert candidates
    assert candidates[0][1]["type"] == "harness/guard_candidate"
    assert candidates[0][1]["source"] == "verifier"
    assert candidates[0][1]["reason"] == "missing_item"
    assert any("收敛提示" in prompt for prompt in worker_prompts)
    assert any(e["kind"] == "branch/review_convergence" for e in graph_events)
