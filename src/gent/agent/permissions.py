"""工具权限预设。

仿照 DSH 的思路，把“沙箱范围”和“审批策略”两条轴打包成面向用户的预设：

- read-only：只允许读；写文件和执行命令一律拒绝，不询问；
- workspace-write（默认）：读文件放行；写文件/执行命令每次询问；
  文件工具只能访问工作目录（--cwd）内的路径；
- danger-full-access：跳过所有审批；文件工具可以访问工作目录外的路径。

工具本身只声明“这个操作是否有副作用”（requires_approval），
权限模块负责决定当前模式下这次调用是 ALLOW / ASK / DENY。
"""

from __future__ import annotations

from enum import StrEnum  # 字符串枚举：值可直接当命令行字符串用


class PermissionMode(StrEnum):
    """面向用户的权限预设名。"""

    READ_ONLY = "read-only"  # 只读：写文件和执行命令都拒绝
    WORKSPACE_WRITE = "workspace-write"  # 默认：工作目录内可读写，写/执行需审批
    DANGER_FULL_ACCESS = "danger-full-access"  # 危险：不限制路径、不审批


class PermissionDecision(StrEnum):
    """一次工具调用该怎么处理。"""

    ALLOW = "allow"  # 直接执行
    ASK = "ask"  # 先问用户（y/n）
    DENY = "deny"  # 不执行，也不询问


def decide_permission(
    mode: PermissionMode,
    *,
    requires_approval: bool,
) -> PermissionDecision:
    """根据权限模式以及工具是否需要审批，决定这次调用的处理方式。"""
    if mode is PermissionMode.DANGER_FULL_ACCESS:
        # 危险模式：跳过所有审批
        return PermissionDecision.ALLOW
    if mode is PermissionMode.READ_ONLY:
        # 只读模式：有副作用的工具直接拒绝；读操作放行
        return PermissionDecision.DENY if requires_approval else PermissionDecision.ALLOW
    # workspace-write（默认）：有副作用的工具每次询问，读操作放行
    return PermissionDecision.ASK if requires_approval else PermissionDecision.ALLOW


def confines_to_workspace(mode: PermissionMode) -> bool:
    """该模式下，文件工具的路径是否必须限制在工作目录内。"""
    return mode is not PermissionMode.DANGER_FULL_ACCESS
