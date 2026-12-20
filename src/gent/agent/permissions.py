"""工具权限：沙箱范围、审批策略与面向用户的预设。

仿照 DSH 的思路，把权限拆成两条独立的轴，再用预设打包：

- ``sandbox/mode``：限制文件写效果
  - ``read-only``：只允许读；写文件和执行命令拒绝（阶段 1 还没有 OS 沙箱）；
  - ``workspace-write``：文件工具限制在工作目录内，写/执行需要审批（阶段 1）；
  - ``danger-full-access``：不限制路径、跳过审批。
- ``approval/policy``：审批请求怎么处理
  - ``ask``：交给应答者链询问；
  - ``never``：不询问，直接拒绝所有审批请求。

预设名只用于 CLI 和展示；有效状态永远是两条轴，当前预设名由轴推导，匹配不到
内置预设时显示为 ``custom``。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum  # 字符串枚举：值可直接当命令行字符串用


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
    "workspace-write": Preset(
        "workspace-write", SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ASK
    ),
    "danger-full-access": Preset(
        "danger-full-access", SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.NEVER
    ),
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
    """阶段 1 下，一次工具调用该怎么处理（还没有 OS 沙箱）。"""

    ALLOW = "allow"  # 直接执行
    ASK = "ask"  # 先走审批服务
    DENY = "deny"  # 不执行，也不询问


def decide_permission(
    state: PermissionState,
    *,
    requires_approval: bool,
) -> PermissionDecision:
    """阶段 1 的过渡规则：按 sandbox 轴决定，审批策略交给审批服务处理。"""
    if not requires_approval:
        return PermissionDecision.ALLOW
    if state.sandbox is SandboxMode.READ_ONLY:
        return PermissionDecision.DENY
    if state.sandbox is SandboxMode.WORKSPACE_WRITE:
        return PermissionDecision.ASK
    return PermissionDecision.ALLOW


def confines_to_workspace(state: PermissionState) -> bool:
    """该状态下，文件工具的路径是否必须限制在工作目录内。"""
    return state.sandbox is not SandboxMode.DANGER_FULL_ACCESS
