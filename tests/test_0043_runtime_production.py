"""0043: real CLI agent assembly with only scripted fake model requests."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from xsgent import cli, model_catalog
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import Tool, ToolContext, build_default_registry
from xsgent.config import ConfigError, ModelContextProfile, Settings, load_settings
from xsgent.context_policy import ContextRatioProfile
from xsgent.llm import AssistantTurn, StreamEvent, TokenUsage, ToolCall, TurnComplete


class Renderer:
    def __init__(self) -> None:
        self.notices: list[str] = []

    def notice(self, message: str) -> None:
        self.notices.append(message)

    def __getattr__(self, _name: str) -> Any:
        return lambda *_a, **_k: None


def test_context_profiles_load_and_route_clamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'model = "test-model"\n'
        'tool_exposure_profile = "compact"\n'
        "max_context_tokens = 128000\n"
        "[context_ratio_profile]\nwarning_pct = 30\nauto_compact_pct = 40\n"
        "phase_early_pct = false\nordinary_early_pct = false\n"
        '[model_context_profiles."test-model"]\nwindow_tokens = 512000\n',
        encoding="utf-8",
    )
    settings = load_settings(env={"XSGENT_API_KEY": "fake"})
    assert settings.max_context_tokens == 128_000
    assert settings.max_context_tokens_explicit
    assert settings.tool_exposure_profile == "compact"
    assert model_catalog.configured_context_budget(settings, "test-model")[0] == 512_000
    assert model_catalog.configured_context_budget(settings, "other")[0] == 128_000
    profile = model_catalog.model_context_ratios(settings)
    assert (
        profile is not None and profile.auto_compact_pct == 40 and profile.phase_early_pct is None
    )
    monkeypatch.setattr(model_catalog, "model_context_window", lambda *_: 64_000)
    assert model_catalog.effective_context_budget(settings)[0] == 64_000
    assert model_catalog.effective_context_budget(Settings(api_key=SecretStr("fake")))[0] == 64_000
    monkeypatch.setattr(model_catalog, "model_context_window", lambda *_: 1_000_000)
    assert model_catalog.effective_context_budget(Settings(api_key=SecretStr("fake")))[0] == 256_000
    assert model_catalog.effective_context_budget(settings)[0] == 512_000
    cfg.write_text("[context_ratio_profile]\nauto_compact_pct = 20\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="比例"):
        load_settings(env={"XSGENT_API_KEY": "fake"})


async def test_cli_real_turn_compacts_at_ratio_and_emits_effective_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    settings = Settings(
        api_key=SecretStr("fake"),
        model="test-model",
        tool_exposure_profile="compact",
        model_context_profiles={
            "test-model": ModelContextProfile(
                window_tokens=200_000,
                ratios=ContextRatioProfile(
                    warning_pct=30,
                    auto_compact_pct=40,
                    keep_recent_pct=12.5,
                    phase_early_pct=None,
                    ordinary_early_pct=None,
                ),
            ),
        },
    )
    calls: list[tuple[str, list[Any]]] = []

    class FakeLLM:
        context_window = 128_000
        output_token_reserve = 2_000

        def __init__(self, _settings: Any) -> None:
            pass

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            calls.append(("main" if tools else "aux", list(tools or [])))
            yield TurnComplete(
                AssistantTurn(content="handoff" if tools is None else "done"),
                usage=TokenUsage(100, 10, 110),
            )

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cli, "LLM", FakeLLM)
    root = tmp_path / "ws"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    session.set_title("Existing title")
    for _ in range(3):
        session.append_message({"role": "user", "content": "old question " * 8_000})
        session.append_message({"role": "assistant", "content": "old answer " * 8_000})
    result = await cli._run_agent_turn(
        settings,
        "new request",
        build_default_registry(root),
        session,
        cast(Any, Renderer()),
        responders=[],
    )
    assert result == "done"
    assert [kind for kind, _ in calls] == ["aux", "main"]
    assert session.compaction_count == 1
    names = {tool["function"]["name"] for tool in calls[-1][1]}
    assert {"read_file", "run_command", "mcp_search_tools", "mcp_call_tool", "verify"} <= names
    assert "property_test" not in names and "speculate_hypotheses" not in names
    rows = [
        ev for ev in store.read_events(session.id) if ev.get("type") == "context/budget_resolved"
    ]
    assert rows
    row = rows[-1]
    assert row["configured_window"] == 200_000
    assert row["effective_window"] == 128_000
    assert row["usable_input_cap"] == 126_000
    assert row["auto_compact_tokens"] == 51_200
    assert row["keep_recent_tokens"] == 16_000
    assert row["estimated_with_reserve"] <= row["effective_window"]


async def test_cli_repeated_read_notice_and_real_discovery_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    settings = Settings(
        api_key=SecretStr("fake"),
        model="fake",
        tool_exposure_profile="compact",
        max_turns=20,
    )
    invoked: list[int] = []
    model_calls = 0

    class FakeLLM:
        context_window = 256_000
        output_token_reserve = 1_000

        def __init__(self, _settings: Any) -> None:
            pass

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            del messages
            nonlocal model_calls
            assert tools
            names = {tool["function"]["name"] for tool in tools}
            assert "property_test" not in names and "mcp_call_tool" in names
            model_calls += 1
            call = ToolCall(
                str(model_calls),
                "mcp_call_tool",
                json.dumps({"name": "property_test", "arguments": {"index": model_calls}}),
            )
            turn = (
                AssistantTurn(content="", tool_calls=[call])
                if model_calls <= 10
                else AssistantTurn(content="done")
            )
            yield TurnComplete(turn, usage=TokenUsage(100, 10, 110))

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cli, "LLM", FakeLLM)
    root = tmp_path / "ws"
    root.mkdir()
    registry = build_default_registry(root).fork(include=lambda t: t.name != "property_test")

    async def probe(args: dict[str, Any], ctx: ToolContext) -> str:
        del ctx
        invoked.append(args["index"])
        return "same already observed evidence"

    registry.register(Tool("property_test", "fake readonly probe", None, probe, read_only=True))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    renderer = Renderer()
    result = await cli._run_agent_turn(
        settings,
        "inspect",
        registry,
        session,
        cast(Any, renderer),
        responders=[],
    )
    assert result == "done"
    assert invoked == list(range(1, 11))
    assert model_calls == 11
    notices = [
        ev for ev in store.read_events(session.id) if ev.get("type") == "turn/progress_notice"
    ]
    assert len(notices) == 1 and notices[0]["reason"] == "readonly_stall"
    assert any("连续 8 步只读探索" in notice for notice in renderer.notices)
