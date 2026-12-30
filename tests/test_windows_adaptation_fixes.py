"""Windows 平台适配与 Web 边界修复的确定性单元测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from xsgent.agent.grant_requests import _is_blocked_grant_dir
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.sandbox_windows_exec import (
    acquire_integrity_label,
    release_integrity_label,
    restore_labels,
)
from xsgent.agent.toolchain import runner as tc_runner
from xsgent.agent.tools import ToolContext, _is_long_verify_command, _restore_windows_labels
from xsgent.extensions.builtin.browser import _resolve_browser_command
from xsgent.terminal import _default_windows_shell
from xsgent.web.hub_types import HubError
from xsgent.web.ops.files import validate_folder_name


def test_windows_il_refcount_prevents_concurrent_clobber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_WIN_IL_REF_DIR", str(tmp_path / "refs"))
    workspace = tmp_path / "ws"
    workspace.mkdir()

    set_calls: list[tuple[Path, str]] = []
    restore_calls: list[Path] = []
    alive = {1001, 1002}

    acquire_integrity_label(
        workspace,
        pid=1001,
        set_fn=lambda p, lvl: set_calls.append((p, lvl)),
        get_fn=lambda _p: "Medium",
        alive_fn=lambda pid: pid in alive,
    )
    acquire_integrity_label(
        workspace,
        pid=1002,
        set_fn=lambda p, lvl: set_calls.append((p, lvl)),
        get_fn=lambda _p: "Medium",
        alive_fn=lambda pid: pid in alive,
    )
    # 已有存活持有者时应跳过重复 icacls 设置
    assert set_calls == [(workspace, "Low")]

    # 1001 先结束，但 1002 仍在运行，不能提前恢复 Medium
    restored_first = release_integrity_label(
        workspace,
        pid=1001,
        restore_fn=lambda p: restore_calls.append(p),
        alive_fn=lambda pid: pid in alive,
    )
    assert restored_first is False
    assert restore_calls == []

    # 父进程此时触发 restore_labels 也不应踩踏仍在运行的 1002
    restore_labels(
        [workspace],
        restore_fn=lambda p: restore_calls.append(p),
        alive_fn=lambda pid: pid in alive,
    )
    assert restore_calls == []

    # 1002 结束后归零，立即恢复 Medium
    restored_second = release_integrity_label(
        workspace,
        pid=1002,
        restore_fn=lambda p: restore_calls.append(p),
        alive_fn=lambda pid: pid in alive,
    )
    assert restored_second is True
    assert restore_calls == [workspace]


def test_windows_il_restore_prunes_dead_pids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_WIN_IL_REF_DIR", str(tmp_path / "refs"))
    workspace = tmp_path / "ws"
    workspace.mkdir()

    alive = {2001}
    acquire_integrity_label(
        workspace,
        pid=2001,
        set_fn=lambda _p, _lvl: None,
        get_fn=lambda _p: "Medium",
        alive_fn=lambda pid: pid in alive,
    )
    # 模拟 2001 被超时 taskkill 强杀
    alive.clear()
    restored: list[Path] = []
    restore_labels(
        [workspace],
        restore_fn=lambda p: restored.append(p),
        alive_fn=lambda pid: pid in alive,
    )
    assert restored == [workspace]


def test_restore_windows_labels_includes_granted_roots_in_readonly(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    granted = tmp_path / "granted"
    granted.mkdir()

    policy = SandboxExecutionPolicy(
        mode=SandboxMode.READ_ONLY,
        workspace_root=ws,
        granted_writable_roots=(granted,),
    )
    ctx = ToolContext(root=ws, policy=policy)
    captured: list[list[Path]] = []
    with patch(
        "xsgent.agent.sandbox_windows_exec.restore_labels",
        side_effect=lambda roots: captured.append(list(roots)),
    ):
        _restore_windows_labels(ctx)
    assert captured == [[granted.resolve()]]


def test_is_blocked_grant_dir_blocks_windows_system_dirs() -> None:
    assert _is_blocked_grant_dir(Path("/etc")) is True
    assert _is_blocked_grant_dir(Path(r"C:\Windows")) is True
    assert _is_blocked_grant_dir(Path(r"c:\windows\System32")) is True
    assert _is_blocked_grant_dir(Path(r"C:\Program Files")) is True
    assert _is_blocked_grant_dir(Path(r"C:\ProgramData")) is True
    assert _is_blocked_grant_dir(Path(r"D:\Users")) is True
    assert _is_blocked_grant_dir(Path(r"C:\work\myproj")) is False


def test_is_long_verify_command_handles_windows_backslashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("xsgent.agent.tools.IS_WINDOWS", True)
    assert _is_long_verify_command(r".venv\Scripts\pytest.exe tests\test_config.py") is True


def test_resolve_browser_command_windows() -> None:
    with patch("xsgent.extensions.builtin.browser.shutil.which", return_value=r"C:\node\npx.cmd"):
        assert _resolve_browser_command("npx", is_windows=True) == r"C:\node\npx.cmd"
    with patch("xsgent.extensions.builtin.browser.shutil.which", return_value=None):
        assert _resolve_browser_command("npx", is_windows=True) == "npx.cmd"
    assert _resolve_browser_command("npx", is_windows=False) == "npx"


def test_toolchain_runner_decode_windows_oem_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tc_runner, "IS_WINDOWS", True)
    monkeypatch.setattr(tc_runner, "_windows_oem_encoding", lambda: "cp936")
    raw = "拒绝访问".encode("cp936")
    assert tc_runner._decode(raw) == "拒绝访问"


def test_validate_folder_name_blocks_windows_invalid_and_reserved() -> None:
    validate_folder_name("normal_folder-01")
    validate_folder_name("测试目录")

    bad_names = (
        "a:b", "a*b", "a?b", 'a"b', "a<b", "a>b", "a|b",
        "trailing ", "trailing.", "CON", "nul", "COM1.txt", "lpt9",
    )
    for bad in bad_names:
        with pytest.raises(HubError):
            validate_folder_name(bad)


def test_default_windows_shell_prefers_pwsh() -> None:
    def fake_which(name: str) -> str | None:
        if name == "pwsh.exe":
            return r"C:\Program Files\PowerShell\7\pwsh.exe"
        return None

    with patch("xsgent.terminal.shutil.which", side_effect=fake_which):
        assert _default_windows_shell() == r"C:\Program Files\PowerShell\7\pwsh.exe"


def test_nsis_script_has_path_section_and_repo_url() -> None:
    nsi = Path("packaging/windows/xsgent.nsi").read_text(encoding="utf-8")
    assert "https://github.com/MGter/xStreamGent" in nsi
    assert "SEC_PATH" in nsi
    assert "WM_SETTINGCHANGE" in nsi
    assert 'ReadRegStr $0 HKCU "Environment" "Path"' in nsi


def test_branch_recovery_lock_raises_when_not_acquired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    from xsgent.app import branch_recovery

    @contextlib.contextmanager
    def fake_hold_io_lock(*_args: object, **_kwargs: object):
        yield False

    monkeypatch.setattr("xsgent.agent.storage.locks.hold_io_lock", fake_hold_io_lock)
    with pytest.raises(OSError, match="锁"), branch_recovery._recovery_lock(tmp_path):
        pass


def test_desktop_service_log_rotation_ignores_windows_lock_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.desktop import service as desktop_service

    svc = desktop_service.DesktopService(home=tmp_path, cwd=tmp_path)
    log_path = svc.log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_bytes(b"a" * (5 * 1024 * 1024 + 10))

    class FakeProc:
        pid = 43210

    captured: dict[str, object] = {}

    def fake_popen(cmd: list[str], **kwargs: object) -> FakeProc:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(desktop_service.subprocess, "Popen", fake_popen)

    orig_replace = Path.replace

    def flaky_replace(self: Path, target: Path) -> Path:
        if self == log_path:
            raise PermissionError("file in use")
        return orig_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    monkeypatch.setattr(svc, "_wait_ready", lambda _proc, _port, _log, _inst: 43210)
    monkeypatch.setattr(desktop_service, "write_state", lambda _state, _home: None)

    endpoint = svc._start(18765)
    assert endpoint.port == 18765
    assert captured["cmd"]


def test_remote_windows_editor_argv_and_askpass_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    from xsgent.remote import client as remote_client
    from xsgent.remote.target import RemoteTarget

    ws = remote_client.RemoteWorkspace(
        RemoteTarget.parse("me@winbox:C:/work/my app"),
        password="secret",
    )
    ws._platform = "windows"
    argv = ws.editor_argv(Path(r"C:\work\my app\demo.py"))
    assert argv[0] == "ssh" and "-t" in argv
    assert "-EncodedCommand" in argv[-1]
    encoded = argv[-1].split("-EncodedCommand", 1)[1].strip()
    decoded = base64.b64decode(encoded).decode("utf-16le")
    assert "Set-Location -LiteralPath" in decoded
    assert r"C:\work\my app" in decoded
    assert "demo.py" in decoded

    monkeypatch.setattr(remote_client, "_is_windows", lambda: True)
    try:
        env = ws.ssh_env()
        askpass = Path(env["SSH_ASKPASS"])
        content = askpass.read_text(encoding="utf-8")
        assert "chcp 65001 >nul" in content
        assert b"\r\r\n" not in askpass.read_bytes()
    finally:
        if ws._askpass_dir is not None:
            ws._askpass_dir.cleanup()


def test_rmtree_with_retry_recovers_from_transient_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent import sandbox_windows_exec

    target = tmp_path / "temp_sandbox"
    target.mkdir()
    (target / "f.txt").write_text("hi", encoding="utf-8")

    attempts = 0
    real_rmtree = sandbox_windows_exec.shutil.rmtree

    def flaky_rmtree(path: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("handle still closing")
        real_rmtree(path)

    monkeypatch.setattr(sandbox_windows_exec.shutil, "rmtree", flaky_rmtree)
    monkeypatch.setattr(sandbox_windows_exec.time, "sleep", lambda _s: None)
    sandbox_windows_exec._rmtree_with_retry(target, attempts=4, delay=0.0)
    assert attempts == 3
    assert not target.exists()


def test_winconsole_pid_alive_access_denied_and_lock_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    import sys
    import types

    from xsgent import winconsole

    calls: list[tuple[str, tuple[object, ...]]] = []

    class FakeKernel32:
        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            calls.append(("OpenProcess", (access, inherit, pid)))
            return 0

        def CloseHandle(self, handle: int) -> bool:
            calls.append(("CloseHandle", (handle,)))
            return True

        def LockFileEx(
            self, handle: int, flags: int, reserved: int, low: int, high: int, overlapped: object
        ) -> bool:
            calls.append(("LockFileEx", (handle, flags, reserved, low, high)))
            return True

        def UnlockFileEx(
            self, handle: int, reserved: int, low: int, high: int, overlapped: object
        ) -> bool:
            calls.append(("UnlockFileEx", (handle, reserved, low, high)))
            return True

    fake_k32 = FakeKernel32()
    monkeypatch.setattr(winconsole.os, "name", "nt")
    monkeypatch.setattr(winconsole, "_win_kernel32", lambda: fake_k32)
    monkeypatch.setattr(ctypes, "set_last_error", lambda _e: None, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)

    # ERROR_ACCESS_DENIED (5) 应视为进程存活
    assert winconsole.win_pid_alive(999999) is True

    monkeypatch.setattr(ctypes, "get_last_error", lambda: 87, raising=False)
    assert winconsole.win_pid_alive(999999) is False

    fake_msvcrt = types.ModuleType("msvcrt")
    fake_msvcrt.get_osfhandle = lambda fd: fd + 100  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)

    assert winconsole.win_lock_file(7, exclusive=True, blocking=True) is True
    assert winconsole.win_lock_file(7, exclusive=False, blocking=False) is True
    winconsole.win_unlock_file(7)

    lock_calls = [args for name, args in calls if name == "LockFileEx"]
    assert lock_calls[0] == (107, 0x00000002, 0, 1, 0)
    assert lock_calls[1] == (107, 0x00000001, 0, 1, 0)
    assert any(name == "UnlockFileEx" and args == (107, 0, 1, 0) for name, args in calls)
