"""H6 审批记忆：本会话始终允许。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xsgent.agent.approval import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalService,
    approval_rule_for,
    command_prefix,
)
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import SessionStore


def test_command_prefix() -> None:
    assert command_prefix("git status --short") == "git status"
    assert command_prefix("FOO=1 make -j8") == "make -j8"
    assert command_prefix("/usr/bin/ls -la") == "ls"
    assert command_prefix("cat a | grep b") == ""
    assert command_prefix("rm -rf build && make") == ""
    assert command_prefix("echo hi > f") == ""


def test_rule_for() -> None:
    assert approval_rule_for("run_command", '{"command": "git push"}', None) == (
        "run_command:git push"
    )
    assert (
        approval_rule_for(
            "run_command", '{"command": "git push"}', SandboxMode.DANGER_FULL_ACCESS
        )
        == "run_command@danger-full-access:git push"
    )
    assert approval_rule_for("run_command", '{"command": "a | b"}', None) is None
    assert approval_rule_for("mcp__x__y", "{}", None) == "mcp__x__y"


async def test_allow_session_remembers_and_replays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore()
    session = store.create(tmp_path)
    asked: list[ApprovalRequest] = []

    async def responder(request: ApprovalRequest) -> ApprovalOutcome:
        asked.append(request)
        return ApprovalOutcome.ALLOWED_SESSION

    service = ApprovalService(session, [responder])
    service.begin_turn()
    rule = "run_command:git push"
    first = await service.request(service.create_request(tool_name="run_command", rule=rule))
    second = await service.request(service.create_request(tool_name="run_command", rule=rule))
    other = await service.request(
        service.create_request(tool_name="run_command", rule="run_command:make")
    )
    assert first is ApprovalOutcome.ALLOWED_SESSION
    assert second is ApprovalOutcome.ALLOWED_SESSION
    assert other is ApprovalOutcome.ALLOWED_SESSION
    assert len(asked) == 2  # 第二次命中记忆，没有再问
    assert session.approval_rules == [rule, "run_command:make"]

    assert session.path is not None
    reloaded = store.load(session.id)
    assert reloaded.approval_rules == [rule, "run_command:make"]
    reloaded.remove_approval_rules([rule])
    assert store.load(session.id).approval_rules == ["run_command:make"]


async def test_session_allow_without_rule_is_once(tmp_path: Path) -> None:
    from xsgent.agent.session import Session

    session = Session(id="s", created_at="now", cwd=str(tmp_path))

    async def responder(request: ApprovalRequest) -> ApprovalOutcome:
        return ApprovalOutcome.ALLOWED_SESSION

    service = ApprovalService(session, [responder])
    service.begin_turn()
    outcome = await service.request(service.create_request(tool_name="run_command"))
    assert outcome is ApprovalOutcome.ALLOWED_ONCE
    assert session.approval_rules == []
