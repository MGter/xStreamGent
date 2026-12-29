"""C03/C04: non-direct draft boundary and pure, explicit candidate contracts."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from xsgent.app.orchestration import (
    FrozenPlanContract,
    OrchestrationContractError,
    OrchestrationStage,
    ResolvedRolePlan,
    build_stage_handoff,
    confirm_plan_contract,
    effective_orchestration_mode,
    evaluate_replan_transition,
    freeze_plan_contract,
    resolve_orchestration_plan,
)
from xsgent.config import OrchestrationConfig, ProviderConfig, RoleBinding, Settings


def _settings(orch: OrchestrationConfig | None = None) -> Settings:
    return Settings(
        api_key=SecretStr("test-key"), base_url="http://127.0.0.1:9999/v1",
        model="base-model", reasoning_effort="medium",
        orchestration=orch or OrchestrationConfig(),
    )


def _config(**updates: Any) -> OrchestrationConfig:
    args = {
        "mode": "planner_executor",
        "planner": RoleBinding(model_ref="planner-model", effort="high"),
        "executor": RoleBinding(model_ref="executor-model", effort="low"),
        "reviewer": RoleBinding(model_ref="reviewer-model", effort="high"),
        "replan_limit": 1,
        **updates,
    }
    return OrchestrationConfig(**args)


def _candidate(settings: Settings | None = None, **updates: Any) -> ResolvedRolePlan:
    args = {
        "for_candidate": True,
        "known_models": ["planner-model", "executor-model", "reviewer-model", "base-model"],
        "known_efforts": {
            "planner-model": ["high", "medium"],
            "executor-model": ["low", "medium"],
            "reviewer-model": ["high", "medium"],
            "base-model": ["high", "medium"],
        },
        "settings_revision": "settings-fixture-1",
        **updates,
    }
    return resolve_orchestration_plan(settings or _settings(_config()), **args)


def _freeze(plan: ResolvedRolePlan | None = None, **updates: Any) -> FrozenPlanContract:
    args = {
        "workspace_version": "abc123:clean",
        "objective": "implement preset",
        "acceptance_items": ["pytest passes"],
        "write_scopes": ["src/xsgent/app"],
        "execution_permission": "workspace_write",
        "budget_ref": "approved-budget-fixture",
        "max_tokens": 20_000,
        "max_cost_micro_usd": 2_000_000,
        **updates,
    }
    return freeze_plan_contract(plan or _candidate(), **args)


def _live(contract: FrozenPlanContract, **updates: Any) -> dict[str, Any]:
    return {
        "expected_plan_revision": contract.plan_revision,
        "current_workspace_version": contract.workspace_version,
        "current_settings_revision": contract.settings_revision,
        "approval_ref": "approval-fixture",
        "approved_budget_ref": contract.budget_ref,
        **updates,
    }


def _confirmed(contract: FrozenPlanContract | None = None, **updates: Any) -> FrozenPlanContract:
    contract = contract or _freeze()
    return confirm_plan_contract(contract, **_live(contract, **updates))


def _handoff(contract: FrozenPlanContract, **updates: Any) -> dict[str, Any]:
    args = {
        **_live(contract), "objective": "implement preset", "summary": "scoped change",
        "remaining_tokens": 1000, "remaining_cost_micro_usd": 100_000,
        "writer_state": "settled", "evidence_refs": ["src/xsgent/config.py:1"],
        **updates,
    }
    return build_stage_handoff(contract, **args)


def _replan(contract: FrozenPlanContract, **updates: Any):
    args = {
        **_live(contract), "trigger": "fact_conflict", "writer_state": "settled",
        "current_replans_used": contract.replans_used,
        "remaining_tokens": 1000, "remaining_cost_micro_usd": 100_000,
        **updates,
    }
    return evaluate_replan_transition(contract, **args)


def test_direct_preset_preserves_single_model_execution() -> None:
    for settings in (_settings(), _settings(_config())):
        plan = resolve_orchestration_plan(settings)
        assert effective_orchestration_mode(settings) == plan.mode == "direct"
        assert plan.configured_mode == settings.orchestration.mode
        assert plan.planner is None and plan.reviewer is None and not plan.candidate_only
        assert plan.executor.model_ref == "base-model" and plan.executor.effort == "medium"
        assert not plan.requires_plan_confirmation and plan.replan_limit == 0
    # Invalid candidate bindings don't disrupt ordinary direct execution.
    settings = _settings(_config(planner=RoleBinding(model_ref="unknown")))
    assert resolve_orchestration_plan(settings).executor.model_ref == "base-model"


def test_explicit_candidate_cannot_resolve_unknown_route_or_effort() -> None:
    with pytest.raises(OrchestrationContractError):
        resolve_orchestration_plan(_settings(_config()), for_candidate=True)
    with pytest.raises(OrchestrationContractError, match="未授权/未知模型"):
        _candidate(known_models=["executor-model", "reviewer-model"])
    with pytest.raises(OrchestrationContractError, match="档位"):
        _candidate(known_efforts={"planner-model": ["low"]})
    with pytest.raises(OrchestrationContractError, match="设置修订号"):
        _candidate(settings_revision="")
    cfg = _config(executor=RoleBinding(model_ref="disabled/model", effort="low"))
    s = _settings(cfg).model_copy(update={"providers": (
        ProviderConfig(
            id="disabled", base_url="https://fixture.invalid/v1", enabled=False,
            api_key=SecretStr("fixture-key"),
        ),
    )})
    with pytest.raises(OrchestrationContractError, match="未启用"):
        _candidate(
            s, known_models=["planner-model", "disabled/model", "reviewer-model"],
            known_efforts={"planner-model": ["high"], "disabled/model": ["low"],
                           "reviewer-model": ["high"]},
        )
    plan = _candidate()
    assert plan.candidate_only and plan.mode == "planner_executor"
    assert plan.planner_read_only and plan.requires_plan_confirmation
    payload = json.dumps(plan.to_dict())
    assert "planner-model" not in payload and "settings-fixture" not in payload
    assert "candidate_only" in payload and '"effective_mode": "direct"' in payload


@pytest.mark.parametrize("updates", [
    {"objective": "different goal"}, {"acceptance_items": ["different test"]},
    {"write_scopes": ["src/other"]}, {"budget_ref": "different-budget"},
    {"max_tokens": 30_000}, {"max_cost_micro_usd": 1_000_000},
    {"workspace_version": "other:clean"},
    {"write_scopes": (), "execution_permission": "read_only"},
])
def test_authorization_fields_are_frozen(updates: dict[str, Any]) -> None:
    assert _freeze(**updates).plan_revision != _freeze().plan_revision


@pytest.mark.parametrize("role", ["planner", "executor", "reviewer"])
def test_each_role_effort_and_route_is_frozen(role: str) -> None:
    cfg = _config()
    changed = cfg.model_copy(update={
        role: getattr(cfg, role).model_copy(update={"effort": "medium"}),
    })
    assert _freeze(_candidate(_settings(changed))).plan_revision != _freeze().plan_revision
    base = _settings(cfg)
    changed_route = base.model_copy(update={"base_url": "https://fixture.invalid/v2"})
    assert _freeze(_candidate(changed_route)).plan_revision != _freeze().plan_revision


def test_replan_limit_settings_revision_and_confirmation_conditions() -> None:
    original = _freeze()
    assert _freeze(_candidate(_settings(_config(replan_limit=2)))).plan_revision != (
        original.plan_revision
    )
    assert _freeze(_candidate(settings_revision="settings-fixture-2")).plan_revision != (
        original.plan_revision
    )
    for plan in (
        replace(_candidate(), requires_plan_confirmation=False),
        replace(_candidate(), planner_read_only=False),
        replace(_candidate(), confirmation_policy="implicit"),
        replace(_candidate(), routes=()),
    ):
        with pytest.raises(OrchestrationContractError):
            _freeze(plan)


@pytest.mark.parametrize("updates", [
    {"objective": ""}, {"acceptance_items": []}, {"max_tokens": 0},
    {"max_cost_micro_usd": True}, {"budget_ref": ""}, {"write_scopes": []},
    {"write_scopes": ["../outside"]}, {"write_scopes": ["C:/outside"]},
    {"write_scopes": ["/absolute"]}, {"write_scopes": ["src/.. /outside"]},
    {"write_scopes": [".git/config"]},
    {"write_scopes": ["src"], "execution_permission": "read_only"},
    {"objective": "x" * 17000},
])
def test_incomplete_or_unbounded_contract_rejected(updates: dict[str, Any]) -> None:
    with pytest.raises(OrchestrationContractError):
        _freeze(**updates)


def test_confirm_and_handoff_reject_stale_unconfirmed_or_expanded_goal() -> None:
    contract = _freeze()
    with pytest.raises(OrchestrationContractError, match="显式确认"):
        _handoff(contract)
    for args in (
        {"expected_plan_revision": "old"}, {"current_workspace_version": "dirty"},
        {"current_settings_revision": "changed"}, {"approval_ref": ""},
        {"approved_budget_ref": ""},
    ):
        with pytest.raises(OrchestrationContractError):
            _confirmed(contract, **args)
    with pytest.raises(OrchestrationContractError):
        _confirmed(replace(contract, objective="tampered"))
    confirmed = _confirmed(contract)
    handoff = _handoff(confirmed, requested_write_scopes=["src/xsgent/app/orchestration.py"])
    assert handoff["candidate_only"] and handoff["effective_mode"] == "direct"
    assert handoff["objective"] == "implement preset"
    assert handoff["acceptance_items"] == ["pytest passes"]
    assert handoff["evidence_refs"] == ["src/xsgent/config.py:1"]
    for args in (
        {"objective": "arbitrary different objective"},
        {"current_workspace_version": "different workspace"},
        {"current_settings_revision": "changed"},
        {"approval_ref": "other"},
        {"approved_budget_ref": "other"},
        {"remaining_tokens": 0},
        {"writer_state": "unknown"},
        {"requested_write_scopes": ["src/xsgent/other"]},
    ):
        with pytest.raises(OrchestrationContractError):
            _handoff(confirmed, **args)


def test_replan_is_bounded_unconfirmed_and_never_resets_budget() -> None:
    asleep = _freeze()
    assert not _replan(asleep).allowed
    contract = _confirmed(asleep)
    for args in (
        {"writer_state": "unknown"}, {"writer_state": "active"},
        {"current_replans_used": 1}, {"current_workspace_version": "new"},
        {"remaining_tokens": 0}, {"remaining_cost_micro_usd": 0},
        {"remaining_tokens": contract.max_tokens + 1}, {"budget_exhausted": True},
        {"scope_expansion": True}, {"trigger": "user_redirect"},
        {"trigger": "single_tool_error"},
    ):
        assert not _replan(contract, **args).allowed
    decision = _replan(contract)
    assert decision.allowed and decision.next_stage == OrchestrationStage.REPLAN_REQUIRED
    assert decision.requires_user_approval and decision.proposed_contract is not None
    proposal = decision.proposed_contract
    assert proposal.replans_used == 1 and proposal.plan_revision != contract.plan_revision
    assert proposal.budget_ref == contract.budget_ref and proposal.max_tokens == contract.max_tokens
    assert not proposal.confirmed and not _replan(proposal).allowed
    # Neither stale revision nor reused old approval can authorize a new one.
    with pytest.raises(OrchestrationContractError, match="旧确认"):
        _confirmed(proposal)
    assert not _replan(
        contract, expected_plan_revision=proposal.plan_revision, current_replans_used=1,
    ).allowed
    reconfirmed = _confirmed(proposal, approval_ref="approval-2")
    over_limit = _replan(reconfirmed, approval_ref="approval-2")
    assert not over_limit.allowed and over_limit.reason == "replan_limit_reached"


async def test_reload_non_direct_draft_does_not_dispatch_any_extra_role(tmp_path: Path) -> None:
    from xsgent.agent.session import SessionStore
    from xsgent.agent.tools import build_default_registry
    from xsgent.app import preferences
    from xsgent.app.turns import run_agent_turn
    from xsgent.llm import AssistantTurn, StreamEvent, TokenUsage, TurnComplete

    base = _settings()
    preferences.save_settings(base, _settings(_config()))
    reloaded = preferences.load_tui_settings(base)
    assert reloaded.orchestration.mode == "planner_executor"
    calls: list[tuple[str, str | None]] = []

    class FakeLLM:
        def __init__(self, settings: Settings) -> None:
            self.model_name = settings.model
            self.effort = settings.reasoning_effort

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None,
        ) -> AsyncIterator[StreamEvent]:
            del messages, tools
            calls.append((self.model_name, self.effort))
            yield TurnComplete(
                AssistantTurn(content="direct result", tool_calls=[]),
                usage=TokenUsage(10, 5, 15),
            )

        async def aclose(self) -> None:
            pass

    class Sink:
        def __getattr__(self, _name: str):
            return lambda *_args, **_kwargs: None

    store = SessionStore(tmp_path / "sessions")
    for settings in (base, reloaded):
        session = store.create(tmp_path)
        session.title = "fixture"  # exclude unrelated title generation
        answer = await run_agent_turn(
            settings, "simple task", build_default_registry(tmp_path), session,
            cast(Any, Sink()), responders=[], llm_cls=FakeLLM,
            is_interactive=lambda: False, max_turns_override=2,
        )
        assert answer == "direct result"
    assert calls == [("base-model", "medium"), ("base-model", "medium")]
