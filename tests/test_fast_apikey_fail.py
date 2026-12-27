"""缺 API key / 来源停用时的快速失败与 Web 配置引导测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from xsgent.agent.session import Session, SessionStore
from xsgent.agent.tools import ToolRegistry
from xsgent.app.turns import run_agent_turn_unlocked
from xsgent.config import ProviderConfig, Settings
from xsgent.llm import LLMError, is_model_configured, validate_model_ready
from xsgent.web.hub import Hub


def _no_key_settings() -> Settings:
    return Settings(api_key=SecretStr(""), model="gpt-4o-mini")


def test_validate_model_ready_missing_key_and_disabled_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XSGENT_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings = _no_key_settings()
    assert not is_model_configured(settings)
    with pytest.raises(LLMError) as exc_info:
        validate_model_ready(settings)
    assert exc_info.value.kind == "config_error"
    assert exc_info.value.retryable is False
    assert "API key" in str(exc_info.value)

    disabled = Settings(
        api_key=SecretStr(""),
        model="p1/my-model",
        providers=(
            ProviderConfig(
                id="p1",
                name="测试来源",
                api="openai-chat",
                base_url="https://example.invalid/v1",
                api_key=SecretStr("sk-test"),
                enabled=False,
            ),
        ),
    )
    assert not is_model_configured(disabled, "p1/my-model")
    with pytest.raises(LLMError) as disabled_exc:
        validate_model_ready(disabled, "p1/my-model")
    assert disabled_exc.value.kind == "config_error"
    assert "已停用" in str(disabled_exc.value)

    configured = Settings(api_key=SecretStr("sk-ok"), model="gpt-4o-mini")
    assert is_model_configured(configured)
    validate_model_ready(configured)


@pytest.mark.asyncio
async def test_run_agent_turn_fails_fast_before_mcp_status_or_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XSGENT_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings = _no_key_settings()
    session = Session(id="fast-fail-1", created_at="2026-01-01T00:00:00Z", cwd=str(tmp_path))
    registry = ToolRegistry(tmp_path)

    class _RecordingPrinter:
        def __init__(self) -> None:
            self.started_status = False
            self.statuses: list[Any] = []

        def start_status(self) -> None:
            self.started_status = True

        def status(self, phase: Any, detail: str = "") -> None:
            self.statuses.append((phase, detail))

        def notice(self, message: str) -> None:
            del message

        def finish(self, *, completed: bool = True) -> None:
            del completed

    class _ExplodingExtensions:
        def __init__(self) -> None:
            self.prepare_called = False
            self.snapshot = None

        async def prepare_turn_state(self, *args: Any, **kwargs: Any) -> Any:
            self.prepare_called = True
            raise AssertionError("缺 API key 时不应等待 MCP/扩展准备")

    printer = _RecordingPrinter()
    extensions = _ExplodingExtensions()

    with pytest.raises(LLMError) as exc_info:
        await run_agent_turn_unlocked(
            settings,
            "1",
            registry,
            session,
            printer,  # type: ignore[arg-type]
            extensions=extensions,  # type: ignore[arg-type]
        )

    assert exc_info.value.kind == "config_error"
    assert not extensions.prepare_called
    assert not printer.started_status
    assert printer.statuses == []


@pytest.mark.asyncio
async def test_web_hub_missing_key_emits_settings_action_and_meta_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XSGENT_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    store = SessionStore(tmp_path / "sessions")
    settings = _no_key_settings()
    hub = Hub(settings=settings, store=store, root=tmp_path)
    try:
        created = store.create(cwd=str(tmp_path))
        view = await hub._open(created.id)
        meta = hub._meta(view)
        assert meta["modelConfigured"] is False
        assert meta["modelProvider"] == "default"

        await hub._execute_turn(view, "1")

        assert view.state == "failed"
        error_items = [
            item.payload()
            for item in view.renderer.items
            if item.kind == "system" and item.data.get("level") == "error"
        ]
        assert len(error_items) == 1
        assert "API key" in error_items[0]["text"]
        assert error_items[0]["action"] == {
            "kind": "open_settings",
            "tab": "模型来源",
            "provider": "default",
            "label": "前往配置模型与 API",
        }
        # 缺 API key 时直接快速失败：没有进入「思考中」状态，也没有产生耗时/用量记录
        assert view.renderer.status_payload()["active"] is False
        assert not any(item.kind == "usage" for item in view.renderer.items)

        # 配置好 key 后 meta 立即变为 modelConfigured=True
        hub.settings = Settings(api_key=SecretStr("sk-configured"), model="gpt-4o-mini")
        assert hub._meta(view)["modelConfigured"] is True
    finally:
        await hub.aclose()


def test_hub_llm_error_action_for_auth_401(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    hub = Hub(
        settings=Settings(api_key=SecretStr("sk-bad"), model="gpt-4o-mini"),
        store=store,
        root=tmp_path,
    )
    fake_view = AsyncMock()
    fake_view.session.model = None
    action = hub._llm_error_action(
        fake_view, LLMError("认证失败：API key 无效", status_code=401, kind="auth")
    )
    assert action is not None
    assert action["kind"] == "open_settings"
    assert action["tab"] == "模型来源"
    assert action["provider"] == "default"

    unrelated = hub._llm_error_action(
        fake_view, LLMError("网络连接超时", status_code=504, kind="timeout")
    )
    assert unrelated is None
