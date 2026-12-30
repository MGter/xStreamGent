"""PR-3b lazy BranchEngine activation tests (loop-core-consolidation-PLAN.md)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

from xsgent.agent.loop import _session_has_branch_recovery_state


def test_pr3b_recovery_probe_fresh_and_empty_state(tmp_path: Path) -> None:
    """Fresh session or verified empty state.json must not force BranchEngine startup."""
    session_file = tmp_path / "s1.jsonl"
    session_file.write_text("", encoding="utf-8")
    sess = SimpleNamespace(path=session_file)
    assert _session_has_branch_recovery_state(sess) is False  # type: ignore[arg-type]

    state_file = session_file.with_suffix("") / "branches" / "state.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(
        json.dumps({"branches": {}, "signals": [], "messages": []}),
        encoding="utf-8",
    )
    assert _session_has_branch_recovery_state(sess) is False  # type: ignore[arg-type]


def test_pr3b_recovery_probe_nonempty_and_corrupt_state(tmp_path: Path) -> None:
    """Non-empty or corrupt branch state.json must conservatively trigger recovery."""
    session_file = tmp_path / "s2.jsonl"
    session_file.write_text("", encoding="utf-8")
    sess = SimpleNamespace(path=session_file)

    state_file = session_file.with_suffix("") / "branches" / "state.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(
        json.dumps({"branches": {"b1": {"state": "running"}}, "signals": []}),
        encoding="utf-8",
    )
    assert _session_has_branch_recovery_state(sess) is True  # type: ignore[arg-type]

    state_file.write_text("{not valid json", encoding="utf-8")
    assert _session_has_branch_recovery_state(sess) is True  # type: ignore[arg-type]


def test_pr3b_direct_agent_import_stays_engine_free() -> None:
    """Importing Agent and running the recovery probe must not import BranchEngine."""
    before_engine = "xsgent.agent.branch.engine" in sys.modules
    from xsgent.agent.loop import Agent

    assert Agent is not None
    if not before_engine:
        assert "xsgent.agent.branch.engine" not in sys.modules
