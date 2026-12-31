"""PR-3c state-ownership consolidation & direct-turn BranchEngine isolation tests."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from xsgent.agent.branch.coordinator import (
    build_branch_notes,
    compute_branch_budget_ms,
    compute_branch_limits,
    extract_partial_branch_result,
    session_has_branch_recovery_state,
)
from xsgent.agent.session import SessionStore


def test_pr3c_loop_and_coordinator_do_not_statically_import_branch_engine() -> None:
    for rel in (
        "src/xsgent/agent/loop.py",
        "src/xsgent/agent/branch/coordinator.py",
    ):
        tree = ast.parse(Path(rel).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("xsgent.agent.branch.engine"), rel
                assert not node.module.startswith("xsgent.agent.branch.router"), rel


def test_pr3c_compute_branch_budget_and_limits_verifier_caps() -> None:
    policy = SimpleNamespace(
        mode=lambda _name: "enforce",
        branch_budget_extension_enabled=True,
        branch_budget_hard_cap_seconds=900,
    )
    normal_handle: Any = SimpleNamespace(
        reviewer_of=None,
        snapshot=SimpleNamespace(
            role="implementer", branch_id="b1", hypothesis="h1", write_scopes=()
        ),
        spawn_spec=None,
        acceptance=None,
    )
    ms, hard = compute_branch_budget_ms(
        normal_handle,
        expert=None,
        branch_timeout_seconds=120.0,
        branch_verifier_timeout_seconds=45.0,
        policy=policy,
    )
    assert ms == 120_000
    assert hard == 720_000  # capped at ms + 600_000

    verifier_handle: Any = SimpleNamespace(
        reviewer_of="b1",
        snapshot=SimpleNamespace(role="verifier", branch_id="v1", hypothesis="", write_scopes=()),
        spawn_spec=None,
        acceptance="all tests green",
    )
    v_ms, v_hard = compute_branch_budget_ms(
        verifier_handle,
        expert=None,
        branch_timeout_seconds=120.0,
        branch_verifier_timeout_seconds=45.0,
        policy=policy,
    )
    assert v_ms == 45_000
    assert v_hard == 45_000

    max_t, eff_t, req_t = compute_branch_limits(
        verifier_handle,
        expert=None,
        is_verifier=True,
        max_turns=30,
        subagent_max_turns=20,
        branch_timeout_seconds=120.0,
        branch_verifier_timeout_seconds=45.0,
        branch_verifier_max_turns=8,
    )
    assert max_t == 8
    assert eff_t == 45.0
    assert req_t is None


def test_pr3c_build_branch_notes_and_partial_result_extraction(tmp_path: Path) -> None:
    handle: Any = SimpleNamespace(
        reviewer_of=None,
        snapshot=SimpleNamespace(
            branch_id="b-impl",
            hypothesis="fix race",
            write_scopes=("src/xsgent/a.py",),
        ),
        acceptance=None,
    )
    notes = build_branch_notes(
        handle,
        base_notes=["base-note"],
        is_verifier=False,
        expert_prompt="expert-guidance",
    )
    assert notes[0] == "base-note"
    assert any("src/xsgent/a.py" in n for n in notes)
    assert "expert-guidance" in notes

    store = SessionStore(tmp_path / "sessions")
    child = store.create(tmp_path)
    child.append_message(
        cast(
            Any,
            {
                "role": "assistant",
                "content": "Found the root cause in parser.py",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "src/parser.py"}'},
                    },
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "edit_file", "arguments": '{"path": "src/parser.py"}'},
                    },
                ],
            },
        )
    )
    partial = extract_partial_branch_result(child, handle)
    assert "src/parser.py" in partial
    assert "Found the root cause" in partial
    assert session_has_branch_recovery_state(child) is False
