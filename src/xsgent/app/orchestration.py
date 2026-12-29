"""0043 candidate contracts, not an orchestration executor.

Only direct is implemented. These pure projections aren't permission, approval
or billing authorities. A future consumer must use the existing live approval,
budget, workspace and durable-run ownership mechanisms before making calls.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Literal

from xsgent.config import (
    API_KINDS,
    ORCHESTRATION_MODES,
    REASONING_EFFORTS,
    OrchestrationConfig,
    RoleBinding,
    Settings,
    resolve_model,
)

VALID_REPLAN_TRIGGERS = frozenset({
    "fact_conflict", "repeated_acceptance_failure", "scope_change_required",
    "user_redirect", "stagnation_compaction_churn",
})
_CONTRACT_VERSION = 2
_BUDGET_MAX = 10**12


class OrchestrationStage(StrEnum):
    PLAN = "PLAN"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    EXECUTE = "EXECUTE"
    VERIFY = "VERIFY"
    REPLAN_REQUIRED = "REPLAN_REQUIRED"
    COMPLETE = "COMPLETE"
    STOP = "STOP"


class OrchestrationContractError(ValueError):
    """A candidate lacks required authorization or coherent frozen facts."""


@dataclass(frozen=True)
class FrozenRoleRoute:
    role: str
    model_ref: str
    provider_id: str
    model_id: str
    protocol: str
    route_digest: str
    effort: str | None


@dataclass(frozen=True)
class ResolvedRolePlan:
    mode: str
    planner: RoleBinding | None
    executor: RoleBinding
    reviewer: RoleBinding | None
    requires_plan_confirmation: bool
    replan_limit: int
    planner_read_only: bool = True
    configured_mode: str = "direct"
    candidate_only: bool = False
    confirmation_policy: str = "explicit"
    settings_revision: str | None = None
    routes: tuple[FrozenRoleRoute, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Safe presentation; private model/provider/route/revision refs are omitted."""
        return {
            "mode": self.mode, "configured_mode": self.configured_mode,
            "effective_mode": "direct", "implemented": self.mode == "direct",
            "candidate_only": self.candidate_only,
            "has_planner": self.planner is not None, "has_reviewer": self.reviewer is not None,
            "requires_plan_confirmation": self.requires_plan_confirmation,
            "replan_limit": self.replan_limit,
            "planner_read_only": self.planner_read_only,
        }


@dataclass(frozen=True)
class PlanConfirmation:
    plan_revision: str
    workspace_version: str
    settings_revision: str
    budget_ref: str
    approval_ref: str


@dataclass(frozen=True)
class FrozenPlanContract:
    plan_revision: str
    workspace_version: str
    settings_revision: str
    mode: str
    objective: str
    routes: tuple[FrozenRoleRoute, ...]
    acceptance_items: tuple[str, ...]
    write_scopes: tuple[str, ...]
    execution_permission: Literal["read_only", "workspace_write"]
    budget_ref: str
    max_tokens: int
    max_cost_micro_usd: int
    confirmation_policy: str
    requires_plan_confirmation: bool
    planner_read_only: bool
    replan_limit: int
    replans_used: int
    schema_version: int = _CONTRACT_VERSION
    confirmation: PlanConfirmation | None = None
    previous_approvals: tuple[str, ...] = ()

    @property
    def confirmed(self) -> bool:
        c = self.confirmation
        return bool(c and c.plan_revision == self.plan_revision
                    and c.workspace_version == self.workspace_version
                    and c.settings_revision == self.settings_revision
                    and c.budget_ref == self.budget_ref and c.approval_ref)


@dataclass(frozen=True)
class ReplanDecision:
    allowed: bool
    next_stage: OrchestrationStage
    reason: str
    requires_user_approval: bool = False
    # Proposal only. Existing runtime owner must persist with compare-and-set.
    proposed_contract: FrozenPlanContract | None = None


def _text(value: object, label: str, max_bytes: int, *, multiline: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OrchestrationContractError(f"{label} 缺失或格式非法")
    try:
        if len(value.encode("utf-8")) > max_bytes:
            raise OrchestrationContractError(f"{label} 超出上限")
    except UnicodeError as exc:
        raise OrchestrationContractError(f"{label} 编码非法") from exc
    if any(ord(c) < 32 and not (multiline and c in "\n\t") for c in value) or "\x7f" in value:
        raise OrchestrationContractError(f"{label} 含控制字符")
    return value.strip()


def _sequence(value: Sequence[str], label: str, max_bytes: int) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, str | bytes) or len(value) > 64:
        raise OrchestrationContractError(f"{label} 列表非法或超出上限")
    results = tuple(_text(v, label, max_bytes, multiline=True) for v in value)
    if len(set(results)) != len(results):
        raise OrchestrationContractError(f"{label} 存在重复项")
    return results


def _scopes(scopes: Sequence[str]) -> tuple[str, ...]:
    checked = []
    for raw in _sequence(scopes, "写范围", 512):
        path = PurePosixPath(raw.replace("\\", "/"))
        if (
            path.is_absolute() or ".." in path.parts or not path.parts
            or any(
                ":" in p or p.endswith((" ", ".")) or p.casefold() == ".git"
                or any(ord(c) < 32 for c in p) for p in path.parts
            )
        ):
            raise OrchestrationContractError("写范围必须是明确的工作区内相对路径")
        checked.append(path.as_posix())
    if len(set(checked)) != len(checked):
        raise OrchestrationContractError("规范化写范围存在重复项")
    return tuple(checked)


def _digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _integer(value: object, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise OrchestrationContractError(f"{label} 必须为有界整数")
    return value


def _route(
    settings: Settings, role: str, binding: RoleBinding,
    known_models: Sequence[str], known_efforts: Mapping[str, Sequence[str | None]],
) -> FrozenRoleRoute:
    ref = _text(binding.model_ref, "角色模型", 256)
    if ref not in known_models:
        raise OrchestrationContractError("角色绑定了未授权/未知模型")
    route = resolve_model(settings, ref)
    provider = route.provider
    if not provider.enabled or not provider.has_key or provider.api not in API_KINDS:
        raise OrchestrationContractError("角色模型来源未启用、未配置或协议未知")
    effort = binding.effort
    if effort is not None and effort not in REASONING_EFFORTS:
        raise OrchestrationContractError("角色推理档位非法")
    supported = known_efforts.get(ref)
    if (
        not isinstance(supported, Sequence) or isinstance(supported, str | bytes)
        or effort not in supported
    ):
        raise OrchestrationContractError("角色推理档位能力未知或未授权")
    # Hash complete route semantics without API keys or exposing raw endpoint
    # and proxy details. Settings revision binds stored credential rotation.
    fingerprint = _digest({
        "provider": provider.id, "api": provider.api, "url": provider.base_url,
        "model": route.model, "canonical_name": route.name,
        "proxy_mode": provider.proxy_mode, "proxy": provider.proxy,
        "inherited_proxy": settings.proxy, "api_key_env": provider.api_key_env,
        "max_output_tokens": provider.max_output_tokens,
        "reasoning_off_value": provider.reasoning_off_value,
    })
    return FrozenRoleRoute(role, ref, provider.id, route.model, provider.api, fingerprint, effort)


def effective_orchestration_mode(_settings: Settings) -> Literal["direct"]:
    """Release boundary: no non-direct production execution is wired."""
    return "direct"


def resolve_orchestration_plan(
    settings: Settings,
    *,
    current_model: str | None = None,
    current_effort: str | None = None,
    known_models: Sequence[str] | None = None,
    known_efforts: Mapping[str, Sequence[str | None]] | None = None,
    settings_revision: str | None = None,
    for_candidate: bool = False,
) -> ResolvedRolePlan:
    """Default resolver always reflects effective direct; candidate is opt-in."""
    cfg: OrchestrationConfig = settings.orchestration
    mode = cfg.mode
    if mode not in ORCHESTRATION_MODES:
        raise OrchestrationContractError("不支持的编排预设")
    base_model = _text(current_model or settings.model, "当前模型", 256)
    base_effort = current_effort if current_effort is not None else settings.reasoning_effort
    base = RoleBinding(model_ref=base_model, effort=base_effort)
    if not for_candidate or mode == "direct":
        return ResolvedRolePlan(
            mode=effective_orchestration_mode(settings), configured_mode=mode,
            planner=None, executor=base, reviewer=None,
            requires_plan_confirmation=False, replan_limit=0,
        )
    if (
        not known_models or isinstance(known_models, str | bytes)
        or not isinstance(known_efforts, Mapping)
    ):
        raise OrchestrationContractError("候选需要明确的模型与推理档位授权能力表")
    revision = _text(settings_revision, "设置修订号", 256)
    planner = (
        (cfg.planner or base) if mode in ("planner_executor", "parallel_investigation") else None
    )
    executor = cfg.executor or base
    reviewer = (cfg.reviewer or base) if mode == "rigorous_review" else cfg.reviewer
    bindings = (("planner", planner), ("executor", executor), ("reviewer", reviewer))
    routes = tuple(
        _route(settings, role, binding, known_models, known_efforts)
        for role, binding in bindings if binding is not None
    )
    return ResolvedRolePlan(
        mode=mode, configured_mode=mode, candidate_only=True,
        planner=planner, executor=executor, reviewer=reviewer,
        requires_plan_confirmation=True, replan_limit=cfg.replan_limit,
        planner_read_only=True, confirmation_policy=cfg.plan_confirmation,
        settings_revision=revision, routes=routes,
    )


def _revision(contract: FrozenPlanContract) -> str:
    data = asdict(contract)
    del data["plan_revision"]
    del data["confirmation"]
    return _digest(data)


def _integrity(contract: FrozenPlanContract) -> None:
    if (
        contract.schema_version != _CONTRACT_VERSION
        or contract.plan_revision != _revision(contract)
        or not 0 <= contract.replans_used <= contract.replan_limit <= 5
        or len(contract.previous_approvals) != contract.replans_used
        or not contract.requires_plan_confirmation
        or contract.confirmation_policy != "explicit"
        or not contract.planner_read_only
    ):
        raise OrchestrationContractError("候选契约修订内容不完整或已变化")


def freeze_plan_contract(
    plan: ResolvedRolePlan,
    *,
    workspace_version: str,
    objective: str,
    acceptance_items: Sequence[str],
    write_scopes: Sequence[str] = (),
    execution_permission: Literal["read_only", "workspace_write"],
    budget_ref: str,
    max_tokens: int,
    max_cost_micro_usd: int,
) -> FrozenPlanContract:
    """Freeze bounded candidate authorization fields, not approval itself."""
    if (
        not plan.candidate_only or plan.mode == "direct"
        or plan.mode not in ORCHESTRATION_MODES
        or not plan.requires_plan_confirmation or not plan.planner_read_only
        or plan.confirmation_policy != "explicit" or not plan.routes
    ):
        raise OrchestrationContractError("仅可冻结已验证的非 direct 候选契约")
    bindings = (("planner", plan.planner), ("executor", plan.executor), ("reviewer", plan.reviewer))
    expected = tuple((role, b.model_ref, b.effort) for role, b in bindings if b is not None)
    if expected != tuple((r.role, r.model_ref, r.effort) for r in plan.routes) or any(
        not r.provider_id or not r.model_id or r.protocol not in API_KINDS
        or not re.fullmatch(r"[0-9a-f]{64}", r.route_digest)
        for r in plan.routes
    ):
        raise OrchestrationContractError("候选角色线路快照缺失或不一致")
    scopes = _scopes(write_scopes)
    if (
        execution_permission not in ("read_only", "workspace_write")
        or (execution_permission == "read_only" and scopes)
        or (execution_permission == "workspace_write" and not scopes)
    ):
        raise OrchestrationContractError("写权限与明确写范围不一致")
    items = _sequence(acceptance_items, "验收项", 2048)
    if not items:
        raise OrchestrationContractError("候选契约必须包含验收项")
    draft = FrozenPlanContract(
        plan_revision="", workspace_version=_text(workspace_version, "工作区修订号", 256),
        settings_revision=_text(plan.settings_revision, "设置修订号", 256),
        mode=plan.mode, objective=_text(objective, "任务目标", 16384, multiline=True),
        routes=plan.routes, acceptance_items=items, write_scopes=scopes,
        execution_permission=execution_permission,
        budget_ref=_text(budget_ref, "预算授权引用", 256),
        max_tokens=_integer(max_tokens, "预算 token", 1, _BUDGET_MAX),
        max_cost_micro_usd=_integer(max_cost_micro_usd, "预算微美元", 1, _BUDGET_MAX),
        confirmation_policy=plan.confirmation_policy,
        requires_plan_confirmation=plan.requires_plan_confirmation,
        planner_read_only=plan.planner_read_only,
        replan_limit=_integer(plan.replan_limit, "重规划上限", 0, 5), replans_used=0,
    )
    return replace(draft, plan_revision=_revision(draft))


def _check_live(
    contract: FrozenPlanContract, *, expected_plan_revision: str,
    current_workspace_version: str, current_settings_revision: str,
) -> None:
    _integrity(contract)
    if expected_plan_revision != contract.plan_revision:
        raise OrchestrationContractError("计划修订号已过期，请重新审查并确认最新计划")
    if current_workspace_version != contract.workspace_version:
        raise OrchestrationContractError("工作区版本已变化，旧计划契约已失效")
    if current_settings_revision != contract.settings_revision:
        raise OrchestrationContractError("模型、配置或设置修订号已变化，旧计划契约已失效")


def confirm_plan_contract(
    contract: FrozenPlanContract,
    *,
    expected_plan_revision: str,
    current_workspace_version: str,
    current_settings_revision: str,
    approval_ref: str,
    approved_budget_ref: str,
) -> FrozenPlanContract:
    """Project supplied explicit approval facts; not verification of their issuer."""
    _check_live(
        contract, expected_plan_revision=expected_plan_revision,
        current_workspace_version=current_workspace_version,
        current_settings_revision=current_settings_revision,
    )
    ref = _text(approval_ref, "显式确认引用", 256)
    if ref in contract.previous_approvals:
        raise OrchestrationContractError("旧确认不得用于新规划修订号")
    if approved_budget_ref != contract.budget_ref:
        raise OrchestrationContractError("缺少对应预算授权")
    confirmation = PlanConfirmation(
        contract.plan_revision, contract.workspace_version, contract.settings_revision,
        contract.budget_ref, ref,
    )
    if contract.confirmation is not None and contract.confirmation != confirmation:
        raise OrchestrationContractError("已有不同的计划确认事实")
    return replace(contract, confirmation=confirmation)


def _authorized(
    contract: FrozenPlanContract, *, expected_plan_revision: str,
    current_workspace_version: str, current_settings_revision: str,
    approval_ref: str, approved_budget_ref: str,
) -> None:
    _check_live(
        contract, expected_plan_revision=expected_plan_revision,
        current_workspace_version=current_workspace_version,
        current_settings_revision=current_settings_revision,
    )
    if (
        not contract.confirmed or contract.confirmation is None
        or approval_ref != contract.confirmation.approval_ref
        or approved_budget_ref != contract.budget_ref
    ):
        raise OrchestrationContractError("缺少对应的用户显式确认或预算授权")


def evaluate_replan_transition(
    contract: FrozenPlanContract,
    *,
    trigger: str,
    expected_plan_revision: str,
    current_workspace_version: str,
    current_settings_revision: str,
    approval_ref: str,
    approved_budget_ref: str,
    current_replans_used: int,
    remaining_tokens: int,
    remaining_cost_micro_usd: int,
    writer_state: Literal["settled", "active", "unknown"],
    scope_expansion: bool = False,
    budget_exhausted: bool = False,
) -> ReplanDecision:
    """Pure proposal only. Caller must CAS against actual durable owner facts."""
    try:
        _authorized(
            contract, expected_plan_revision=expected_plan_revision,
            current_workspace_version=current_workspace_version,
            current_settings_revision=current_settings_revision,
            approval_ref=approval_ref, approved_budget_ref=approved_budget_ref,
        )
        if type(current_replans_used) is not int or current_replans_used != contract.replans_used:
            raise OrchestrationContractError("重规划计数已过期")
        tokens = _integer(remaining_tokens, "剩余 token", 0, contract.max_tokens)
        cost = _integer(
            remaining_cost_micro_usd, "剩余预算", 0, contract.max_cost_micro_usd,
        )
    except OrchestrationContractError:
        return ReplanDecision(False, OrchestrationStage.STOP, "stale_or_unconfirmed", True)
    if writer_state != "settled":
        return ReplanDecision(False, OrchestrationStage.STOP, "unknown_writer_fail_closed", True)
    if budget_exhausted or not tokens or not cost:
        return ReplanDecision(
            False, OrchestrationStage.STOP, "budget_exhausted_requires_new_approval", True,
        )
    if scope_expansion or trigger in ("scope_change_required", "user_redirect"):
        return ReplanDecision(
            False, OrchestrationStage.AWAITING_CONFIRMATION,
            "scope_or_objective_change_requires_user_approval", True,
        )
    if trigger not in VALID_REPLAN_TRIGGERS:
        return ReplanDecision(
            False, OrchestrationStage.EXECUTE, "non_replan_trigger_keep_executing",
        )
    if contract.replans_used >= contract.replan_limit:
        return ReplanDecision(False, OrchestrationStage.STOP, "replan_limit_reached", True)
    assert contract.confirmation is not None
    proposal = replace(
        contract, replans_used=contract.replans_used + 1, confirmation=None,
        previous_approvals=(*contract.previous_approvals, contract.confirmation.approval_ref),
    )
    proposal = replace(proposal, plan_revision=_revision(proposal))
    return ReplanDecision(
        True, OrchestrationStage.REPLAN_REQUIRED, trigger, True, proposed_contract=proposal,
    )


def build_stage_handoff(
    contract: FrozenPlanContract,
    *,
    objective: str,
    summary: str,
    expected_plan_revision: str,
    current_workspace_version: str,
    current_settings_revision: str,
    approval_ref: str,
    approved_budget_ref: str,
    remaining_tokens: int,
    remaining_cost_micro_usd: int,
    writer_state: Literal["settled", "active", "unknown"],
    requested_write_scopes: Sequence[str] | None = None,
    evidence_refs: Sequence[str] = (),
) -> dict[str, Any]:
    """Construct candidate-only handoff, not permission to dispatch."""
    _authorized(
        contract, expected_plan_revision=expected_plan_revision,
        current_workspace_version=current_workspace_version,
        current_settings_revision=current_settings_revision, approval_ref=approval_ref,
        approved_budget_ref=approved_budget_ref,
    )
    if writer_state != "settled":
        raise OrchestrationContractError("写者状态未知或未结算")
    _integer(remaining_tokens, "剩余 token", 1, contract.max_tokens)
    _integer(remaining_cost_micro_usd, "剩余预算", 1, contract.max_cost_micro_usd)
    if _text(objective, "任务目标", 16384, multiline=True) != contract.objective:
        raise OrchestrationContractError("交接目标与已确认契约不同")
    scopes = contract.write_scopes if requested_write_scopes is None else (
        _scopes(requested_write_scopes)
    )
    for scope in scopes:
        if not any(
            scope == allowed or scope.startswith(allowed + "/")
            for allowed in contract.write_scopes
        ):
            raise OrchestrationContractError("交接写范围超出已授权范围")
    return {
        "candidate_only": True, "effective_mode": "direct",
        "plan_revision": contract.plan_revision,
        "workspace_version": contract.workspace_version,
        "settings_revision": contract.settings_revision,
        "mode": contract.mode, "objective": contract.objective,
        "summary": _text(summary, "交接摘要", 16384, multiline=True),
        "acceptance_items": list(contract.acceptance_items),
        "write_scopes": list(scopes), "execution_permission": contract.execution_permission,
        "budget_ref": contract.budget_ref, "max_tokens": contract.max_tokens,
        "max_cost_micro_usd": contract.max_cost_micro_usd,
        "replans_used": contract.replans_used, "replan_limit": contract.replan_limit,
        "routes": [asdict(r) for r in contract.routes],
        "evidence_refs": list(_sequence(evidence_refs, "证据引用", 1024)),
    }


__all__ = [
    "VALID_REPLAN_TRIGGERS", "FrozenPlanContract", "FrozenRoleRoute",
    "OrchestrationContractError", "OrchestrationStage", "ReplanDecision",
    "ResolvedRolePlan", "build_stage_handoff", "confirm_plan_contract",
    "effective_orchestration_mode", "evaluate_replan_transition",
    "freeze_plan_contract", "resolve_orchestration_plan",
]
