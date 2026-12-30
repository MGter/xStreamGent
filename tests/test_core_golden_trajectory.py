"""PR-0 synthetic golden trajectory tests for loop.py consolidation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent import loop as loop_mod
from xsgent.agent.permissions import SandboxMode


def test_pr0_grant_request_parsing_golden_positive_and_negative(tmp_path: Path) -> None:
    """Freeze EscalationRequest and WriteGrantRequest semantics before PR-1a."""
    args = json.dumps(
        {
            "sandbox_permissions": SandboxMode.DANGER_FULL_ACCESS.value,
            "justification": "need pytest run",
        }
    )
    req = loop_mod.parse_escalation("run_command", args, SandboxMode.WORKSPACE_WRITE)
    assert req is not None
    assert req.target is SandboxMode.DANGER_FULL_ACCESS
    assert req.justification == "need pytest run"

    # Same or narrower mode is a no-op
    assert loop_mod.parse_escalation("run_command", args, SandboxMode.DANGER_FULL_ACCESS) is None

    # Unpaired parameter must raise EscalationError
    with pytest.raises(loop_mod.EscalationError):
        loop_mod.parse_escalation(
            "run_command",
            json.dumps({"sandbox_permissions": SandboxMode.DANGER_FULL_ACCESS.value}),
            SandboxMode.WORKSPACE_WRITE,
        )

    # Mutual exclusion between sandbox_permissions and writable_roots
    ws = tmp_path / "ws"
    ws.mkdir()
    target = tmp_path / "external_out"
    target.mkdir()
    with pytest.raises(loop_mod.EscalationError):
        loop_mod.parse_escalation(
            "run_command",
            json.dumps(
                {
                    "sandbox_permissions": SandboxMode.DANGER_FULL_ACCESS.value,
                    "writable_roots": [str(target)],
                    "justification": "conflict",
                }
            ),
            SandboxMode.WORKSPACE_WRITE,
        )

    # Valid write grant request
    grant = loop_mod.parse_write_grant(
        "run_command",
        json.dumps({"writable_roots": [str(target)], "justification": "write build output"}),
        SandboxMode.WORKSPACE_WRITE,
        workspace_root=ws,
    )
    assert grant is not None
    assert grant.roots == (target.resolve(),)
    assert "build output" in grant.justification

    # Blank justification must fail
    with pytest.raises(loop_mod.EscalationError):
        loop_mod.parse_write_grant(
            "run_command",
            json.dumps({"writable_roots": [str(target)], "justification": "   "}),
            SandboxMode.WORKSPACE_WRITE,
            workspace_root=ws,
        )


@pytest.mark.asyncio
async def test_pr0_model_pool_borrowing_and_close_semantics() -> None:
    """Freeze ModelPool root borrowing and single-close ownership before PR-1b."""
    closed: list[str] = []

    class _FakeClient:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        async def aclose(self) -> None:
            closed.append(self.tag)

    root: Any = _FakeClient("root")
    extra_calls = 0

    def _effort_factory(model: str, effort: str | None) -> Any:
        nonlocal extra_calls
        extra_calls += 1
        return _FakeClient(f"{model}:{effort}:{extra_calls}")

    pool = loop_mod.ModelPool(
        default_model="model-root",
        default_llm=root,
        default_effort="medium",
        effort_factory=_effort_factory,
    )
    assert pool.client_for("model-root", reasoning_effort="medium") is root
    borrowed = pool.client_for("model-fast", reasoning_effort="low")
    assert pool.client_for("model-fast", reasoning_effort="low") is borrowed
    assert extra_calls == 1

    # Updating default effort invalidates the match against the old tier
    pool.update_default_effort("high")
    assert pool.client_for("model-root", reasoning_effort="high") is root
    assert pool.client_for("model-root", reasoning_effort="medium") is not root

    await pool.aclose()
    assert closed == ["model-fast:low:1", "model-root:medium:2"]
