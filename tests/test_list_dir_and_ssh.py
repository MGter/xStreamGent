"""list_dir 与 ssh_exec 工具的单元测试（不发起真实 SSH 连接）。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from xsgent.agent.approval import approval_rule_for
from xsgent.agent.sandbox_linux import (
    ConfinedArgv,
    SandboxBackend,
    SandboxExecutionPolicy,
    SandboxMode,
)
from xsgent.agent.ssh_tool import (
    SshExecArgs,
    _build_ssh_argv,
    parse_ssh_target,
    validate_ssh_host,
)
from xsgent.agent.tools import ToolContext, ToolError, build_default_registry
from xsgent.status import StatusActivity, activity_for_tool


class _PassThroughSandbox:
    """测试用沙箱后端：原样透传 argv，并记录调用。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def describe(self) -> SandboxBackend:
        return SandboxBackend(name="stub", detail="test", enforcement="strict")

    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv:
        del policy
        self.calls.append(list(argv))
        return ConfinedArgv(
            argv=list(argv),
            enforcement="strict",
            denial_signatures=(),
            runner_failure_rules=(),
        )


class _FakeProcess:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> None:
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stdout.feed_eof()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()
        self.returncode: int | None = returncode
        self.pid = 43210

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else 0

    def kill(self) -> None:
        self.returncode = -9


# ---- list_dir --------------------------------------------------------------


async def test_list_dir_basic_and_sorting(tmp_path: Path) -> None:
    (tmp_path / "b.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "a_dir").mkdir()
    (tmp_path / "a_dir" / "nested.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".hidden").write_text("secret", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_bytes(b"0")

    registry = build_default_registry(tmp_path)
    out = await registry.execute("list_dir", json.dumps({}))
    lines = out.splitlines()
    assert lines[0] == "__pycache__/"
    assert lines[1] == "a_dir/"
    assert lines[2] == "b.txt  (5B)"
    assert not any(".hidden" in line for line in lines)


async def test_list_dir_depth_and_hidden_and_skip_dirs(tmp_path: Path) -> None:
    (tmp_path / ".secret").write_text("s", encoding="utf-8")
    sub = tmp_path / "pkg"
    sub.mkdir()
    (sub / "mod.py").write_text("a = 1", encoding="utf-8")
    (sub / "__pycache__").mkdir()
    (sub / "__pycache__" / "c.pyc").write_bytes(b"1")

    registry = build_default_registry(tmp_path)
    out = await registry.execute(
        "list_dir", json.dumps({"depth": 2, "include_hidden": True})
    )
    assert ".secret  (1B)" in out
    assert "pkg/" in out
    assert "  mod.py  (5B)" in out
    assert "__pycache__" not in out


async def test_list_dir_rejects_escape_and_file(tmp_path: Path) -> None:
    file_path = tmp_path / "one.txt"
    file_path.write_text("1", encoding="utf-8")
    registry = build_default_registry(tmp_path, confine_to_root=True)
    with pytest.raises(ToolError, match="路径越界"):
        await registry.execute("list_dir", json.dumps({"path": ".."}))
    with pytest.raises(ToolError, match="不是目录"):
        await registry.execute("list_dir", json.dumps({"path": "one.txt"}))


async def test_list_dir_activity_classification(tmp_path: Path) -> None:
    activity, detail = activity_for_tool("list_dir", {"path": "src/xsgent"}, root=tmp_path)
    assert activity is StatusActivity.SEARCHING
    assert "src/xsgent" in detail


# ---- ssh_exec --------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "   ",
        "-oProxyCommand=id",
        "root@host;id",
        "user host",
        "host\nfoo",
        "root@-bad:22",
        "user@host:",
        "user@host:abc",
        "user@host:0",
        "user@host:65536",
        "user@[::1",
        "ssh://user@host:22/path",
        "ssh://-oProxyCommand=id:22",
    ],
)
def test_validate_ssh_host_rejects_unsafe_values(bad_host: str) -> None:
    with pytest.raises(ToolError):
        validate_ssh_host(bad_host)


@pytest.mark.parametrize(
    ("raw_host", "port", "expected"),
    [
        ("devbox", None, ("devbox", None)),
        ("dev@198.51.100.10:2222", None, ("dev@198.51.100.10", 2222)),
        ("dev@198.51.100.10:2222", 2222, ("dev@198.51.100.10", 2222)),
        ("198.51.100.10:2222", None, ("198.51.100.10", 2222)),
        ("ssh://dev@198.51.100.10:2222", None, ("dev@198.51.100.10", 2222)),
        ("ssh://dev@198.51.100.10:2222/", None, ("dev@198.51.100.10", 2222)),
        ("fe80::1", None, ("fe80::1", None)),
        ("root@2001:db8::1", None, ("root@2001:db8::1", None)),
        ("root@[2001:db8::1]:2222", None, ("root@2001:db8::1", 2222)),
        ("[::1]", 2200, ("::1", 2200)),
    ],
)
def test_parse_ssh_target_handles_embedded_port_and_ipv6(
    raw_host: str, port: int | None, expected: tuple[str, int | None]
) -> None:
    assert parse_ssh_target(raw_host, port) == expected


def test_parse_ssh_target_rejects_conflicting_ports() -> None:
    with pytest.raises(ToolError, match="不一致"):
        parse_ssh_target("dev@198.51.100.10:2222", 22)


def test_build_ssh_argv_extracts_embedded_port(tmp_path: Path) -> None:
    state_dir = tmp_path / "ssh_state"
    state_dir.mkdir()
    ctx = ToolContext(
        root=tmp_path,
        confine=True,
        policy=SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path),
    )
    args = SshExecArgs(host="dev@198.51.100.10:2222", command="hostname")
    argv = _build_ssh_argv(args, ctx, ssh_bin="/usr/bin/ssh", state_dir=state_dir)
    p_index = argv.index("-p")
    assert argv[p_index + 1] == "2222"
    assert argv[-3:] == ["--", "dev@198.51.100.10", "hostname"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows OpenSSH 不支持 ControlMaster")
def test_build_ssh_argv_workspace_write_enables_control_master(tmp_path: Path) -> None:
    state_dir = tmp_path / "ssh_state"
    state_dir.mkdir()
    ctx = ToolContext(
        root=tmp_path,
        confine=True,
        policy=SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path),
    )
    args = SshExecArgs(host="root@192.0.2.20", command="hostname", port=2222)
    argv = _build_ssh_argv(args, ctx, ssh_bin="/usr/bin/ssh", state_dir=state_dir)
    assert argv[0] == "/usr/bin/ssh"
    assert "-T" in argv and "-n" in argv
    assert "BatchMode=yes" in argv
    assert "ConnectTimeout=8" in argv
    assert "StrictHostKeyChecking=accept-new" in argv
    assert "-p" in argv and "2222" in argv
    assert f"UserKnownHostsFile={state_dir / 'known_hosts'}" in argv
    assert "ControlMaster=auto" in argv
    assert "ControlPersist=300" in argv
    assert f"ControlPath={state_dir / 'cm-%C'}" in argv
    assert argv[-3:] == ["--", "root@192.0.2.20", "hostname"]


def test_build_ssh_argv_read_only_disables_control_master_and_known_hosts(tmp_path: Path) -> None:
    state_dir = tmp_path / "ssh_state"
    state_dir.mkdir()
    ctx = ToolContext(
        root=tmp_path,
        confine=True,
        policy=SandboxExecutionPolicy(mode=SandboxMode.READ_ONLY, workspace_root=tmp_path),
    )
    args = SshExecArgs(host="devbox", command="uptime")
    argv = _build_ssh_argv(args, ctx, ssh_bin="/usr/bin/ssh", state_dir=state_dir)
    assert f"UserKnownHostsFile={os.devnull}" in argv
    assert "ControlMaster=auto" not in argv


async def test_ssh_exec_uses_sandbox_and_returns_output(tmp_path: Path) -> None:
    sandbox = _PassThroughSandbox()
    registry = build_default_registry(tmp_path, confine_to_root=True, provider=sandbox)
    policy = SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path)
    captured: list[tuple[str, ...]] = []

    async def fake_exec(*argv: Any, **kwargs: Any) -> _FakeProcess:
        del kwargs
        captured.append(tuple(str(a) for a in argv))
        return _FakeProcess(stdout=b"ok-host\n", stderr=b"", returncode=0)

    with (
        patch("xsgent.agent.ssh_tool.shutil.which", return_value="/usr/bin/ssh"),
        patch("xsgent.agent.ssh_tool.asyncio.create_subprocess_exec", side_effect=fake_exec),
    ):
        out = await registry.execute(
            "ssh_exec",
            json.dumps({"host": "root@192.0.2.20", "command": "hostname"}),
            policy=policy,
        )
    assert out == "退出码：0\nok-host\n"
    assert len(sandbox.calls) == 1
    assert captured and "--" in captured[0]


async def test_ssh_exec_denies_without_sandbox_provider(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path, confine_to_root=True, provider=None)
    policy = SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path)
    with (
        patch("xsgent.agent.ssh_tool.shutil.which", return_value="/usr/bin/ssh"),
        pytest.raises(ToolError, match="sandbox: unavailable"),
    ):
        await registry.execute(
            "ssh_exec",
            json.dumps({"host": "root@192.0.2.20", "command": "hostname"}),
            policy=policy,
        )


def test_ssh_exec_approval_rule_and_activity() -> None:
    rule = approval_rule_for(
        "ssh_exec",
        json.dumps({"host": "root@192.0.2.20", "command": "uptime"}),
        SandboxMode.DANGER_FULL_ACCESS,
    )
    assert rule == "ssh_exec@danger-full-access:root@192.0.2.20"
    assert (
        approval_rule_for(
            "ssh_exec",
            json.dumps({"host": "-bad", "command": "uptime"}),
            None,
        )
        is None
    )
    activity, detail = activity_for_tool(
        "ssh_exec",
        {"host": "root@192.0.2.20", "command": "uptime\nwhoami"},
    )
    assert activity is StatusActivity.EXECUTING
    assert detail == "root@192.0.2.20: uptime"


def test_ssh_exec_approval_rule_distinguishes_port() -> None:
    assert (
        approval_rule_for(
            "ssh_exec",
            json.dumps({"host": "dev@198.51.100.10", "port": 2222, "command": "uptime"}),
            SandboxMode.DANGER_FULL_ACCESS,
        )
        == "ssh_exec@danger-full-access:dev@198.51.100.10:2222"
    )
    assert (
        approval_rule_for(
            "ssh_exec",
            json.dumps({"host": "dev@198.51.100.10:2222", "command": "uptime"}),
            SandboxMode.DANGER_FULL_ACCESS,
        )
        == "ssh_exec@danger-full-access:dev@198.51.100.10:2222"
    )
    assert (
        approval_rule_for(
            "ssh_exec",
            json.dumps({"host": "root@[2001:db8::1]:2222", "command": "uptime"}),
            None,
        )
        == "ssh_exec:root@[2001:db8::1]:2222"
    )
    assert (
        approval_rule_for(
            "ssh_exec",
            json.dumps({"host": "dev@198.51.100.10:2222", "port": 22, "command": "uptime"}),
            None,
        )
        is None
    )


async def test_ssh_exec_telemetry_preview_includes_port(tmp_path: Path) -> None:
    from xsgent.agent.telemetry import ToolExecMeta

    sandbox = _PassThroughSandbox()
    policy = SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path)
    meta = ToolExecMeta()
    ctx = ToolContext(root=tmp_path, confine=True, provider=sandbox, policy=policy, telemetry=meta)
    registry = build_default_registry(tmp_path, confine_to_root=True, provider=sandbox)
    tool = registry.get("ssh_exec")
    assert tool is not None
    captured: list[tuple[str, ...]] = []

    async def fake_exec(*argv: Any, **kwargs: Any) -> _FakeProcess:
        del kwargs
        captured.append(tuple(str(a) for a in argv))
        return _FakeProcess(stdout=b"ok\n", stderr=b"", returncode=0)

    with (
        patch("xsgent.agent.ssh_tool.shutil.which", return_value="/usr/bin/ssh"),
        patch("xsgent.agent.ssh_tool.asyncio.create_subprocess_exec", side_effect=fake_exec),
    ):
        args = SshExecArgs(host="dev@198.51.100.10:2222", command="hostname")
        out = await tool.handler(args, ctx)
    assert out == "退出码：0\nok\n"
    assert meta.cmd is not None
    assert meta.cmd.command_preview.startswith("ssh -p 2222 dev@198.51.100.10 -- hostname")
    assert "-p" in captured[0] and "2222" in captured[0]
    assert captured[0][-3:] == ("--", "dev@198.51.100.10", "hostname")
