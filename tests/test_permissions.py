"""权限预设的单元测试：三档预设各自允许 / 询问 / 拒绝什么。"""

from __future__ import annotations

from gent.agent.permissions import (
    PermissionDecision,
    PermissionMode,
    confines_to_workspace,
    decide_permission,
)


def test_permission_mode_values() -> None:
    """预设名就是命令行里使用的字符串。"""
    assert [mode.value for mode in PermissionMode] == [
        "read-only",
        "workspace-write",
        "danger-full-access",
    ]


def test_read_only_denies_side_effects() -> None:
    """只读模式：无副作用的读操作放行，有副作用的操作直接拒绝，不询问。"""
    assert (
        decide_permission(PermissionMode.READ_ONLY, requires_approval=False)
        is PermissionDecision.ALLOW
    )
    assert (
        decide_permission(PermissionMode.READ_ONLY, requires_approval=True)
        is PermissionDecision.DENY
    )


def test_workspace_write_asks_for_side_effects() -> None:
    """默认模式：读操作放行，写/执行类操作每次询问用户。"""
    assert (
        decide_permission(PermissionMode.WORKSPACE_WRITE, requires_approval=False)
        is PermissionDecision.ALLOW
    )
    assert (
        decide_permission(PermissionMode.WORKSPACE_WRITE, requires_approval=True)
        is PermissionDecision.ASK
    )


def test_danger_full_access_allows_everything() -> None:
    """危险模式：不管有没有副作用，全部直接放行。"""
    assert (
        decide_permission(PermissionMode.DANGER_FULL_ACCESS, requires_approval=False)
        is PermissionDecision.ALLOW
    )
    assert (
        decide_permission(PermissionMode.DANGER_FULL_ACCESS, requires_approval=True)
        is PermissionDecision.ALLOW
    )


def test_confinement_by_mode() -> None:
    """只有危险模式不限制文件路径；另外两档都限制在工作目录内。"""
    assert confines_to_workspace(PermissionMode.READ_ONLY) is True
    assert confines_to_workspace(PermissionMode.WORKSPACE_WRITE) is True
    assert confines_to_workspace(PermissionMode.DANGER_FULL_ACCESS) is False
