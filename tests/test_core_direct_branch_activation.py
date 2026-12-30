"""PR-3b: actual direct turns, explicit activation, and conservative recovery."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from xsgent.agent import ipc
from xsgent.agent.approval import ApprovalService
from xsgent.agent.loop import Agent, _session_has_branch_recovery_state
from xsgent.agent.runtime_config import AgentDependencies
from xsgent.agent.session import Session, SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.llm import LLM, AssistantTurn, TokenUsage, TurnComplete


def _state(session_id: str = "s1", **fields: Any) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "branches": [],
        "signals": [],
        "messages": [],
        "goal": "previous goal",
        "external_tokens": 0,
        "budget": None,
        "workers": 4,
        "mode_default_context": None,
        "interrupted": False,
        **fields,
    }


def _fixture(tmp_path: Path) -> tuple[Session, Path]:
    session_file = tmp_path / "s1.jsonl"
    session_file.write_text("", encoding="utf-8")
    sess = cast(Session, SimpleNamespace(path=session_file, id="s1"))
    state_file = session_file.with_suffix("") / "branches" / "state.json"
    return sess, state_file


def test_pr3b_recovery_probe_fresh_and_valid_empty_state(tmp_path: Path) -> None:
    sess, state_file = _fixture(tmp_path)
    assert not _session_has_branch_recovery_state(sess, expected_workers=4)
    state_file.parent.mkdir(parents=True)
    assert not _session_has_branch_recovery_state(sess, expected_workers=4)
    state_file.write_text(json.dumps(_state()), encoding="utf-8")
    assert not _session_has_branch_recovery_state(sess, expected_workers=4)
    assert _session_has_branch_recovery_state(sess, expected_workers=3)
    (state_file.parent / "orphan.json").write_text("{}", encoding="utf-8")
    assert _session_has_branch_recovery_state(sess, expected_workers=4)
    state_file.unlink()
    assert _session_has_branch_recovery_state(sess, expected_workers=4)


@pytest.mark.parametrize("data", [
    "{not valid json",
    "{}",
    json.dumps(_state(branches={"b1": {"state": "running"}})),
    json.dumps(_state(branches=[{"snapshot": {"state": "running"}}])),
    json.dumps(_state(session_id="different")),
    json.dumps(_state(budget=1000)),
    json.dumps(_state(external_tokens=5)),
    json.dumps(_state(mode_default_context="fork")),
    json.dumps(_state(future_state={"unknown": True})),
])
def test_pr3b_recovery_probe_nonempty_or_unknown(tmp_path: Path, data: str) -> None:
    sess, state_file = _fixture(tmp_path)
    state_file.parent.mkdir(parents=True)
    state_file.write_text(data, encoding="utf-8")
    assert _session_has_branch_recovery_state(sess, expected_workers=4)


class _FakeLLM:
    model_name = "test-model"

    async def stream_turn(self, *_args: Any, **_kwargs: Any):
        yield TurnComplete(
            AssistantTurn("done"),
            usage=TokenUsage(prompt_tokens=5, completion_tokens=2, total_tokens=7),
        )


async def test_pr3b_direct_turn_and_empty_ipc_queries_do_not_activate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Capture the real Agent dispatcher without requiring a native IPC socket
    # (the independent transport suite exercises native sockets/pipes).
    handlers: list[Any] = []

    class _Server:
        def __init__(self, path: Path, handler: Any):
            self.path = path
            handlers.append(handler)

        async def start(self): pass

        async def aclose(self): pass

    monkeypatch.setattr(ipc, "SessionIpcServer", _Server)
    monkeypatch.setattr(ipc, "ipc_supported", lambda: True)
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = Agent.from_runtime(deps=AgentDependencies(
        llm=cast(LLM, _FakeLLM()), registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session),
    ))
    try:
        assert await agent.run(session, "direct query") == "done"
        assert session.branch_engine is None and session.swarm is None
        assert agent._branch_engine is None
        assert session.path is not None
        assert not (session.path.with_suffix("") / "branches" / "state.json").exists()
        assert len(handlers) == 1
        dispatch = handlers[0]
        for op in ("branch.list", "agent.list", "branch.signals", "branch.graph"):
            assert (await dispatch(op, {}))["ok"] is True
            assert agent._branch_engine is None
        missing = await dispatch("branch.status", {"branch_id": "missing"})
        assert missing["error"]["code"] == "BRANCH_NOT_FOUND"
        assert (await dispatch("unknown.op", {}))["error"]["code"] == "UNKNOWN_OP"
        assert agent._branch_engine is None
        # Explicitly selected swarm, in contrast, activates the actual engine.
        steer = agent._hard_steer_event
        assert await agent.run(session, "swarm goal", swarm_workers=2) == "done"
        assert session.branch_engine is not None
        assert session.branch_engine.trunk_goal == "swarm goal"
        assert session.branch_engine.trunk_hard_steer_event is steer
        assert agent._current_trunk_goal is None
    finally:
        await agent.aclose()


async def test_pr3b_corrupt_recovery_is_not_overwritten(tmp_path: Path) -> None:
    from xsgent.agent.branch import BranchControlError

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    assert session.path is not None
    state_file = session.path.with_suffix("") / "branches" / "state.json"
    state_file.parent.mkdir(parents=True)
    original = "{invalid recovery"
    state_file.write_text(original, encoding="utf-8")
    agent = Agent.from_runtime(deps=AgentDependencies(
        llm=cast(LLM, _FakeLLM()), registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session),
    ))
    try:
        with pytest.raises(BranchControlError, match="BRANCH_NOT_RESUMABLE"):
            await agent.run(session, "must not discard pending recovery")
        assert agent._branch_engine is None
    finally:
        await agent.aclose()
    assert state_file.read_text(encoding="utf-8") == original


def test_pr3b_direct_run_in_fresh_process_has_no_engine_import(tmp_path: Path) -> None:
    """Prove the runtime (not merely importing Agent) leaves heavy modules unloaded."""
    code = """
import asyncio, sys
from pathlib import Path
from xsgent.agent.approval import ApprovalService
from xsgent.agent.loop import Agent
from xsgent.agent.runtime_config import AgentDependencies
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.llm import AssistantTurn, TurnComplete
class Model:
    model_name = 'synthetic'
    async def stream_turn(self, *a, **kw):
        yield TurnComplete(AssistantTurn('done'))
async def main():
    root = Path(sys.argv[1])
    session = SessionStore(root / 'sessions').create(root)
    agent = Agent.from_runtime(deps=AgentDependencies(
        llm=Model(), registry=build_default_registry(root),
        approval_service=ApprovalService(session)))
    try:
        assert await agent.run(session, 'question') == 'done'
        assert session.branch_engine is None
        assert 'xsgent.agent.branch.engine' not in sys.modules
        assert 'xsgent.agent.branch.router' not in sys.modules
    finally:
        await agent.aclose()
asyncio.run(main())
"""
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        text=True, capture_output=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
