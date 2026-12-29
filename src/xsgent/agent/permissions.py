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


if TYPE_CHECKING:
    from xsgent.agent.sandbox_linux import SandboxBackend

NetworkMode = Literal["deny", "allow"]
EffectiveNetworkStatus = Literal[
    "enforced-deny", "user-allowed", "not-enforced", "unavailable", "unknown"
]


@dataclass(frozen=True)
class PermissionState:
    """会话的有效权限状态：文件写轴、审批轴，以及独立的网络/严格隔离控制。"""

    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ASK
    network_mode: NetworkMode = "deny"
    strict_isolation: bool = False

    def notice_key(self) -> tuple[str, ...]:
        base = (self.sandbox.value, self.approval.value)
        return (*base, "strict", self.network_mode) if self.strict_isolation else base

    @property
    def preset_name(self) -> str:
        """由核心权限轴推导预设名；不匹配任何内置预设时返回 ``custom``。"""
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
        """给用户看的当前状态：预设名；自定义或开启严格隔离/网络放行时显式标出。"""
        name = self.preset_name
        base = (
            name
            if name != "custom"
            else f"custom（sandbox={self.sandbox.value}, approval={self.approval.value}）"
        )
        extras: list[str] = []
        if self.strict_isolation:
            extras.append("strict=on")
        if self.network_mode == "allow":
            extras.append("network=allow")
        return f"{base} [{', '.join(extras)}]" if extras else base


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


def with_network_access(state: PermissionState, *, allow: bool) -> PermissionState:
    """独立切换网络授权（与文件写沙箱模式正交，绝不隐式放宽写权限）。"""
    return PermissionState(
        sandbox=state.sandbox,
        approval=state.approval,
        network_mode="allow" if allow else "deny",
        strict_isolation=state.strict_isolation,
    )


def with_strict_isolation(state: PermissionState, *, enabled: bool) -> PermissionState:
    """独立切换严格隔离模式。"""
    return PermissionState(
        sandbox=state.sandbox,
        approval=state.approval,
        network_mode=state.network_mode if enabled and state.strict_isolation else "deny",
        strict_isolation=bool(enabled),
    )


def effective_child_permission(
    parent: PermissionState,
    *,
    sandbox_cap: SandboxMode | None = None,
    network_cap: NetworkMode | None = None,
) -> PermissionState:
    """计算子会话的有效权限状态（受可选沙箱/网络上限约束，绝不静默降级严格隔离）。"""
    effective_net: NetworkMode = "deny" if network_cap == "deny" else parent.network_mode
    if sandbox_cap is None or not is_wider_mode(parent.sandbox, sandbox_cap):
        if effective_net == parent.network_mode:
            return parent
        return PermissionState(
            sandbox=parent.sandbox,
            approval=parent.approval,
            network_mode=effective_net,
            strict_isolation=parent.strict_isolation,
        )
    approval = (
        ApprovalPolicy.ASK
        if parent.approval is ApprovalPolicy.NEVER and sandbox_cap is SandboxMode.READ_ONLY
        else parent.approval
    )
    return PermissionState(
        sandbox=sandbox_cap,
        approval=approval,
        network_mode=effective_net,
        strict_isolation=parent.strict_isolation,
    )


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


@dataclass(frozen=True)
class NetworkEnforcementView:
    """用户请求的网络意图（requested）与当前后端/模式下的真实网络隔离状态（effective）。"""

    requested_network: NetworkMode
    effective_network: EffectiveNetworkStatus
    summary: str


def missing_strict_capabilities(mode: NetworkMode, backend: SandboxBackend | None) -> list[str]:
    """实际执行门禁与权限展示共用同一组必需维度。"""
    caps = backend.capabilities if backend is not None else None
    required = ["fs_write", "fs_read", "ipc", "env_profile", "process_scope"]
    if mode == "deny":
        required.append("network")
    return [name for name in required if caps is None or getattr(caps, name) != "verified"]


def describe_network_enforcement(
    state: PermissionState,
    backend: SandboxBackend | None = None,
) -> NetworkEnforcementView:
    """纯派生网络状态：严格区分请求意图、后端能力与实际强制执行状态，不冒充默认禁网。"""
    req: NetworkMode = state.network_mode
    if state.strict_isolation:
        missing = missing_strict_capabilities(req, backend)
        if state.sandbox is SandboxMode.DANGER_FULL_ACCESS or missing:
            return NetworkEnforcementView(
                requested_network=req,
                effective_network="unavailable",
                summary="严格隔离所需能力不可用或未验证（失败拒绝执行）",
            )
        if req == "allow":
            return NetworkEnforcementView(
                requested_network=req,
                effective_network="user-allowed",
                summary="严格策略下用户已放行整条网络轴（非限定域名）",
            )
        return NetworkEnforcementView(
            requested_network=req,
            effective_network="enforced-deny",
            summary="严格策略要求禁网（失败拒绝执行）",
        )

    if state.sandbox is SandboxMode.DANGER_FULL_ACCESS:
        return NetworkEnforcementView(
            requested_network=req,
            effective_network="not-enforced",
            summary="已跳过沙箱，网络隔离未启用",
        )

    # 非 strict 兼容模式
    if req == "allow":
        return NetworkEnforcementView(
            requested_network=req,
            effective_network="user-allowed",
            summary="用户已放行网络（兼容模式不隔离网络）",
        )
    if backend is None:
        return NetworkEnforcementView(
            requested_network=req,
            effective_network="unknown",
            summary="沙箱后端不可用，网络状态未知",
        )
    bname = getattr(backend, "name", "")
    if bname in ("macos-seatbelt", "seatbelt-experimental"):
        return NetworkEnforcementView(
            requested_network=req,
            effective_network="unknown",
            summary="实验性请求断网，未验证",
        )
    if bname in ("bwrap", "landlock", "windows-acl"):
        return NetworkEnforcementView(
            requested_network=req,
            effective_network="not-enforced",
            summary="网络隔离未启用（兼容写隔离不保证禁网）",
        )
    return NetworkEnforcementView(
        requested_network=req,
        effective_network="unknown",
        summary="未知后端，无法确认网络是否隔离",
    )
