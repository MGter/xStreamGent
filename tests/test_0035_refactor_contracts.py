"""0035 PR1–PR6 核心职责拆分与装配收口契约测试。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from xsgent.agent.branch.engine import BranchEngine
from xsgent.agent.branch.models import (
    SIGNAL_INVALID,
    VALID_REVIEW_REASON_CLASSES,
    AcceptanceItem,
    BranchControlError,
    ReviewItemVerdict,
)
from xsgent.agent.branch.review_facts import validate_review_submission
from xsgent.agent.goal import (
    GoalProgressState,
    evaluate_goal_progress_guard,
    goal_round_fingerprint,
)
from xsgent.agent.loop import Agent
from xsgent.agent.runtime_config import (
    AgentCallbacks,
    AgentDependencies,
    AgentOptions,
    BranchEngineLimits,
    BranchOptions,
    BranchReviewPolicy,
    BranchRuntimeBindings,
    ContextOptions,
    TurnLimits,
)
from xsgent.agent.tools import ToolRegistry
from xsgent.app.audit.multi_audit import build_multi_agent_roi
from xsgent.config import _parse_branch_settings
from xsgent.web.routes.sessions import SessionRouteBindings, make_session_route_handlers


class _DummyClient:
    async def stream_chat(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


def test_pr1_agent_and_branch_engine_from_runtime_equivalence(tmp_path: Path) -> None:
    """PR1：Agent.from_runtime 与 BranchEngine.from_runtime 构造结果与旧 __init__ 等价。"""
    registry = ToolRegistry(tmp_path)
    client = _DummyClient()
    agent_rt = Agent.from_runtime(
        options=AgentOptions(
            model="gpt-5",
            limits=TurnLimits(max_turns=12, goal_max_rounds=5),
            context=ContextOptions(max_context_tokens=64_000, auto_compact=False),
            branch=BranchOptions(max_active_branches=3, max_branch_depth=2),
        ),
        deps=AgentDependencies(llm=client, registry=registry),  # type: ignore[arg-type]
        callbacks=AgentCallbacks(),
    )
    assert agent_rt._model == "gpt-5"
    assert agent_rt._max_turns == 12
    assert agent_rt._max_context_tokens == 64_000
    assert agent_rt._max_active_branches == 3

    async def _noop_runner(*args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    engine = BranchEngine.from_runtime(
        bindings=BranchRuntimeBindings(
            parent_session_id="sess-pr1",
            snapshot_dir=tmp_path / "branches",
            root=tmp_path,
            runner=_noop_runner,
        ),
        limits=BranchEngineLimits(max_active_branches=4, max_idle_branches=2, max_review_rounds=3),
        review_policy=BranchReviewPolicy(require_review_items=True),
    )
    assert engine.parent_session_id == "sess-pr1"
    assert engine.max_active_branches == 4
    assert engine.require_review_items is True


def test_pr2_build_multi_agent_roi_preserves_schema_and_nulls() -> None:
    """PR2：build_multi_agent_roi 保持字段名、精度与空值 null 语义一致。"""
    empty = build_multi_agent_roi(
        subagent_sessions=0,
        subagent_total=0,
        subagent_completed=0,
        subagent_failed=0,
        subagent_timeout=0,
        subagent_cancelled=0,
        subagent_tokens_total=0,
        subagent_failure_codes=Counter(),
        parent_reread_files_total=0,
        parent_reread_rates=[],
        sibling_overlap_files_total=0,
        swarm_sessions=0,
        swarm_tasks=0,
        swarm_tokens=0,
        swarm_costs_by_cur={},
        swarm_task_durs=[],
        swarm_approvals=0,
        swarm_rejections=0,
        wt_used=0,
        wt_merged=0,
        wt_empty=0,
        wt_conflict=0,
        wt_abandoned=0,
        wt_oos=0,
        bm_signals=0,
        bm_router_calls=0,
        bm_router_tokens=0,
        bm_router_lats=[],
        bm_delivered=0,
        bm_injected=0,
        bm_stale=0,
        bm_pruned=0,
        bm_review_ok=0,
        bm_review_rej=0,
    )
    assert empty["parent_reread_rate_avg"] is None
    assert empty["swarm"]["avg_task_duration_ms"] is None
    assert empty["worktree_outcomes"]["merge_rate"] is None
    assert empty["branch_metrics"]["router_avg_latency_ms"] is None

    populated = build_multi_agent_roi(
        subagent_sessions=2,
        subagent_total=3,
        subagent_completed=2,
        subagent_failed=1,
        subagent_timeout=0,
        subagent_cancelled=0,
        subagent_tokens_total=1500,
        subagent_failure_codes=Counter({"TIMEOUT": 1, "ERR": 3}),
        parent_reread_files_total=4,
        parent_reread_rates=[0.25, 0.5],
        sibling_overlap_files_total=1,
        swarm_sessions=1,
        swarm_tasks=2,
        swarm_tokens=800,
        swarm_costs_by_cur={"USD": 0.12345678},
        swarm_task_durs=[100.0, 200.0],
        swarm_approvals=1,
        swarm_rejections=1,
        wt_used=4,
        wt_merged=3,
        wt_empty=1,
        wt_conflict=0,
        wt_abandoned=0,
        wt_oos=0,
        bm_signals=5,
        bm_router_calls=2,
        bm_router_tokens=300,
        bm_router_lats=[50.0, 70.0],
        bm_delivered=4,
        bm_injected=3,
        bm_stale=1,
        bm_pruned=0,
        bm_review_ok=2,
        bm_review_rej=1,
    )
    assert populated["parent_reread_rate_avg"] == 0.375
    assert populated["worktree_outcomes"]["merge_rate"] == 0.75
    assert populated["swarm"]["costs_by_currency"] == {"USD": 0.123457}
    assert populated["branch_metrics"]["router_avg_latency_ms"] == 60
    assert populated["subagent_failure_codes"][0] == {
        "failure_code": "ERR",
        "count": 3,
        "share": 0.75,
    }


def test_pr3_parse_branch_settings_precedence_and_legacy_fallback() -> None:
    """PR3：新 branch_* 键优先于旧 subagent_* 键，未设置时平滑回退。"""
    fallback = _parse_branch_settings(
        env={"XSGENT_MAX_ACTIVE_SUBAGENTS": "5"},
        file_cfg={},
        max_active_subagents=5,
        max_subagent_depth=3,
        subagent_max_turns=20,
        subagent_timeout_seconds=120,
        subagent_model="gpt-5-mini",
        subagent_reasoning_effort="low",
        subagent_inherit_mcp=True,
    )
    assert fallback.max_active_branches == 5
    assert fallback.branch_max_turns == 20
    assert fallback.branch_model == "gpt-5-mini"
    assert fallback.branch_inherit_mcp is True

    override = _parse_branch_settings(
        env={"XSGENT_MAX_ACTIVE_BRANCHES": "8", "XSGENT_BRANCH_PRUNE_POLICY": "auto_stop"},
        file_cfg={},
        max_active_subagents=2,
        max_subagent_depth=1,
        subagent_max_turns=10,
        subagent_timeout_seconds=60,
        subagent_model=None,
        subagent_reasoning_effort=None,
        subagent_inherit_mcp=False,
    )
    assert override.max_active_branches == 8
    assert override.branch_prune_policy == "auto_stop"


def test_pr4_session_route_handlers_auth_and_csrf_isolation() -> None:
    """PR4：独立会话路由模块按最小绑定执行鉴权与同源校验。"""
    allowed_flag = [False]
    same_origin_flag = [True]

    async def _read_json(_req: Any) -> dict[str, Any]:
        return {"reason": "manual"}

    freeze_handler, unfreeze_handler = make_session_route_handlers(
        SessionRouteBindings(
            is_allowed=lambda _req: allowed_flag[0],
            same_origin=lambda _req: same_origin_flag[0],
            resolve_session_id=lambda sid: sid,
            read_json_body=_read_json,
        )
    )
    app = Starlette(
        routes=[
            Route("/api/sessions/{session_id}/freeze", freeze_handler, methods=["GET", "POST"]),
            Route("/api/sessions/{session_id}/unfreeze", unfreeze_handler, methods=["POST"]),
        ]
    )
    client = TestClient(app)

    # 未登录 -> 401
    assert client.get("/api/sessions/s1/freeze").status_code == 401
    assert client.post("/api/sessions/s1/unfreeze").status_code == 401

    # 已登录但跨站 POST -> 403
    allowed_flag[0] = True
    same_origin_flag[0] = False
    assert client.post("/api/sessions/s1/freeze").status_code == 403

    # 同源冻结/解冻 -> 200
    same_origin_flag[0] = True
    resp_freeze = client.post("/api/sessions/s1/freeze")
    assert resp_freeze.status_code == 200
    assert resp_freeze.json()["frozen"] is True
    resp_unfreeze = client.post("/api/sessions/s1/unfreeze")
    assert resp_unfreeze.status_code == 200
    assert resp_unfreeze.json()["frozen"] is False


def test_pr5_validate_review_submission_pure_rules() -> None:
    """PR5：纯函数校验验收输入规则，不依赖 BranchEngine 实例。"""
    items = (AcceptanceItem(id="a1", statement="行为正确"),)

    with pytest.raises(BranchControlError) as exc_no_fb:
        validate_review_submission(
            approve=False,
            feedback="   ",
            reason_class="missing_item",
            items=None,
            acceptance_items=items,
            require_review_items=True,
            valid_reason_classes=VALID_REVIEW_REASON_CLASSES,
        )
    assert exc_no_fb.value.code == SIGNAL_INVALID

    with pytest.raises(BranchControlError) as exc_trivial:
        validate_review_submission(
            approve=True,
            feedback="",
            reason_class=None,
            items=[ReviewItemVerdict(id="a1", verdict="pass", evidence="lgtm!")],
            acceptance_items=items,
            require_review_items=True,
            valid_reason_classes=VALID_REVIEW_REASON_CLASSES,
        )
    assert exc_trivial.value.code == SIGNAL_INVALID

    valid = validate_review_submission(
        approve=True,
        feedback="",
        reason_class=None,
        items=[ReviewItemVerdict(id="a1", verdict="pass", evidence="pytest test_a.py passed")],
        acceptance_items=items,
        require_review_items=True,
        valid_reason_classes=VALID_REVIEW_REASON_CLASSES,
    )
    assert len(valid) == 1 and valid[0].id == "a1"


def test_pr6_goal_progress_guard_pure_state_machine() -> None:
    """PR6：跨轮无进展熔断纯函数在重复只读轮触发，在编辑或切换目标时重置。"""
    msgs = [
        {
            "role": "assistant",
            "tool_calls": [{"function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}],
        },
        {"role": "tool", "content": "print(1)"},
    ]
    fp = goal_round_fingerprint(msgs)
    assert len(fp) == 24

    s0 = GoalProgressState()
    s1, hit1 = evaluate_goal_progress_guard(
        s0,
        goal_id="g1",
        did_edit_round=False,
        new_verify_reports=False,
        round_messages=msgs,
        limit=2,
    )
    assert not hit1 and s1.no_progress_streak == 1

    s2, hit2 = evaluate_goal_progress_guard(
        s1,
        goal_id="g1",
        did_edit_round=False,
        new_verify_reports=False,
        round_messages=msgs,
        limit=2,
    )
    assert hit2 and s2.no_progress_streak == 2

    # 编辑后重置
    s3, hit3 = evaluate_goal_progress_guard(
        s2,
        goal_id="g1",
        did_edit_round=True,
        new_verify_reports=False,
        round_messages=msgs,
        limit=2,
    )
    assert not hit3 and s3.no_progress_streak == 0
