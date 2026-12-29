"""Windows 受限令牌沙箱的集成测试（仅在 Windows 上运行）。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import (
    SandboxExecutionPolicy,
    SandboxUnavailable,
    reset_sandbox_probe_cache,
    select_sandbox_provider,
)
from xsgent.agent.tools import ToolError, build_default_registry

if sys.platform != "win32":
    pytest.skip("Windows 受限令牌沙箱仅在 Windows 上运行", allow_module_level=True)

# 导入时会加载 advapi32，必须先完成平台判断。
from xsgent.agent.sandbox_windows import (
    WindowsRestrictedTokenProvider,
    probe_windows_sandbox,
)


@pytest.fixture
def win_workspace() -> Iterator[tuple[Path, Path]]:
    """在系统临时目录下创建普通 ACL 的工作区和外部目录。

    不用 ``tempfile.mkdtemp``：它给目录加只有 OWNER RIGHTS 的受限 ACL，
    受限令牌的普通检查会失败；这里用 ``Path.mkdir`` 继承父目录的正常 ACL。
    """
    base = Path(tempfile.gettempdir()) / f"xsgent-win-test-{uuid.uuid4().hex[:10]}"
    base.mkdir()
    workspace = base / "ws"
    workspace.mkdir()
    try:
        yield base, workspace
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _policy(
    workspace: Path,
    mode: SandboxMode = SandboxMode.WORKSPACE_WRITE,
    *,
    additional_writable_roots: tuple[Path, ...] = (),
) -> SandboxExecutionPolicy:
    return SandboxExecutionPolicy(
        mode=mode,
        workspace_root=workspace,
        additional_writable_roots=additional_writable_roots,
    )


def _has_low_label(path: Path) -> bool:
    """检查文件是否还带着 Low 完整性标签（英文或中文系统输出）。"""
    completed = subprocess.run(["icacls", str(path)], capture_output=True, check=False)
    text = completed.stdout.decode("mbcs", "replace")
    return "Low Mandatory Level" in text or "低强制级别" in text


def test_windows_provider_is_selected_on_windows() -> None:
    """Windows 上探测并返回受限令牌后端。"""
    assert probe_windows_sandbox() is True
    reset_sandbox_probe_cache()
    try:
        provider = select_sandbox_provider()
    finally:
        reset_sandbox_probe_cache()
    assert isinstance(provider, WindowsRestrictedTokenProvider)
    backend = provider.describe()
    assert backend is not None
    assert backend.name == "windows-acl"
    assert backend.enforcement == "partial"


def test_provider_confines_and_danger_passthrough(win_workspace: tuple[Path, Path]) -> None:
    """confine 包装出 helper 调用；danger 模式原样返回。"""
    _, workspace = win_workspace
    provider = WindowsRestrictedTokenProvider()
    argv = ["cmd.exe", "/d", "/s", "/c", "echo hi"]
    confined = provider.confine(argv, _policy(workspace))
    assert confined.argv[1:3] == ["-m", "xsgent.agent.sandbox_windows_exec"]
    assert "--mode" in confined.argv and "workspace-write" in confined.argv
    assert confined.argv[-len(argv) :] == argv

    danger = provider.confine(argv, _policy(workspace, mode=SandboxMode.DANGER_FULL_ACCESS))
    assert danger.argv == argv
    assert danger.enforcement == "none"


def test_restricted_child_separates_streams(win_workspace: tuple[Path, Path]) -> None:
    """直接捕获 helper 的两条管道，防止受限子进程标准流对调。"""
    _, workspace = win_workspace
    argv = ["cmd.exe", "/d", "/s", "/c", "echo out & echo err 1>&2"]
    confined = WindowsRestrictedTokenProvider().confine(argv, _policy(workspace))
    result = subprocess.run(
        confined.argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=True
    )
    assert result.stdout.strip() == b"out"
    assert result.stderr.strip() == b"err"


def test_provider_rejects_missing_workspace(tmp_path: Path) -> None:
    """工作区不存在时在启动前就报不可用，而不是静默放行。"""
    provider = WindowsRestrictedTokenProvider()
    with pytest.raises(SandboxUnavailable, match="工作区不存在"):
        provider.confine(["cmd.exe", "/c", "echo hi"], _policy(tmp_path / "missing"))


async def test_workspace_write_allows_inside_and_blocks_outside(
    win_workspace: tuple[Path, Path],
) -> None:
    """workspace-write：工作区内可新建/覆盖，越界写入和删除被拒绝。"""
    base, workspace = win_workspace
    (workspace / "existing.txt").write_text("old", encoding="utf-8")
    outside = base / "outside.txt"
    outside.write_text("out", encoding="utf-8")
    registry = build_default_registry(workspace, provider=WindowsRestrictedTokenProvider())

    created = await registry.execute(
        "run_command", json.dumps({"command": "echo inside>inside.txt & type inside.txt"})
    )
    assert created.startswith("退出码：0")
    assert "inside" in created
    assert (workspace / "inside.txt").read_text(encoding="utf-8").strip() == "inside"

    overwritten = await registry.execute(
        "run_command",
        json.dumps({"command": "echo new>existing.txt & type existing.txt"}),
    )
    assert overwritten.startswith("退出码：0")
    assert "new" in overwritten
    assert (workspace / "existing.txt").read_text(encoding="utf-8").strip() == "new"

    with pytest.raises(ToolError, match="command-write-denied under workspace-write"):
        await registry.execute("run_command", json.dumps({"command": f'echo bad>"{outside}"'}))
    assert outside.read_text(encoding="utf-8") == "out"

    # cmd 的 del 拒绝时退出码仍是 0，但文件必须还在且输出里有拒绝提示
    deleted = await registry.execute("run_command", json.dumps({"command": f'del "{outside}"'}))
    assert outside.exists()
    assert outside.read_text(encoding="utf-8") == "out"
    assert ("拒绝访问" in deleted) or ("access is denied" in deleted.casefold())

    # 沙箱目录标签已恢复为 Medium
    assert not _has_low_label(workspace / "existing.txt")


async def test_read_only_runs_command_but_blocks_writes(
    win_workspace: tuple[Path, Path],
) -> None:
    """read-only：命令可执行，工作区与外部写入都被拒绝。"""
    base, workspace = win_workspace
    outside = base / "outside.txt"
    outside.write_text("out", encoding="utf-8")
    registry = build_default_registry(workspace, provider=WindowsRestrictedTokenProvider())
    policy = _policy(workspace, mode=SandboxMode.READ_ONLY)

    ok = await registry.execute("run_command", json.dumps({"command": "echo ok"}), policy=policy)
    assert ok.startswith("退出码：0")
    assert "ok" in ok

    with pytest.raises(ToolError, match="command-write-denied under read-only"):
        await registry.execute(
            "run_command", json.dumps({"command": "echo x>blocked.txt"}), policy=policy
        )
    assert not (workspace / "blocked.txt").exists()

    with pytest.raises(ToolError, match="command-write-denied under read-only"):
        await registry.execute(
            "run_command",
            json.dumps({"command": f'echo x>"{outside}"'}),
            policy=policy,
        )
    assert outside.read_text(encoding="utf-8") == "out"


async def test_additional_writable_root_is_allowed(
    win_workspace: tuple[Path, Path],
) -> None:
    """workspace-write 下额外可写根内可以写入，普通工作区外仍被拒绝。"""
    base, workspace = win_workspace
    extra = base / "extra"
    extra.mkdir()
    registry = build_default_registry(workspace, provider=WindowsRestrictedTokenProvider())
    policy = _policy(workspace, additional_writable_roots=(extra,))

    result = await registry.execute(
        "run_command",
        json.dumps({"command": f'echo e>"{extra / "a.txt"}" & type "{extra / "a.txt"}"'}),
        policy=policy,
    )
    assert result.startswith("退出码：0")
    assert (extra / "a.txt").read_text(encoding="utf-8").strip() == "e"


async def test_private_temp_dir_is_writable_and_cleaned(
    win_workspace: tuple[Path, Path],
) -> None:
    """子进程看到私有 TMP/TEMP，可写且命令结束后目录被清理。"""
    _, workspace = win_workspace
    registry = build_default_registry(workspace, provider=WindowsRestrictedTokenProvider())

    result = await registry.execute("run_command", json.dumps({"command": "echo %TEMP%"}))
    match = re.search(r"([A-Za-z]:\\[^\r\n]*xsgent-sbx-[^\r\n]+)", result)
    assert match is not None, result
    temp_path = Path(match.group(1).strip())
    assert not temp_path.exists()

    wrote = await registry.execute(
        "run_command", json.dumps({"command": 'echo t>"%TEMP%\\x.txt" & type "%TEMP%\\x.txt"'})
    )
    assert wrote.startswith("退出码：0")
    assert "t" in wrote.splitlines()[-1]


async def test_timeout_terminates_tree_via_helper(
    win_workspace: tuple[Path, Path],
) -> None:
    """经过 Windows helper 包装的命令超时后也会被终止。"""
    _, workspace = win_workspace
    (workspace / "existing.txt").write_text("old", encoding="utf-8")
    registry = build_default_registry(
        workspace, command_timeout=0.3, provider=WindowsRestrictedTokenProvider()
    )

    start = time.monotonic()
    with pytest.raises(ToolError, match="超时"):
        await registry.execute("run_command", json.dumps({"command": "ping -n 6 127.0.0.1 >nul"}))
    assert time.monotonic() - start < 3
    # helper 被强杀后父进程要把 Low 标签恢复回去
    assert not _has_low_label(workspace / "existing.txt")


async def test_helper_failure_reports_runner_failure(win_workspace: tuple[Path, Path]) -> None:
    """helper 初始化失败时输出固定前缀并以 125 退出，供 provider 识别为 runner 失败。"""
    _, workspace = win_workspace
    argv = [
        sys.executable,
        "-m",
        "xsgent.agent.sandbox_windows_exec",
        "--mode",
        "workspace-write",
        "--workspace",
        str(workspace / "missing"),
        "--",
        "cmd.exe",
        "/d",
        "/s",
        "/c",
        "echo hi",
    ]
    completed = subprocess.run(argv, capture_output=True, check=False)
    assert completed.returncode == 125
    output = (completed.stdout + completed.stderr).decode("mbcs", "replace")
    assert "xsgent-sandbox: " in output


def test_restricted_child_does_not_inherit_extra_helper_handle(
    win_workspace: tuple[Path, Path],
) -> None:
    """显式给 helper 一个额外可继承事件句柄，受限子进程不得继承该能力。"""
    import ctypes
    import os
    from ctypes import wintypes

    _, workspace = win_workspace
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    extra = kernel.CreateEventW(None, True, False, None)
    assert extra
    try:
        os.set_handle_inheritable(extra, True)  # pyright: ignore[reportAttributeAccessIssue]
        startup = subprocess.STARTUPINFO()  # pyright: ignore[reportAttributeAccessIssue]
        startup.lpAttributeList = {"handle_list": [extra]}
        code = (
            "import ctypes,sys; from ctypes import wintypes; "
            "k=ctypes.WinDLL('kernel32',use_last_error=True); "
            "k.SetEvent.argtypes=[wintypes.HANDLE]; "
            "k.SetEvent.restype=wintypes.BOOL; "
            "k.SetEvent(int(sys.argv[1])); print('child-ran')"
        )
        argv = [sys.executable, "-c", code, str(extra)]
        confined = WindowsRestrictedTokenProvider().confine(argv, _policy(workspace))
        result = subprocess.run(
            confined.argv,
            startupinfo=startup,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=True,
        )
        assert b"child-ran" in result.stdout
        assert kernel.WaitForSingleObject(extra, 0) == 0x102  # WAIT_TIMEOUT: 未被子进程置位
    finally:
        kernel.CloseHandle(extra)
