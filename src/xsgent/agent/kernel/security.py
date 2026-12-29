"""子系统 5：安全与权限隔离边界（SecurityGate）。

集中管理权限规则裁决、普通审批判定与逐调用沙箱执行策略（SandboxExecutionPolicy）拼装，
确保任何 Prompt、Skill 或 Hook 都无法绕过物理沙箱边界。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.permissions import SandboxMode, evaluate_permission_rules
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy, SandboxUnavailable


@dataclass(frozen=True)
class RuleEvaluation:
    """单次工具调用的静态权限规则裁决结果。"""

    action: str | None  # "allow" | "ask" | "deny" | None
    force_ask: bool
    allow_rule: bool
    denied: bool


class SecurityGate:
    """内核安全与沙箱策略守门员（满足 SecurityGateProtocol）。"""

    def __init__(
        self,
        *,
        approval_service: Any,
        permission_rules: Sequence[Any],
        workspace_root: Path,
        additional_writable_roots: Sequence[Path] = (),
        readonly_roots: Sequence[Path] = (),
    ) -> None:
        self._approval = approval_service
        self._permission_rules = tuple(permission_rules)
        self._workspace_root = workspace_root
        self._additional_writable_roots = tuple(additional_writable_roots)
        self._readonly_roots = tuple(readonly_roots)

    async def request(self, request: Any, *, ignore_memory: bool = False) -> Any:
        return await self._approval.request(request, ignore_memory=ignore_memory)

    def evaluate_rule(
        self,
        *,
        tool_name: str,
        command_prefix: str | None,
        mode: SandboxMode,
    ) -> RuleEvaluation:
        action = evaluate_permission_rules(
            self._permission_rules,
            tool_name=tool_name,
            command_prefix=command_prefix,
            mode=mode,
        )
        return RuleEvaluation(
            action=action,
            force_ask=(action == "ask"),
            allow_rule=(action == "allow"),
            denied=(action == "deny"),
        )

    @staticmethod
    def needs_ordinary_approval(
        *,
        tool_requires_approval: bool,
        mode: SandboxMode,
        rule_eval: RuleEvaluation,
    ) -> bool:
        return rule_eval.force_ask or (
            tool_requires_approval
            and mode is not SandboxMode.DANGER_FULL_ACCESS
            and not rule_eval.allow_rule
        )

    def build_sandbox_policy(
        self,
        *,
        mode: SandboxMode,
        session: Any,
        write_grant: Any = None,
        network_mode: Literal["deny", "allow"] | None = None,
        strict_isolation: bool | None = None,
    ) -> SandboxExecutionPolicy:
        """按当前模式、会话深度与目录写授权拼装逐调用沙箱执行策略。"""
        granted_roots: list[Path] = []
        env_tmp_dir: Path | None = None
        if mode is SandboxMode.READ_ONLY and (
            session.sandbox_cap is SandboxMode.READ_ONLY or session.depth > 0
        ):
            role_tmp = session.private_tmp_dir(create=True)
            if role_tmp is not None:
                granted_roots.append(role_tmp.resolve())
                env_tmp_dir = role_tmp.resolve()
        if write_grant is not None:
            for root in write_grant.roots:
                if root not in granted_roots:
                    granted_roots.append(root)
            if write_grant.uses_tmp and env_tmp_dir is None:
                role_tmp = session.private_tmp_dir(create=True)
                if role_tmp is not None:
                    env_tmp_dir = role_tmp.resolve()
        perm = getattr(session, "permission", None)
        eff_network: Literal["deny", "allow"] = (
            network_mode
            if network_mode is not None
            else ("allow" if getattr(perm, "network_mode", "deny") == "allow" else "deny")
        )
        eff_strict = (
            bool(strict_isolation)
            if strict_isolation is not None
            else bool(getattr(perm, "strict_isolation", False))
        )
        if eff_strict and mode is SandboxMode.DANGER_FULL_ACCESS:
            raise SandboxUnavailable("POLICY_UNAVAILABLE：严格隔离不能升权至 danger-full-access")
        return SandboxExecutionPolicy(
            mode=mode,
            workspace_root=self._workspace_root,
            additional_writable_roots=self._additional_writable_roots,
            granted_writable_roots=tuple(granted_roots),
            env_tmp_dir=env_tmp_dir,
            session_id=session.id,
            network_mode=eff_network,
            strict_isolation=eff_strict,
            read_only_roots=self._readonly_roots,
        )
