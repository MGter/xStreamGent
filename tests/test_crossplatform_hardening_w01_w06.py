"""W01–W06 跨平台加固确定性单元测试（AT-04 / AT-05 / AT-06 / AT-07 / AT-08 / AT-11）。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from xsgent.agent import tools as agent_tools
from xsgent.agent.background import Job, JobManager
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.process_runtime import decode_process_output
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.sandbox_windows_exec import (
    _SetupError,
    _tx_path,
    acquire_integrity_label,
    release_integrity_label,
    restore_labels,
)
from xsgent.agent.tools import ToolContext, WriteFileArgs, _write_file
from xsgent.errors import ToolError
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.registry import build_remote_registry
from xsgent.remote.target import RemoteTarget
from xsgent.terminal import Terminal, TerminalError, TerminalSpec
from xsgent.winconsole import probe_platform_capabilities

# ---- W01 (XP-01): 3 态事务、防父子重叠、PID+创建时间、未登记不恢复、失败保留凭证 ----


def test_w01_ancestor_descendant_overlap_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_WIN_IL_REF_DIR", str(tmp_path / "refs"))
    parent = tmp_path / "ws"
    child = parent / "sub"
    child.mkdir(parents=True)

    alive = {1001, 1002}
    acquire_integrity_label(
        parent,
        pid=1001,
        set_fn=lambda _p, _lvl: None,
        get_fn=lambda _p: "Medium",
        alive_fn=lambda p: p in alive,
        create_time_fn=lambda p: p * 10,
    )
    with pytest.raises(_SetupError, match="父子重叠"):
        acquire_integrity_label(
            child,
            pid=1002,
            set_fn=lambda _p, _lvl: None,
            get_fn=lambda _p: "Medium",
            alive_fn=lambda p: p in alive,
            create_time_fn=lambda p: p * 10,
        )
    assert release_integrity_label(
        parent,
        pid=1001,
        restore_fn=lambda _p: None,
        alive_fn=lambda p: p in alive,
        create_time_fn=lambda p: p * 10,
    )


def test_w01_unregistered_and_original_low_not_clobbered_and_pid_reuse_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_WIN_IL_REF_DIR", str(tmp_path / "refs"))
    unreg = tmp_path / "unregistered"
    unreg.mkdir()
    restored: list[Path] = []
    # 未登记目录绝不擅自恢复 Medium
    restore_labels([unreg], restore_fn=lambda p: restored.append(p))
    assert restored == []

    # 原来就是 Low 的目录：不重复 set Low，释放时不提权到 Medium
    orig_low = tmp_path / "orig_low"
    orig_low.mkdir()
    set_calls: list[tuple[Path, str]] = []
    acquire_integrity_label(
        orig_low,
        pid=2001,
        set_fn=lambda p, lvl: set_calls.append((p, lvl)),
        get_fn=lambda _p: "Low",
        alive_fn=lambda _p: True,
        create_time_fn=lambda _p: 555,
    )
    assert set_calls == []
    assert (
        release_integrity_label(
            orig_low,
            pid=2001,
            restore_fn=lambda p: restored.append(p),
            alive_fn=lambda _p: True,
            create_time_fn=lambda _p: 555,
        )
        is False
    )
    assert restored == []

    # PID 复用（同 PID 但 create_time 变了）应被识别为旧持有者已死亡并安全恢复
    reused = tmp_path / "reused"
    reused.mkdir()
    ctime = {3001: 1000}
    acquire_integrity_label(
        reused,
        pid=3001,
        set_fn=lambda _p, _lvl: None,
        get_fn=lambda _p: "Medium",
        alive_fn=lambda _p: True,
        create_time_fn=lambda p: ctime.get(p),
    )
    ctime[3001] = 9999  # 同 PID 被新进程复用
    restore_labels(
        [reused],
        restore_fn=lambda p: restored.append(p),
        alive_fn=lambda _p: True,
        create_time_fn=lambda p: ctime.get(p),
    )
    assert restored == [reused]


def test_w01_restore_failure_persists_recovery_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_WIN_IL_REF_DIR", str(tmp_path / "refs"))
    ws = tmp_path / "fail_restore"
    ws.mkdir()
    acquire_integrity_label(
        ws,
        pid=4001,
        set_fn=lambda _p, _lvl: None,
        get_fn=lambda _p: "Medium",
        alive_fn=lambda _p: True,
        create_time_fn=lambda _p: 4001,
    )

    def boom(_p: Path) -> None:
        raise OSError("access denied")

    ok = release_integrity_label(
        ws,
        pid=4001,
        restore_fn=boom,
        alive_fn=lambda _p: True,
        create_time_fn=lambda _p: 4001,
    )
    assert ok is False
    tx_file = _tx_path(ws)
    assert tx_file.exists()
    data = json.loads(tx_file.read_text(encoding="utf-8"))
    assert data["state"] == "RECOVERY_REQUIRED"


# ---- W02 (XP-02): 统一进程解码与后台退出清理钩子 ----


def test_w02_decode_process_output_oem_fallback() -> None:
    raw = "权限不足".encode("cp936")
    out = decode_process_output(raw, is_windows=True, oem_encoding_fn=lambda: "cp936")
    assert out == "权限不足"
    assert decode_process_output(b"hello", is_windows=False) == "hello"


async def test_w02_background_job_always_runs_cleanup_hook(tmp_path: Path) -> None:
    cleaned: list[str] = []
    stdout = asyncio.StreamReader()
    stderr = asyncio.StreamReader()
    stdout.feed_eof()
    stderr.feed_eof()

    class FakeProc:
        pid = 55555
        returncode: int | None = 0

        def __init__(self) -> None:
            self.stdout = stdout
            self.stderr = stderr

        async def wait(self) -> int:
            return 0

    mgr = JobManager()
    job = Job(
        id="bg-clean",
        command="echo hi",
        proc=FakeProc(),  # type: ignore[arg-type]
        log_path=tmp_path / "bg.log",
        cleanup=lambda: cleaned.append("done"),
        workspace_root=tmp_path,
    )
    await mgr._pump(job)
    assert cleaned == ["done"]


# ---- W04 (XP-05): Windows 共享冲突有限重试 + 重验版本 ----


async def test_w04_atomic_write_retries_windows_sharing_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path)
    ctx = ToolContext(root=tmp_path, policy=policy)
    target = tmp_path / "shared.txt"
    target.write_text("v1\n", encoding="utf-8")
    await agent_tools._read_file(agent_tools.ReadFileArgs(path="shared.txt"), ctx)

    attempts = 0
    real_replace = agent_tools.os.replace

    def flaky_replace(src: Path, dst: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_replace(src, dst)

    monkeypatch.setattr(agent_tools, "IS_WINDOWS", True)
    monkeypatch.setattr(agent_tools.os, "replace", flaky_replace)

    await _write_file(WriteFileArgs(path="shared.txt", content="v2\n"), ctx)
    assert attempts == 3
    assert target.read_text(encoding="utf-8") == "v2\n"


# ---- W05 (XP-06/07): 远端路径域隔离、远端 shell schema 与祖先 junction 拦截 ----


def test_w05_remote_windows_registry_preserves_root_and_shell_dialect() -> None:
    ws = RemoteWorkspace(RemoteTarget.parse("me@winbox:C:/work/myproj"))
    ws._platform = "windows"
    ws.hello = {"root": r"C:\work\myproj", "tools": ["read_file", "run_command"]}
    reg = build_remote_registry(ws)
    # Linux 本机绝不能把 Windows 远端根拼接成本地 cwd
    assert str(reg.root) == r"C:\work\myproj"
    run_cmd = reg.get("run_command")
    assert run_cmd is not None
    assert "cmd.exe /c" in run_cmd.description


def test_w05_resolve_path_blocks_ancestor_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = SandboxExecutionPolicy(mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path)
    ctx = ToolContext(root=tmp_path, policy=policy)
    link_dir = tmp_path / "junc"
    link_dir.mkdir()

    orig_is_junction = Path.is_junction

    def fake_is_junction(self: Path) -> bool:
        if self == link_dir:
            return True
        return orig_is_junction(self)

    monkeypatch.setattr(Path, "is_junction", fake_is_junction)
    with pytest.raises(ToolError, match="junction"):
        ctx.resolve_path("junc/inner.txt", for_write=True)


# ---- W06 (§7/§8): 冻结 exe 缺 pywinpty 明确提示 + 能力探测 ----


def test_w06_frozen_missing_pywinpty_does_not_suggest_uv_add(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setitem(sys.modules, "winpty", None)
    term = object.__new__(Terminal)
    with pytest.raises(TerminalError) as exc_info:
        term._init_windows_conpty(
            TerminalSpec(key="k", title="t", argv=("cmd.exe",)), columns=80, lines=24
        )
    assert "uv add" not in str(exc_info.value)
    assert "打包版本" in str(exc_info.value)


def test_w06_probe_platform_capabilities_returns_structured_fields() -> None:
    caps = probe_platform_capabilities()
    for key in ("os_name", "sys_platform", "python_version", "frozen", "is_windows"):
        assert key in caps


def test_w01_partial_setup_keeps_recovery_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_WIN_IL_REF_DIR", str(tmp_path / "refs"))
    ws = tmp_path / "root"
    ws.mkdir()

    def partial(_p: Path, _level: str) -> None:
        raise OSError("partial failure")

    with pytest.raises(OSError, match="partial failure"):
        acquire_integrity_label(
            ws, pid=4444, set_fn=partial, get_fn=lambda _: "Medium",
            alive_fn=lambda _: False, create_time_fn=lambda _: 123,
        )
    assert json.loads(_tx_path(ws).read_text(encoding="utf-8"))["state"] == "RECOVERY_REQUIRED"
    with pytest.raises(_SetupError, match="待恢复"):
        acquire_integrity_label(
            ws, pid=4445, set_fn=lambda *_: None, get_fn=lambda _: "Medium",
            alive_fn=lambda _: False, create_time_fn=lambda _: 124,
        )


def test_w01_unsupported_original_integrity_never_mutates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_WIN_IL_REF_DIR", str(tmp_path / "refs"))
    ws = tmp_path / "root"
    ws.mkdir()
    calls: list[str] = []
    with pytest.raises(_SetupError, match="无法安全恢复"):
        acquire_integrity_label(
            ws, pid=4444, set_fn=lambda _p, level: calls.append(level),
            get_fn=lambda _: "High", alive_fn=lambda _: False,
        )
    assert not calls and not _tx_path(ws).exists()


async def test_w04_no_clobber_does_not_publish_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = ToolContext(root=tmp_path)
    dst = tmp_path / "new.txt"

    def fail(*_args: object) -> None:
        raise OSError("unsupported atomic publish")

    monkeypatch.setattr(agent_tools.os, "link" if sys.platform != "win32" else "rename", fail)
    with pytest.raises(ToolError, match="写入文件失败"):
        await _write_file(WriteFileArgs(path=dst.name, content="new"), ctx)
    assert not dst.exists()
    assert not list(tmp_path.glob("*.xsgent.tmp"))


def test_w05_granted_root_rejects_ancestor_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent.sandbox_linux import SandboxUnavailable, validated_granted_writable_roots

    junction = tmp_path / "junction"
    granted = junction / "nested"
    granted.mkdir(parents=True)
    original = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda p: p == junction or original(p))
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.READ_ONLY, workspace_root=tmp_path,
        granted_writable_roots=(granted,),
    )
    with pytest.raises(SandboxUnavailable, match="目录联接"):
        validated_granted_writable_roots(policy)
