"""权限预设与权限状态的单元测试。"""

from __future__ import annotations

import pytest

from xsgent.agent.permissions import (
    PRESETS,
    ApprovalPolicy,
    PermissionDecision,
    PermissionState,
    Preset,
    SandboxMode,
    confines_to_workspace,
    decide_permission,
    effective_child_permission,
    is_wider_mode,
)


def test_preset_values_and_mapping() -> None:
    """预设名就是命令行里使用的字符串，每个预设打包两条轴（含实验性 auto）。"""
    assert list(PRESETS) == ["read-only", "workspace-write", "danger-full-access", "auto"]
    assert PRESETS["auto"] == Preset("auto", SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.ASK)
    assert PermissionState.from_preset("read-only") == PermissionState(
        SandboxMode.READ_ONLY, ApprovalPolicy.ASK
    )
    assert PermissionState.from_preset("workspace-write") == PermissionState(
        SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ASK
    )
    assert PermissionState.from_preset("danger-full-access") == PermissionState(
        SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.NEVER
    )
    assert PermissionState.from_preset("auto") == PermissionState(
        SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.ASK
    )


def test_preset_name_is_derived_from_axes() -> None:
    """当前预设名由两条轴推导；danger+ask 是 auto，不匹配任何预设时是 custom。"""
    assert PermissionState().preset_name == "workspace-write"
    assert PermissionState(SandboxMode.READ_ONLY).preset_name == "read-only"
    assert (
        PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER).preset_name == "custom"
    )
    assert PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER).preset_name == "custom"
    assert PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.ASK).preset_name == "auto"
    assert PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.ASK).describe() == (
        "auto"
    )
    assert (
        PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.NEVER).preset_name
        == "danger-full-access"
    )


def test_unknown_preset_raises() -> None:
    """未知预设名明确报错。"""
    with pytest.raises(ValueError, match="未知权限预设"):
        PermissionState.from_preset("no-such-preset")


def test_read_only_denies_side_effects() -> None:
    """只读模式：write_file 拒绝；命令仍放行，由沙箱拒绝写入。"""
    state = PermissionState(SandboxMode.READ_ONLY)
    assert decide_permission(state, tool_name="read_file") is PermissionDecision.ALLOW
    assert decide_permission(state, tool_name="run_command") is PermissionDecision.ALLOW
    for name in ("write_file", "edit_file", "multi_edit"):
        assert decide_permission(state, tool_name=name) is PermissionDecision.DENY


def test_workspace_write_allows_sandboxed_tools() -> None:
    """工作区模式：普通读写和命令都放行，越权由沙箱和升权审批处理。"""
    state = PermissionState(SandboxMode.WORKSPACE_WRITE)
    for name in ("read_file", "write_file", "run_command"):
        assert decide_permission(state, tool_name=name) is PermissionDecision.ALLOW


def test_danger_full_access_allows_everything() -> None:
    """危险模式：不管有没有副作用，全部直接放行。"""
    state = PermissionState(SandboxMode.DANGER_FULL_ACCESS)
    for name in ("read_file", "write_file", "run_command"):
        assert decide_permission(state, tool_name=name) is PermissionDecision.ALLOW


def test_confinement_by_sandbox_mode() -> None:
    """只有危险模式不限制文件路径；另外两档都限制在工作目录内。"""
    assert confines_to_workspace(PermissionState(SandboxMode.READ_ONLY)) is True
    assert confines_to_workspace(PermissionState(SandboxMode.WORKSPACE_WRITE)) is True
    assert confines_to_workspace(PermissionState(SandboxMode.DANGER_FULL_ACCESS)) is False


def test_mode_widening_order() -> None:
    """升权只能朝更宽的模式，同档或更窄都是 no-op。"""
    assert is_wider_mode(SandboxMode.WORKSPACE_WRITE, SandboxMode.READ_ONLY)
    assert is_wider_mode(SandboxMode.DANGER_FULL_ACCESS, SandboxMode.READ_ONLY)
    assert is_wider_mode(SandboxMode.DANGER_FULL_ACCESS, SandboxMode.WORKSPACE_WRITE)
    assert not is_wider_mode(SandboxMode.READ_ONLY, SandboxMode.READ_ONLY)
    assert not is_wider_mode(SandboxMode.READ_ONLY, SandboxMode.WORKSPACE_WRITE)
    assert is_wider_mode(SandboxMode.DANGER_FULL_ACCESS, SandboxMode.WORKSPACE_WRITE)
    assert not is_wider_mode(SandboxMode.WORKSPACE_WRITE, SandboxMode.DANGER_FULL_ACCESS)


def test_effective_child_permission_clamps_without_deadlock() -> None:
    """只读上限收紧更宽父权限时避免保留 never 形成死锁；其余情况保持原策略。"""
    danger = PermissionState.from_preset("danger-full-access")
    workspace = PermissionState.from_preset("workspace-write")
    ro_never = PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER)
    ws_never = PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER)

    # 无 cap 直接透传
    assert effective_child_permission(danger) == danger
    assert effective_child_permission(workspace) == workspace

    # 更宽策略 + READ_ONLY 上限：若父级 approval=never，收紧为 ASK 避免死锁
    assert effective_child_permission(danger, sandbox_cap=SandboxMode.READ_ONLY) == PermissionState(
        SandboxMode.READ_ONLY, ApprovalPolicy.ASK
    )
    assert effective_child_permission(
        ws_never, sandbox_cap=SandboxMode.READ_ONLY
    ) == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)
    assert effective_child_permission(
        workspace, sandbox_cap=SandboxMode.READ_ONLY
    ) == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)

    # 父级本就是 READ_ONLY（不比上限更宽）：原样返回，包括 custom(read-only, never)
    assert effective_child_permission(ro_never, sandbox_cap=SandboxMode.READ_ONLY) == ro_never

    # 收紧到 WORKSPACE_WRITE（非 READ_ONLY）：保留父级 approval
    assert effective_child_permission(
        danger, sandbox_cap=SandboxMode.WORKSPACE_WRITE
    ) == PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER)
