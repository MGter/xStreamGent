"""0038 38-A3：BranchEngine.from_runtime 反转为主路径与单向兼容适配契约测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.branch.engine import BranchEngine
from xsgent.agent.runtime_config import (
    BranchEngineLimits,
    BranchReviewPolicy,
    BranchRuntimeBindings,
)


def test_branch_engine_from_runtime_bypasses_legacy_init(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _forbid_legacy_init(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("BranchEngine.from_runtime 不应再回退调用旧 23 参数 __init__")

    monkeypatch.setattr(BranchEngine, "__init__", _forbid_legacy_init)

    engine = BranchEngine.from_runtime(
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


def test_branch_engine_canonical_and_legacy_init_produce_equivalent_state(
    tmp_path: Path,
) -> None:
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
            token_budget=0,  # non-positive normalized to None
        ),
        review_policy=BranchReviewPolicy(
            branch_default_context="fork",
            mode_default_context=None,
            prune_policy="mark_stale",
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

    legacy = BranchEngine(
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
        prune_policy="mark_stale",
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
        assert getattr(canonical, attr) == getattr(legacy, attr), f"mismatch on {attr}"

    assert canonical.token_budget is None
    assert canonical._root == legacy._root == tmp_path
    assert canonical._trunk_messages_provider is legacy._trunk_messages_provider is provider
    assert canonical._parent_turn_provider is legacy._parent_turn_provider is turn_provider


def test_branch_engine_limits_validation_preserved_on_both_paths() -> None:
    with pytest.raises(ValueError):
        BranchEngine(max_active_branches=0)
    with pytest.raises(ValueError):
        BranchEngine(max_branch_depth=-1)
    with pytest.raises(ValueError):
        BranchEngine(max_idle_branches=0)
    with pytest.raises(ValueError):
        BranchEngine(max_review_rounds=0)
    with pytest.raises(ValueError):
        BranchEngine.from_runtime(limits=BranchEngineLimits(max_active_branches=0))
