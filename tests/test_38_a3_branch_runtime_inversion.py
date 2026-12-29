"""0038 38-A3/38-A4b：BranchEngine 单一强类型构造器（已删除 23 参旧 __init__）。"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_branch_engine

from xsgent.agent.branch.engine import BranchEngine
from xsgent.agent.runtime_config import (
    BranchEngineLimits,
    BranchReviewPolicy,
    BranchRuntimeBindings,
)


def test_branch_engine_init_is_strictly_3_typed_runtime_params() -> None:
    """BranchEngine.__init__ 仅保留 3 个强类型运行时参数，旧 23 参扁平构造已被彻底移除。"""
    sig = inspect.signature(BranchEngine.__init__)
    params = [name for name in sig.parameters if name != "self"]
    assert params == ["limits", "review_policy", "bindings"]

    with pytest.raises(TypeError):
        cast(Any, BranchEngine)(max_active_branches=2)


def test_branch_engine_canonical_and_test_factory_equivalence(tmp_path: Path) -> None:
    events_a: list[tuple[str, dict[str, Any]]] = []
    events_b: list[tuple[str, dict[str, Any]]] = []
    notices_a: list[str] = []
    notices_b: list[str] = []

    def provider() -> list[dict[str, Any]]:
        return [{"role": "user", "content": "hi"}]

    def turn_provider() -> str:
        return "turn-1"

    canonical = BranchEngine.from_runtime(
        limits=BranchEngineLimits(
            max_active_branches=3,
            max_branch_depth=1,
            max_idle_branches=2,
            max_review_rounds=3,
            max_context_tokens=32_000,
            token_budget=0,
        ),
        review_policy=BranchReviewPolicy(
            branch_default_context="fork",
            mode_default_context=None,
            prune_policy="auto_stop",
            require_review_items=True,
        ),
        bindings=BranchRuntimeBindings(
            parent_session_id="p-1",
            trunk_goal="goal-1",
            trunk_messages_provider=provider,
            snapshot_dir=tmp_path / "snap",
            root=tmp_path,
            on_event=lambda name, payload: events_a.append((name, payload)),
            on_notice=notices_a.append,
            parent_turn_provider=turn_provider,
        ),
    )

    via_factory = make_branch_engine(
        parent_session_id="p-1",
        trunk_goal="goal-1",
        trunk_messages_provider=provider,
        snapshot_dir=tmp_path / "snap",
        max_active_branches=3,
        max_branch_depth=1,
        max_idle_branches=2,
        max_review_rounds=3,
        branch_default_context="fork",
        mode_default_context=None,
        max_context_tokens=32_000,
        token_budget=0,
        prune_policy="auto_stop",
        require_review_items=True,
        root=tmp_path,
        on_event=lambda name, payload: events_b.append((name, payload)),
        on_notice=notices_b.append,
        parent_turn_provider=turn_provider,
    )

    for attr in (
        "parent_session_id",
        "trunk_goal",
        "snapshot_dir",
        "max_active_branches",
        "max_branch_depth",
        "max_idle_branches",
        "max_review_rounds",
        "branch_default_context",
        "mode_default_context",
        "max_context_tokens",
        "token_budget",
        "prune_policy",
        "require_review_items",
        "budget_exceeded",
    ):
        assert getattr(canonical, attr) == getattr(via_factory, attr), f"mismatch on {attr}"

    assert canonical.token_budget is None
    assert canonical._root == via_factory._root == tmp_path
    assert canonical._trunk_messages_provider is via_factory._trunk_messages_provider is provider
    assert canonical._parent_turn_provider is via_factory._parent_turn_provider is turn_provider


def test_branch_engine_limits_validation_enforced() -> None:
    with pytest.raises(ValueError):
        BranchEngine.from_runtime(limits=BranchEngineLimits(max_active_branches=0))
    with pytest.raises(ValueError):
        BranchEngine.from_runtime(limits=BranchEngineLimits(max_branch_depth=-1))
    with pytest.raises(ValueError):
        BranchEngine.from_runtime(limits=BranchEngineLimits(max_idle_branches=0))
    with pytest.raises(ValueError):
        BranchEngine.from_runtime(limits=BranchEngineLimits(max_review_rounds=0))


def test_branch_engine_typed_constructor_preserves_explicit_values(tmp_path: Path) -> None:
    engine = BranchEngine(
        limits=BranchEngineLimits(
            max_active_branches=6,
            max_branch_depth=3,
            max_idle_branches=5,
            max_review_rounds=4,
            max_context_tokens=64_000,
            token_budget=120_000,
        ),
        review_policy=BranchReviewPolicy(
            branch_default_context="clean",
            mode_default_context="summary",
            prune_policy="auto_stop",
            require_review_items=False,
        ),
        bindings=BranchRuntimeBindings(
            parent_session_id="sess-canonical",
            trunk_goal="verify inversion",
            snapshot_dir=tmp_path / "snaps",
            root=tmp_path,
        ),
    )
    assert engine.parent_session_id == "sess-canonical"
    assert engine.trunk_goal == "verify inversion"
    assert engine.max_active_branches == 6
    assert engine.max_branch_depth == 3
    assert engine.max_idle_branches == 5
    assert engine.max_review_rounds == 4
    assert engine.max_context_tokens == 64_000
    assert engine.token_budget == 120_000
    assert engine.branch_default_context == "clean"
    assert engine.mode_default_context == "summary"
    assert engine.prune_policy == "auto_stop"
    assert engine.require_review_items is False
    assert engine.snapshot_dir == tmp_path / "snaps"
