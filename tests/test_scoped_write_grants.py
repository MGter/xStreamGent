"""设计稿 0025：作用域化升权（Scoped Write Grant）与只读角色私有临时目录测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.loop import EscalationError, parse_escalation, parse_write_grant
from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
from xsgent.agent.sandbox_landlock_exec import _build_rules, handled_rights_for_abi
from xsgent.agent.sandbox_linux import (
    BwrapProvider,
    ConfinedArgv,
    LandlockProvider,
    SandboxBackend,
    SandboxExecutionPolicy,
    validated_granted_writable_roots,
)
from xsgent.agent.sandbox_windows_exec import _parse_args as win_parse_args
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import ToolError, build_default_registry


def test_parse_write_grant_validation_and_mutual_exclusion(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "cache"
    outside.mkdir()
    link = tmp_path / "sym"
    link.symlink_to(outside)

    # 互斥校验
    both = json.dumps(
        {
            "command": "pytest",
            "sandbox_permissions": "workspace-write",
            "writable_roots": [str(outside)],
            "justification": "run tests",
        }
    )
    with pytest.raises(EscalationError, match="不能同时出现"):
        parse_escalation("run_command", both, SandboxMode.READ_ONLY)
    with pytest.raises(EscalationError, match="不能同时出现"):
        parse_write_grant("run_command", both, SandboxMode.READ_ONLY, workspace_root=ws)

    # 缺 justification
    no_reason = json.dumps({"command": "pytest", "writable_roots": [str(outside)]})
    with pytest.raises(EscalationError, match="成对出现"):
        parse_write_grant("run_command", no_reason, SandboxMode.READ_ONLY, workspace_root=ws)

    # 符号链接、根目录、工作区根及其祖先均拒绝
    for bad in [str(link), "/", str(ws), str(tmp_path), str(Path.home())]:
        args = json.dumps({"command": "pytest", "writable_roots": [bad], "justification": "test"})
        with pytest.raises(EscalationError):
            parse_write_grant("run_command", args, SandboxMode.READ_ONLY, workspace_root=ws)

    # tmp 别名仅支持 run_command
    tmp_args = json.dumps(
        {"path": "a.txt", "content": "x", "writable_roots": ["tmp"], "justification": "t"}
    )
    with pytest.raises(EscalationError, match="仅支持 run_command"):
        parse_write_grant(
            "write_file",
            tmp_args,
            SandboxMode.READ_ONLY,
            workspace_root=ws,
            session_tmp_fn=lambda: outside,
        )

    # 正常解析：run_command + tmp 与外部目录
    ok_args = json.dumps(
        {
            "command": "pytest",
            "writable_roots": ["tmp", str(outside)],
            "justification": "need cache",
        }
    )
    grant = parse_write_grant(
        "run_command",
        ok_args,
        SandboxMode.READ_ONLY,
        workspace_root=ws,
        session_tmp_fn=lambda: outside,
    )
    assert grant is not None
    assert grant.uses_tmp is True
    assert grant.roots == (outside.resolve(),)
    assert grant.justification == "need cache"

    # danger-full-access 下 no-op
    assert (
        parse_write_grant(
            "run_command",
            ok_args,
            SandboxMode.DANGER_FULL_ACCESS,
            workspace_root=ws,
            session_tmp_fn=lambda: outside,
        )
        is None
    )


def test_sandbox_backends_include_granted_roots_in_read_only(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    grant_dir = tmp_path / "grant"
    grant_dir.mkdir()
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.READ_ONLY,
        workspace_root=ws,
        additional_writable_roots=(grant_dir,),  # 只读模式应忽略 additional
        granted_writable_roots=(grant_dir,),
    )
    assert validated_granted_writable_roots(policy) == (grant_dir.resolve(),)

    bwrap = BwrapProvider().confine(["echo", "ok"], policy)
    assert "--bind" in bwrap.argv
    assert str(grant_dir.resolve()) in bwrap.argv
    assert str(ws.resolve()) not in bwrap.argv

    landlock = LandlockProvider(abi=3).confine(["echo", "ok"], policy)
    assert "--grant-writable" in landlock.argv
    assert str(grant_dir.resolve()) in landlock.argv
    assert "--writable" not in landlock.argv

    handled = handled_rights_for_abi(3)
    rules = _build_rules("read-only", [str(ws)], handled, granted_roots=[str(grant_dir)])
    paths = [r.path for r in rules]
    assert str(grant_dir) in paths
    assert str(ws) not in paths

    mode, parsed_ws, extra, granted, cmd = win_parse_args(
        [
            "--mode",
            "read-only",
            "--workspace",
            str(ws),
            "--grant-writable",
            str(grant_dir),
            "--",
            "cmd",
            "/c",
            "echo",
        ]
    )
    assert mode == "read-only"
    assert parsed_ws == ws
    assert extra == []
    assert granted == [grant_dir]
    assert cmd == ["cmd", "/c", "echo"]


@pytest.mark.asyncio
async def test_read_only_write_allowed_inside_granted_root_and_tmp_injected(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    grant_dir = tmp_path / "grant"
    grant_dir.mkdir()
    class _PassthroughProvider:
        def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
            del policy
            return ConfinedArgv(list(argv), "full", (), ())

        def describe(self) -> SandboxBackend:
            return SandboxBackend("passthrough", "full")

    registry = build_default_registry(ws, confine_to_root=True, provider=_PassthroughProvider())
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.READ_ONLY,
        workspace_root=ws,
        granted_writable_roots=(grant_dir,),
        env_tmp_dir=grant_dir,
    )

    # 授权目录内写入与读取均放行
    target = grant_dir / "note.txt"
    write_out = await registry.execute(
        "write_file",
        json.dumps({"path": str(target), "content": "hello"}),
        policy=policy,
    )
    assert "note.txt" in write_out
    assert target.read_text(encoding="utf-8") == "hello"

    # 仓库内文件仍被只读模式拒绝，且提示优先使用 writable_roots
    with pytest.raises(ToolError) as exc_info:
        await registry.execute(
            "write_file",
            json.dumps({"path": "repo.txt", "content": "nope"}),
            policy=policy,
        )
    assert "[sandbox: file-write denied under read-only mode]" in str(exc_info.value)
    assert "writable_roots" in str(exc_info.value)

    # run_command 子进程自动获得 TMPDIR/TEMP/TMP 指向 env_tmp_dir
    cmd_out = await registry.execute(
        "run_command",
        json.dumps({"command": 'python3 -c "import os; print(os.environ.get(\'TMPDIR\'))"'}),
        policy=policy,
    )
    assert str(grant_dir) in cmd_out


@pytest.mark.asyncio
async def test_approval_service_audits_writable_roots_and_respects_never(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    tmp_dir = session.private_tmp_dir(create=True)
    assert tmp_dir is not None and tmp_dir.is_dir()
    if os.name != "nt":
        assert (tmp_dir.stat().st_mode & 0o777) == 0o700

    seen: list[ApprovalRequest] = []

    async def responder(request: ApprovalRequest) -> ApprovalOutcome:
        seen.append(request)
        return ApprovalOutcome.ALLOWED_ONCE

    svc = ApprovalService(session, [responder])
    req = svc.create_request(
        tool_name="run_command",
        reason="pytest cache",
        requested_roots=(f"tmp ({tmp_dir})",),
    )
    assert req.grant_kind == "roots"
    svc.begin_turn()
    try:
        assert await svc.request(req) is ApprovalOutcome.ALLOWED_ONCE
    finally:
        svc.end_turn()
    assert len(seen) == 1
    assert seen[0].requested_roots == (f"tmp ({tmp_dir})",)

    # approval=never 必须直接拒绝
    session.permission = PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER)
    req2 = svc.create_request(
        tool_name="run_command",
        reason="pytest cache",
        requested_roots=(f"tmp ({tmp_dir})",),
    )
    svc.begin_turn()
    try:
        assert await svc.request(req2) is ApprovalOutcome.REJECTED
    finally:
        svc.end_turn()


def test_phase3_write_grant_rule_for_and_session_memory() -> None:
    from xsgent.agent.approval import write_grant_rule_for

    r1 = write_grant_rule_for("write_file", '{"path": "out/a.txt"}', ("out",))
    assert r1 == "write_file@roots(out)"

    # 目录顺序归一化
    r2 = write_grant_rule_for("write_file", "{}", ("b", "a", "a"))
    assert r2 == "write_file@roots(a,b)"

    # run_command 绑定命令前缀，防止不同命令复用
    r3 = write_grant_rule_for("run_command", '{"command": "pytest -q"}', ("out",))
    r4 = write_grant_rule_for("run_command", '{"command": "rm -rf out"}', ("out",))
    assert r3 == "run_command@roots(out):pytest -q"
    assert r4 == "run_command@roots(out):rm"
    assert r3 != r4
