"""系统提示词的单元测试：每种权限状态都要在提示词里说清楚。"""

from __future__ import annotations

import os

import pytest

import xsgent.prompt as prompt_module
from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
from xsgent.agent.sandbox_linux import SandboxBackend
from xsgent.prompt import build_system_prompt


def test_prompt_mentions_each_sandbox_mode() -> None:
    """不同沙箱模式生成不同的说明，模型才能知道当前能做什么。"""
    read_only = build_system_prompt(PermissionState(SandboxMode.READ_ONLY))
    assert "sandbox=read-only" in read_only
    assert "write_file is denied" in read_only
    assert "run_command may run" in read_only

    workspace = build_system_prompt(PermissionState(SandboxMode.WORKSPACE_WRITE))
    assert "sandbox=workspace-write" in workspace
    assert "run without approval" in workspace
    assert "sandbox_permissions" in workspace

    danger = build_system_prompt(
        PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.NEVER)
    )
    assert "sandbox=danger-full-access" in danger
    assert "outside the workspace root" in danger

    # 三份提示词都以同一段基础说明开头，但彼此不同
    assert read_only.startswith(workspace.split("\n")[0])
    assert len({read_only, workspace, danger}) == 3


def test_prompt_explains_sandbox_limits_and_tmp_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提示词要说明 bwrap/Landlock 的 /tmp 差异、读写边界与网络不在沙箱范围。"""
    monkeypatch.setattr(prompt_module, "_is_windows", lambda: False)
    workspace = build_system_prompt(PermissionState(SandboxMode.WORKSPACE_WRITE))
    assert "bwrap" in workspace and "Landlock" in workspace
    assert "private tmpfs" in workspace
    assert "read_file covers the active workspace" in workspace
    assert "session-authorized read-only attachment roots" in workspace
    assert "do not bypass path denials" in workspace
    assert "network access is not sandboxed" in workspace

    read_only = build_system_prompt(PermissionState(SandboxMode.READ_ONLY))
    assert "including /tmp" in read_only
    assert "network access is not sandboxed" in read_only


def test_prompt_mentions_auto_preset_reviewer() -> None:
    """auto 预设（danger+ask）提示词要说明 LLM 评审分档与 fail-closed，不谎称跳过审批。"""
    state = PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.ASK)
    prompt = build_system_prompt(state)
    assert "preset=auto" in prompt
    assert "LLM reviewer" in prompt
    assert "fail closed" in prompt
    assert "approvals are skipped" not in prompt


def test_prompt_mentions_never_approval_policy() -> None:
    """workspace-write + never 这种自定义组合要说明审批请求会被自动拒绝。"""
    state = PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER)
    prompt = build_system_prompt(state)
    assert "preset=custom" in prompt
    assert "approval=never" in prompt
    assert "rejected automatically" in prompt


def test_prompt_uses_custom_names() -> None:
    """基础提示词里使用会话的助手和用户名。"""
    prompt = build_system_prompt(PermissionState(), agent_name="xSgent", user_name="用户A")
    assert prompt.startswith("You are xSgent")
    assert "用户A" in prompt


def test_prompt_reports_sandbox_backend_or_fail_closed() -> None:
    """运行期要告诉模型沙箱后端是否可用；不可用时说明命令会 fail-closed。"""
    state = PermissionState(SandboxMode.WORKSPACE_WRITE)
    unavailable = build_system_prompt(state, sandbox_backend=None)
    assert "No OS sandbox backend is available" in unavailable
    assert "fail closed" in unavailable

    backend = SandboxBackend("landlock", "partial", detail="ABI 1")
    available = build_system_prompt(state, sandbox_backend=backend)
    assert "landlock" in available
    assert "ABI 1" in available
    assert "enforcement=partial" in available


def test_prompt_mentions_platform_shell() -> None:
    """提示词要告诉模型 run_command 使用的 shell 方言。"""
    prompt = build_system_prompt(PermissionState())
    expected = "cmd.exe /c" if os.name == "nt" else "bash -c"
    assert expected in prompt


def test_prompt_windows_uses_windows_shell_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 提示词不出现 /tmp、bash 工具或 cron/systemd 等 POSIX 文案。"""
    monkeypatch.setattr(prompt_module, "_is_windows", lambda: True)
    prompt = build_system_prompt(PermissionState(SandboxMode.WORKSPACE_WRITE))
    assert "cmd.exe /c" in prompt
    assert "private temp directory" in prompt
    assert "type, dir, findstr" in prompt
    assert "dir /s" in prompt
    assert "Windows Task Scheduler" in prompt
    assert "/tmp" not in prompt
    assert "bash" not in prompt
    assert "sed/cat/head/tail/grep/find/ls" not in prompt
    assert "find /" not in prompt
    assert "cron or systemd timer" not in prompt


def test_prompt_posix_uses_posix_shell_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX 提示词继续使用 bash 与 /tmp 说明，不混入 Windows 文案。"""
    monkeypatch.setattr(prompt_module, "_is_windows", lambda: False)
    prompt = build_system_prompt(PermissionState(SandboxMode.WORKSPACE_WRITE))
    assert "bash -c" in prompt
    assert "workspace and /tmp" in prompt
    assert "sed/cat/head/tail/grep/find/ls" in prompt
    assert "cron or systemd timer" in prompt
    assert "cmd.exe" not in prompt
    assert "private temp directory" not in prompt


def test_prompt_orders_stable_sections_before_volatile_ones() -> None:
    """稳定片段在前、易变片段在后：基础 → 项目 → 人设 → 扩展 → 环境 → 权限 → 目标。"""
    prompt = build_system_prompt(
        PermissionState(),
        project_note="\n\n# Project instructions\nP",
        persona_note="\n\n# Persona\nS",
        extension_notes=["E"],
        environment_note="\n\n# Environment\nV",
        goal_note="\n\n# Goal\nG",
    )
    order = [
        "# How to work",
        "# Project instructions",
        "# Persona",
        "# Extensions",
        "# Environment",
        "# Permissions",
        "# Goal",
    ]
    positions = [prompt.index(marker) for marker in order]
    assert positions == sorted(positions)
    assert "edit_file" in prompt and "grep" in prompt and "todo_write" in prompt
    assert "standalone turn" in prompt
    assert "Batch independent read-only lookups" in prompt


def test_prompt_requires_parallel_verification_on_multicore_hosts() -> None:
    """验证提示词默认要求多核并行，避免 pytest 和 Pyright 退化到单核。"""
    prompt = build_system_prompt(PermissionState())
    assert "pytest -n auto" in prompt
    assert "Pyright" in prompt and "--threads" in prompt
