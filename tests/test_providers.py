"""模型来源：配置解析与保存、模型名路由、汇总的模型列表、界面表单校验与连通性测试。"""

from __future__ import annotations

import json
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import SecretStr

from xsgent import llm as llm_module
from xsgent import model_catalog
from xsgent.app import providers as service
from xsgent.config import (
    ConfigError,
    ModelPrice,
    ProviderConfig,
    Settings,
    build_provider,
    find_model_price,
    load_saved_providers,
    load_settings,
    normalize_reasoning_effort,
    provider_api_key,
    providers_path,
    resolve_model,
    save_providers,
)
from xsgent.llm import LLM, AssistantTurn, LLMError, StreamEvent, TextDelta, TurnComplete
from xsgent.model_catalog import ModelListError, model_choices, model_groups, provider_models


def _provider(**overrides: Any) -> ProviderConfig:
    data: dict[str, Any] = {
        "id": "relay",
        "base_url": "https://relay.test/v1",
        "api_key": "sk-relay-0123456789abcdef",
    }
    source = overrides.pop("source", "ui")
    return build_provider({**data, **overrides}, source=source)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "api_key": SecretStr("k"),
        "base_url": "http://gw.test/v1",
        "model": "m-a",
    }
    return Settings(**{**base, **overrides})


# ---- 配置 -------------------------------------------------------------------------


def test_provider_fields_are_validated_with_readable_errors() -> None:
    provider = _provider(api="anthropic", models="claude-a\nclaude-b, claude-a", name=" 中转 ")
    assert (provider.api, provider.models, provider.name) == (
        "anthropic",
        ("claude-a", "claude-b"),
        "中转",
    )
    assert build_provider({"id": "g", "api": "gemini", "api_key": "k"}).base_url == (
        "https://generativelanguage.googleapis.com/v1beta"
    )
    for bad, message in (
        ({"id": "Bad Id"}, "不合法"),
        ({"id": "default"}, "换一个 id"),
        ({"api": "grpc"}, "api 只能是"),
        ({"base_url": "ftp://x"}, "http://"),
        ({"api_key_env": "1BAD"}, "环境变量名"),
        ({"max_output_tokens": 0}, "正整数"),
        ({"enabled": "yes"}, "true 或 false"),
    ):
        with pytest.raises(ValueError, match=message):
            _provider(**bad)


def test_saved_providers_round_trip_and_stay_private() -> None:
    save_providers([_provider(), _provider(id="from-file", source="config")])
    path = providers_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    saved = json.loads(path.read_text(encoding="utf8"))["providers"]
    assert [item["id"] for item in saved] == ["relay"]  # 写在 config.toml 里的不归这里存
    (loaded,) = load_saved_providers()
    assert loaded.api_key is not None
    assert loaded.api_key.get_secret_value() == "sk-relay-0123456789abcdef"
    path.write_text("{ broken", encoding="utf8")
    assert load_saved_providers() == ()  # 文件坏了不影响启动


def test_settings_load_providers_from_file_and_ui(tmp_path: Path) -> None:
    """config.toml 的 [providers.x] 与界面保存的合并；只有其他来源时不要求顶层密钥。"""
    config = tmp_path / "config.toml"
    config.write_text(
        'model = "relay/big"\nreasoning_effort = "high"\n'
        '[providers.relay]\nbase_url = "https://file.test/v1"\napi_key_env = "RELAY_KEY"\n'
        '[providers.claude]\napi = "anthropic"\napi_key = "sk-ant"\nmodels = ["c-1"]\n',
        encoding="utf8",
    )
    save_providers([_provider(base_url="https://ui.test/v1"), _provider(id="extra")])
    settings = load_settings(env={}, path=config)
    assert settings.api_key.get_secret_value() == "" and settings.reasoning_effort == "high"
    assert [(p.id, p.source, p.base_url) for p in settings.providers] == [
        ("relay", "ui", "https://ui.test/v1"),  # 同 id：界面的覆盖配置文件的
        ("claude", "config", "https://api.anthropic.com"),
        ("extra", "ui", "https://relay.test/v1"),
    ]
    providers_path().unlink()
    config.write_text('model = "x"\n', encoding="utf8")
    with pytest.raises(ConfigError, match="未配置 API key"):
        load_settings(env={}, path=config)
    config.write_text('api_key = "k"\napi = "soap"\n', encoding="utf8")
    with pytest.raises(ConfigError, match="api 只能是"):
        load_settings(env={}, path=config)


def test_reasoning_effort_values() -> None:
    assert [normalize_reasoning_effort(v) for v in (None, "", "auto", "High", "none")] == [
        None,
        None,
        None,
        "high",
        "off",
    ]
    with pytest.raises(ValueError, match="思考强度"):
        normalize_reasoning_effort("extreme")


# ---- 路由 -------------------------------------------------------------------------


def test_model_names_route_to_their_provider() -> None:
    settings = _settings(providers=(_provider(), _provider(id="off", enabled=False)))
    route = resolve_model(settings, "relay/vendor/model-x")
    assert (route.provider.id, route.model, route.name) == (
        "relay",
        "vendor/model-x",
        "relay/vendor/model-x",
    )
    plain = resolve_model(settings, "deepseek/deepseek-chat")  # 不是来源 id：整串是模型名
    assert (plain.provider.id, plain.model) == ("default", "deepseek/deepseek-chat")
    forced = resolve_model(settings, "default/relay/x")
    assert (forced.provider.id, forced.model, forced.name) == ("default", "relay/x", "relay/x")
    assert resolve_model(settings, "relay/").provider.id == "default"


def test_provider_key_comes_from_env_first() -> None:
    provider = _provider(api_key_env="RELAY_KEY")
    assert provider_api_key(provider, {"RELAY_KEY": " from-env "}) == "from-env"
    assert provider_api_key(provider, {}) == "sk-relay-0123456789abcdef"
    with pytest.raises(ConfigError, match="RELAY_KEY"):
        provider_api_key(_provider(api_key=None, api_key_env="RELAY_KEY"), {})
    with pytest.raises(ConfigError, match="没有配置 API key"):
        provider_api_key(_provider(api_key=None), {})


def test_price_falls_back_to_the_bare_model_id() -> None:
    cheap = ModelPrice(model="big", input_per_million=1.0)
    exact = ModelPrice(model="relay/big", input_per_million=9.0)
    assert (
        find_model_price(_settings(providers=(_provider(),), pricing=(cheap,)), "relay/big")
        is cheap
    )
    both = _settings(providers=(_provider(),), pricing=(cheap, exact))
    assert find_model_price(both, "relay/big") is exact


def test_llm_uses_the_providers_endpoint_and_model(monkeypatch: Any) -> None:
    """openai-chat 形式的来源：SDK 客户端用来源自己的地址与密钥，请求里是裸模型 id。"""
    import openai

    made: dict[str, Any] = {}

    class FakeOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            made.update(kwargs)

    monkeypatch.setattr(openai, "AsyncOpenAI", FakeOpenAI)
    settings = _settings(
        providers=(_provider(), _provider(id="off", enabled=False)), model="relay/big"
    )
    client = LLM(settings)
    client._api()
    assert (made["base_url"], made["api_key"]) == (
        "https://relay.test/v1",
        "sk-relay-0123456789abcdef",
    )
    assert client._route.model == "big"
    with pytest.raises(LLMError, match="已停用"):
        LLM(settings.model_copy(update={"model": "off/x"}))._api()


# ---- 模型列表 ---------------------------------------------------------------------


def test_choices_list_every_enabled_provider() -> None:
    relay = _provider()
    manual = _provider(id="claude", api="anthropic", models=["c-2", "c-1"])
    cache = model_catalog._load()
    cache["http://gw.test/v1"] = (1.0, ["m-a", "m-b"])
    cache[model_catalog.provider_cache_key(relay)] = (1.0, ["big", "small"])
    cache[model_catalog.provider_cache_key(manual)] = (1.0, ["ignored-because-manual"])
    settings = _settings(providers=(relay, manual, _provider(id="off", enabled=False)))
    assert model_choices(settings) == [
        "m-a",
        "m-b",
        "relay/big",
        "relay/small",
        "claude/c-2",
        "claude/c-1",
    ]
    assert provider_models(manual) == ["c-2", "c-1"]
    groups = model_groups(settings)
    assert [(g.provider.id, len(g.models)) for g in groups] == [
        ("default", 2),
        ("relay", 2),
        ("claude", 2),
    ]
    assert groups[1].models[0] == ("relay/big", "big")


# ---- 界面表单 ---------------------------------------------------------------------


def test_form_keeps_the_stored_key_and_rejects_bad_tables() -> None:
    existing = (_provider(), _provider(id="filed", source="config"))
    form = [
        {"id": "relay", "baseUrl": "https://new.test/v1", "apiKey": "", "models": "a\nb"},
        {"id": "filed", "baseUrl": "https://ignored.test"},  # 配置文件里的：跳过
        {"id": "default", "baseUrl": "https://ignored.test"},
        {"id": "fresh", "api": "gemini", "apiKeyEnv": "GEMINI_KEY"},
    ]
    relay, fresh = service.parse_providers(form, existing)
    assert relay.base_url == "https://new.test/v1" and relay.models == ("a", "b")
    assert relay.api_key is not None and relay.api_key.get_secret_value().startswith("sk-relay")
    assert (fresh.api, fresh.api_key_env) == ("gemini", "GEMINI_KEY")
    with pytest.raises(ValueError, match="重复"):
        service.parse_providers([form[0], form[0]], existing)
    with pytest.raises(ValueError, match="还没有填 API key"):
        service.parse_providers([{"id": "nokey", "baseUrl": "https://x.test"}], existing)
    disabled = service.parse_providers([{"id": "nokey", "enabled": False}], existing)
    assert not disabled[0].enabled  # 停用的可以先不填密钥


def test_apply_saves_and_rows_never_expose_the_key() -> None:
    filed = _provider(id="filed", source="config")
    settings = service.apply_providers(_settings(providers=(filed,)), (_provider(),))
    assert [p.id for p in settings.providers] == ["filed", "relay"]
    assert [p.id for p in load_saved_providers()] == ["relay"]
    rows = service.provider_rows(settings)
    assert [(row["id"], row["readonly"]) for row in rows] == [
        ("default", True),
        ("filed", True),
        ("relay", False),
    ]
    assert rows[2]["keyPreview"] == "sk-re…cdef" and rows[2]["hasKey"]
    assert "0123456789" not in json.dumps(rows)
    assert service.key_preview(_provider(api_key="short")) == "•••••"


# ---- 连通性测试 -------------------------------------------------------------------


class _FakeLLM:
    replies: ClassVar[list[Any]] = []
    seen: ClassVar[list[Settings]] = []

    def __init__(self, settings: Settings) -> None:
        self.seen.append(settings)

    async def stream_turn(self, messages: list[Any]) -> AsyncIterator[StreamEvent]:
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        yield TextDelta(reply)
        yield TurnComplete(AssistantTurn(content=reply))

    async def aclose(self) -> None:
        pass


@pytest.fixture
def fake_llm(monkeypatch: Any) -> type[_FakeLLM]:
    _FakeLLM.replies, _FakeLLM.seen = [], []
    monkeypatch.setattr(service, "LLM", _FakeLLM)
    return _FakeLLM


async def test_connectivity_lists_then_chats(monkeypatch: Any, fake_llm: type[_FakeLLM]) -> None:
    async def listing(settings: Settings, provider: ProviderConfig, **_: Any) -> list[str]:
        return ["big", "small"]

    monkeypatch.setattr(model_catalog, "fetch_provider_models", listing)
    fake_llm.replies = ["pong"]
    draft = _provider(id="unsaved", enabled=False)  # 表单里还没保存、也没启用的来源
    result = await service.test_provider(_settings(reasoning_effort="high"), draft)
    assert result.ok and result.model == "big" and result.models == 2
    assert result.steps[0] == "✓ 模型列表：2 个" and result.steps[1].startswith("✓ 对话（big）")
    trial = fake_llm.seen[0]
    assert trial.model == "unsaved/big" and trial.llm_max_retries == 0
    assert trial.reasoning_effort is None and trial.providers[-1].enabled


async def test_connectivity_reports_what_failed(monkeypatch: Any, fake_llm: type[_FakeLLM]) -> None:
    async def unauthorized(*_: Any, **__: Any) -> list[str]:
        raise ModelListError("API 请求失败（HTTP 401）：bad key")

    async def no_listing(*_: Any, **__: Any) -> list[str]:
        raise ModelListError("该接口不提供模型列表，请手动填写模型名")

    monkeypatch.setattr(model_catalog, "fetch_provider_models", unauthorized)
    denied = await service.test_provider(_settings(), _provider())
    assert not denied.ok and "鉴权失败" in denied.summary and not fake_llm.seen

    monkeypatch.setattr(model_catalog, "fetch_provider_models", no_listing)
    unknown = await service.test_provider(_settings(), _provider())
    assert not unknown.ok and "没有可测试的模型" in unknown.steps[-1]

    fake_llm.replies = [LLMError("API 请求失败（HTTP 404）：no such model"), "pong"]
    broken = await service.test_provider(_settings(), _provider(models=["ghost"]))
    assert not broken.ok and broken.model == "ghost" and "no such model" in broken.summary
    fine = await service.test_provider(_settings(), _provider(), model="named")
    assert fine.ok and fine.model == "named" and fine.steps[0].startswith("–")


def test_llm_module_keeps_its_public_names() -> None:
    assert llm_module.LLMError is LLMError
