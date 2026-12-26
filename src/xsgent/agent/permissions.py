"""工具权限：沙箱范围、审批策略与面向用户的预设。

仿照 DSH 的思路，把权限拆成两条独立的轴，再用预设打包：

- ``sandbox/mode``：限制文件写效果
  - ``read-only``：文件写入被拒绝；shell 仍可执行，但写入由 OS 沙箱拒绝；
  - ``workspace-write``：工作区及额外可写根内可直接写，shell 也受 OS 沙箱约束；
  - ``danger-full-access``：不限制路径、不经过沙箱。
- ``approval/policy``：审批请求怎么处理
  - ``ask``：交给应答者链询问；
  - ``never``：不询问，直接拒绝所有审批请求。

预设名只用于 CLI 和展示；有效状态永远是两条轴，当前预设名由轴推导，匹配不到
内置预设时显示为 ``custom``。

内置预设里额外提供实验性的 ``auto``（固定 ``danger-full-access + ask``）；它必须
配合阶段 3 的自动评审器（``xsgent.agent.auto_review``）使用，本身不放宽安全边界。
``custom`` 仍用于未打包成预设的组合（例如 ``read-only + never``、
``workspace-write + never``）。
"""

from __future__ import annotations

import fnmatch  # 工具名/命令前缀的 glob 匹配
from collections.abc import Sequence  # 有序权限规则表
from dataclasses import dataclass
from enum import StrEnum  # 字符串枚举：值可直接当命令行字符串用
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from xsgent.config import PermissionRuleConfig


class SandboxMode(StrEnum):
    """文件写效果策略。"""

    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    DANGER_FULL_ACCESS = "danger-full-access"


class ApprovalPolicy(StrEnum):
    """审批请求策略。"""

    ASK = "ask"  # 交给应答者链询问
    NEVER = "never"  # 不询问，直接拒绝所有审批请求


@dataclass(frozen=True)
class Preset:
    """面向用户的权限预设：把两条轴打包在一起。"""

    name: str
    sandbox: SandboxMode
    approval: ApprovalPolicy


PRESETS: dict[str, Preset] = {
    "read-only": Preset("read-only", SandboxMode.READ_ONLY, ApprovalPolicy.ASK),
    "workspace-write": Preset("workspace-write", SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ASK),
    "danger-full-access": Preset(
        "danger-full-access", SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.NEVER
    ),
    # 实验性自动评审预设：固定 danger-full-access + ask，须配合 auto_review 评审器使用
    "auto": Preset("auto", SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.ASK),
}
DEFAULT_PRESET_NAME = "workspace-write"


@dataclass(frozen=True)
class PermissionState:
    """会话的有效权限状态：两条轴。"""

    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ASK

    @property
    def preset_name(self) -> str:
        """由两条轴推导预设名；不匹配任何内置预设时返回 ``custom``。"""
        for preset in PRESETS.values():
            if preset.sandbox is self.sandbox and preset.approval is self.approval:
                return preset.name
        return "custom"

    @classmethod
    def from_preset(cls, name: str) -> PermissionState:
        """从预设名构造状态；未知预设名抛 ``ValueError``。"""
        preset = PRESETS.get(name)
        if preset is None:
            choices = "、".join(PRESETS)
            raise ValueError(f"未知权限预设：{name!r}（可选：{choices}）")
        return cls(sandbox=preset.sandbox, approval=preset.approval)

    def describe(self) -> str:
        """给用户看的当前状态：预设名；自定义状态带上两条轴。"""
        name = self.preset_name
        if name != "custom":
            return name
        return f"custom（sandbox={self.sandbox.value}, approval={self.approval.value}）"


class PermissionDecision(StrEnum):
    """一次普通工具调用该怎么处理；升权由 Agent 循环单独审批。"""

    ALLOW = "allow"  # 直接执行
    ASK = "ask"  # 仅用于展示保留；阶段 2 的普通调用不再逐次审批
    DENY = "deny"  # 不执行，也不询问


def decide_permission(
    state: PermissionState,
    *,
    tool_name: str,
) -> PermissionDecision:
    """阶段 2：沙箱内放行；只读模式的 write_file 直接拒绝。

    ``run_command`` 在只读模式下仍允许执行，由沙箱负责拒绝写入；``read_file``
    始终放行（非 danger 模式下受路径 fence 约束）。
    """
    if state.sandbox is SandboxMode.DANGER_FULL_ACCESS:
        return PermissionDecision.ALLOW
    if state.sandbox is SandboxMode.READ_ONLY and tool_name in (
        "write_file",
        "edit_file",
        "multi_edit",
    ):
        return PermissionDecision.DENY
    return PermissionDecision.ALLOW


def confines_to_workspace(state: PermissionState) -> bool:
    """该状态下，文件工具的路径是否必须限制在工作目录内。"""
    return state.sandbox is not SandboxMode.DANGER_FULL_ACCESS


_MODE_RANK: dict[SandboxMode, int] = {
    SandboxMode.READ_ONLY: 0,
    SandboxMode.WORKSPACE_WRITE: 1,
    SandboxMode.DANGER_FULL_ACCESS: 2,
}


def is_wider_mode(target: SandboxMode, current: SandboxMode) -> bool:
    """target 是否严格比 current 更宽；升权只能朝更宽方向。"""
    return _MODE_RANK[target] > _MODE_RANK[current]


def effective_child_permission(
    parent: PermissionState,
    *,
    sandbox_cap: SandboxMode | None = None,
) -> PermissionState:
    """计算子会话的有效权限状态（受可选沙箱上限 ``sandbox_cap`` 约束）。

    - 未设置上限或父级沙箱不比上限更宽时，直接返回 ``parent``；
    - 否则把沙箱收紧为 ``sandbox_cap``；若此时把更宽模式收紧到 ``read-only``
      且父级审批策略为 ``never``，则将审批策略保持为 ``ask``，避免只读沙箱
      与 ``never`` 组合形成“既不能写临时目录也无法申请临时升权”的死锁。
    """
    if sandbox_cap is None or not is_wider_mode(parent.sandbox, sandbox_cap):
        return parent
    approval = (
        ApprovalPolicy.ASK
        if parent.approval is ApprovalPolicy.NEVER and sandbox_cap is SandboxMode.READ_ONLY
        else parent.approval
    )
    return PermissionState(sandbox=sandbox_cap, approval=approval)


PermissionRuleAction = Literal["allow", "ask", "deny"]


def _rule_applies_to_mode(modes: Sequence[str], mode: SandboxMode) -> bool:
    """规则是否在给定沙箱模式下生效：空 modes 覆盖所有非 danger 模式，["*"] 含 danger。"""
    if not modes:
        return mode is not SandboxMode.DANGER_FULL_ACCESS
    return "*" in modes or mode.value in modes


def evaluate_permission_rules(
    rules: Sequence[PermissionRuleConfig] | None,
    *,
    tool_name: str,
    command_prefix: str | None,
    mode: SandboxMode,
) -> PermissionRuleAction | None:
    """按顺序评估统一权限规则，返回最后一条命中规则的 action；未命中返回 None。

    候选匹配键为 ``tool_name`` 以及命令前缀非空时的 ``tool_name:command_prefix``；
    跳过不适用于当前模式的规则，命中同一工具的多条规则按配置文件顺序**最后匹配胜**。
    """
    if not rules:
        return None
    keys = [tool_name]
    if command_prefix:
        keys.append(f"{tool_name}:{command_prefix}")
    decision: PermissionRuleAction | None = None
    for rule in rules:
        pattern = rule.pattern
        action = rule.action
        modes = rule.modes
        if not isinstance(pattern, str) or not pattern:
            continue
        if action not in ("allow", "ask", "deny"):
            continue
        if not _rule_applies_to_mode(modes, mode):
            continue
        if any(fnmatch.fnmatchcase(key, pattern) for key in keys):
            decision = action
    return decision
