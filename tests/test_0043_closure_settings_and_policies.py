"""0043 剩余代码项回归：模型上下文画像 GUI/CAS、价格覆盖合并、effort 门禁与建议防竞态。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.approval import ApprovalService
from xsgent.agent.context_policy import ContextRatioProfile
from xsgent.agent.loop import Agent
from xsgent.agent.runtime_config import AgentDependencies, AgentOptions
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import ToolRegistry
from xsgent.app import preferences
from xsgent.app import settings as app_settings
from xsgent.app.audit.economics import effective_model_prices
from xsgent.app.settings_cas import read_settings_snapshot
from xsgent.config import (
    ModelContextProfile,
    ModelPrice,
    OrchestrationConfig,
    RuntimePolicy,
    Settings,
)
from xsgent.web import hub as web_hub
from xsgent.web.hub_types import View
from xsgent.web.transcript import WebRenderer


def _base_settings() -> Settings:
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://127.0.0.1:9999/v1",
        model="demo-model",
    )


def test_model_context_profiles_and_orchestration_persist_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("xsgent.config.xsgent_home", lambda: tmp_path)
    monkeypatch.setattr("xsgent.app.preferences.xsgent_home", lambda: tmp_path)
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))

    base = _base_settings()
    _, rev = read_settings_snapshot(lambda: None)
    result = app_settings.save_all_settings(
        app_settings.SettingsSaveRequest(
            base=base,
            current=base,
            model="demo-model",
            base_url=base.base_url,
            proxy="",
            judge_model="",
            user_name="Tester",
            agent_name="xSgent",
            model_context_profiles={
                "demo-model": {"window_tokens": 180000, "ratios": {"auto_compact_pct": 75}}
            },
            orchestration_preset="planner_executor",
            expected_revision=rev,
        )
    )
    assert result.settings.model_context_profiles["demo-model"].window_tokens == 180000
    assert result.settings.model_context_profiles["demo-model"].ratios is not None
    assert result.settings.model_context_profiles["demo-model"].ratios.auto_compact_pct == 75
    assert result.settings.orchestration.mode == "planner_executor"

    reloaded = preferences.load_tui_settings(base)
    assert reloaded.model_context_profiles["demo-model"].window_tokens == 180000
    assert reloaded.orchestration.mode == "planner_executor"

    # Invalid profile fails before writing disk
    before_bytes = (tmp_path / "tui-settings.json").read_bytes()
    with pytest.raises(ValueError):
        app_settings.save_all_settings(
            app_settings.SettingsSaveRequest(
                base=base,
                current=reloaded,
                model="demo-model",
                base_url=base.base_url,
                proxy="",
                judge_model="",
                user_name="Tester",
                agent_name="xSgent",
                model_context_profiles={"demo-model": {"window_tokens": 100}},
                expected_revision=result.settings_revision,
            )
        )
    assert (tmp_path / "tui-settings.json").read_bytes() == before_bytes


def test_effective_model_prices_merges_user_overrides_without_fabricating() -> None:
    base_map = {
        "m1": ModelPrice(model="m1", input_per_million=1.0, output_per_million=2.0),
    }
    s = _base_settings().model_copy(
        update={
            "pricing": (
                ModelPrice(model="m1", input_per_million=1.5, output_per_million=3.0),
                ModelPrice(
                    model="synthetic-route/model-b",
                    input_per_million=2.5,
                    output_per_million=10.0,
                    cached_input_per_million=0.5,
                ),
            )
        }
    )
    merged = effective_model_prices(s, base_prices=base_map)
    assert merged["m1"].input_per_million == 1.5
    assert merged["synthetic-route/model-b"].output_per_million == 10.0
    assert "unpriced-model" not in merged


class _UnsupportedEffortLLM:
    supports_reasoning_effort = False


def test_effort_policy_enforce_marks_unsupported_and_holds_base(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    reg = ToolRegistry(tmp_path)
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=_UnsupportedEffortLLM(),  # type: ignore[arg-type]
            registry=reg,
            approval_service=ApprovalService(session),
        ),
        options=AgentOptions(
            model="demo-model",
            reasoning_effort="high",
            policy=RuntimePolicy(effort_policy_mode="enforce"),
        ),
    )
    chosen, enforce = agent._maybe_record_effort_policy(session, step=1)
    assert enforce is False
    assert chosen == "high"
    raw_lines = store.path_for(session.id).read_text(encoding="utf-8").splitlines()
    eff_events = [
        json.loads(line)
        for line in raw_lines
        if line.strip() and json.loads(line).get("type") == "harness/effort_policy"
    ]
    assert eff_events
    ev = eff_events[-1]
    assert ev["applied"] is False
    assert ev["unsupported"] is True
    assert ev["reason"] == "unsupported_by_provider"


def test_web_hub_suggest_drops_stale_result_after_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    async def _slow_suggest(_settings: Any, _session: Any) -> list[Any]:
        await gate.wait()
        return ["stale suggestion"]

    monkeypatch.setattr(web_hub.suggest, "suggest_followups", _slow_suggest)
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    hub = web_hub.Hub(settings=_base_settings(), root=tmp_path, store=store)
    view = View(session=session, root=tmp_path, renderer=WebRenderer(session, lambda _msg: None))

    async def _run() -> None:
        task = asyncio.create_task(hub._suggest(view))
        await asyncio.sleep(0)
        # Cancel / supersede while in-flight
        hub._cancel_suggestions(view, reason="new_input")
        gate.set()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(_run())
    assert view.suggestions == []
    assert view.suggestion_items == []
    assert (
        ModelContextProfile(window_tokens=128000, ratios=ContextRatioProfile()).window_tokens
        == 128000
    )
    assert OrchestrationConfig().mode == "direct"
