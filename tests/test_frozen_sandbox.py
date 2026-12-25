"""跨平台验证 Windows 沙箱参数构造和可写根检查。"""

import sys
from pathlib import Path

import pytest

from xsgent.agent import sandbox_windows_exec as helper
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy, SandboxUnavailable
from xsgent.agent.sandbox_windows import WindowsRestrictedTokenProvider


def test_provider_uses_desktop_exe_when_frozen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Program Files\xSgent\xSgent.exe")
    argv = ["cmd.exe", "/d", "/s", "/c", "echo hi"]
    policy = SandboxExecutionPolicy(SandboxMode.WORKSPACE_WRITE, tmp_path)
    confined = WindowsRestrictedTokenProvider().confine(argv, policy)
    assert confined.argv[:2] == [sys.executable, "--sandbox-helper"]
    assert "-m" not in confined.argv
    assert confined.argv[-len(argv) :] == argv


def test_reject_junction_before_resolve_and_acl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(Path, "is_junction", lambda self: True)
    policy = SandboxExecutionPolicy(SandboxMode.WORKSPACE_WRITE, tmp_path)
    with pytest.raises(SandboxUnavailable, match="目录联接"):
        WindowsRestrictedTokenProvider().confine(["cmd.exe"], policy)
    with pytest.raises(helper._SetupError, match="目录联接"):
        helper._validate_root(tmp_path)
    with pytest.raises(helper._SetupError, match="目录联接"):
        helper._grant_write_ace(tmp_path, 0)
