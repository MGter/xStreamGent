"""0045 S01/S02/S03/S05/S06: fake providers only, real settings/runtime parsing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent import web_search
from xsgent.app.settings import SettingsSaveRequest, save_all_settings, web_search_settings_payload
from xsgent.app.settings_cas import compute_settings_revision
from xsgent.app.sources import test_search_source as probe
from xsgent.app.sources import validate_search_sources
from xsgent.config import (
    ConfigError,
    ProviderConfig,
    Settings,
    load_web_search_sources_store,
    load_web_search_store,
    resolve_search_source_config,
    resolve_web_search_config,
    save_web_search_sources_store,
    save_web_search_store,
    web_search_store_path,
)

KEY = "fake-key-do-not-leak-01234"
ENV = {"MODEL_TOKEN": KEY, "DEEPSEEK_API_KEY": "unrelated-ds-secret"}


def _provider(**kw: Any) -> ProviderConfig:
    return ProviderConfig(
        **{
            "id": "model-gw",
            "api": "openai-chat",
            "base_url": "https://model.example/v1",
            "api_key_env": "MODEL_TOKEN",
            **kw,
        }
    )


def _row(**kw: Any) -> dict[str, Any]:
    return {"id": "one", "name": "Example", "protocol": "deepseek", **kw}


def _sources(*rows: dict[str, Any], enabled: bool = True, default: str = "one") -> dict[str, Any]:
    return {
        "schemaVersion": 2,
        "enabled": enabled,
        "defaultSourceId": default,
        "sources": list(rows),
    }


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    ("override", "provider"),
    [
        ({"endpoint": "https://evil.example/v1"}, _provider()),
        ({"endpoint": "http://model.example/v1"}, _provider()),
        ({"endpoint": "https://model.example:444/v1"}, _provider()),
        ({"endpoint": "https://model.example:0/v1"}, _provider()),
        ({"endpoint": "https://user@model.example/v1"}, _provider()),
        ({"endpoint": "https://model.example/v1?x=1"}, _provider()),
        ({"fetchBaseUrl": "https://evil.example"}, _provider()),
        ({"protocol": "brave"}, _provider()),
        ({}, _provider(enabled=False)),
        ({}, _provider(api="gemini")),
        ({}, _provider(base_url="http://model.example")),
        ({}, _provider(id="different")),
        ({"apiKey": "new-independent-key"}, _provider()),
    ],
)
async def test_ref_invalid_zero_network(override: dict[str, Any], provider: ProviderConfig) -> None:
    row = _row(providerRef="model-gw", **override)
    called = 0

    def fake(*_a: Any, **_kw: Any) -> tuple[int, bytes]:
        nonlocal called
        called += 1
        return 200, b'{"results": []}'

    result = await probe(row, model_providers=[provider], env=ENV, http_requester=fake)
    assert not result.ok and not result.billed and called == 0
    with pytest.raises(ValueError):
        validate_search_sources(_sources(row), model_providers=[provider], env=ENV)


async def test_env_ref_exact_resolution_and_credential_echo(home: Path) -> None:
    provider = _provider(api_key_env="DEEPSEEK_API_KEY")
    env = {"DEEPSEEK_API_KEY": KEY, "MODEL_TOKEN": "wrong"}
    row = _row(providerRef=provider.id, endpoint="https://model.example:443")
    store = validate_search_sources(_sources(row), model_providers=[provider], env=env)
    save_web_search_sources_store(store)
    assert store["sources"][0]["api_key"] == ""  # never persist borrowed key
    config = resolve_web_search_config(
        env=env,
        providers=[provider],
        default_api_key="wrong-default",
        default_base_url="https://api.deepseek.com",
    )
    assert config is not None and config.source == provider.id
    assert config.api_key and config.api_key.get_secret_value() == KEY
    assert config.base_url == "https://model.example:443"

    def fake(method: str, url: str, **kw: Any) -> tuple[int, bytes]:
        assert method == "POST" and url == "https://model.example:443/v1/tools/search"
        assert kw["headers"]["Authorization"] == f"Bearer {KEY}"
        return 200, json.dumps(
            {
                "results": [
                    {"title": "x" * 170 + KEY, "url": f"https://{KEY}.example", "snippet": ""}
                ],
            }
        ).encode()

    result = await probe(row, model_providers=[provider], env=env, http_requester=fake)
    assert result.ok and KEY not in json.dumps(result.payload())
    assert "[已脱敏]" in result.title and result.domain == "[已脱敏]"
    # Active ref must not fall back to another valid provider key.
    with pytest.raises(ConfigError, match="API Key"):
        resolve_web_search_config(
            env={},
            providers=[provider],
            default_api_key="alternate",
            default_base_url="https://api.deepseek.com",
        )


@pytest.mark.parametrize(
    ("protocol", "endpoint", "request_url", "method", "response"),
    [
        ("deepseek", "", "https://api.deepseek.com/v1/tools/search", "POST", {"results": []}),
        (
            "deepseek-official",
            "https://api.deepseek.com/v1",
            "https://api.deepseek.com/anthropic/v1/messages",
            "POST",
            {"content": [{"type": "web_search_tool_result", "content": []}]},
        ),
        (
            "tavily",
            "https://api.tavily.com/search",
            "https://api.tavily.com/search",
            "POST",
            {"results": []},
        ),
        (
            "brave",
            "https://api.search.brave.com/res/v1/web/search",
            "https://api.search.brave.com/res/v1/web/search?q=Python&count=1",
            "GET",
            {"web": {"results": []}},
        ),
        (
            "serper",
            "https://google.serper.dev/search",
            "https://google.serper.dev/search",
            "POST",
            {"organic": []},
        ),
        (
            "searxng",
            "http://localhost:5050/search",
            "http://localhost:5050/search?q=Python&format=json",
            "GET",
            {"results": []},
        ),
    ],
)
async def test_probe_and_runtime_share_exact_request_and_parser(
    protocol: str,
    endpoint: str,
    request_url: str,
    method: str,
    response: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row(protocol=protocol, endpoint=endpoint, apiKey="" if protocol == "searxng" else KEY)
    store = validate_search_sources(_sources(row), env={})
    config = resolve_search_source_config(store["sources"][0], (), {})
    calls: list[tuple[str, str, dict[str, str], Any]] = []
    body = json.dumps(response).encode()

    def runtime_request(url: str, **kw: Any) -> tuple[int, bytes]:
        calls.append((kw["method"], url, kw["headers"], kw["json_body"]))
        return 200, body

    def test_request(m: str, url: str, **kw: Any) -> tuple[int, bytes]:
        calls.append((m, url, kw["headers"], json.loads(kw["body"]) if kw["body"] else None))
        return 200, body

    monkeypatch.setattr(web_search, "_http_request", runtime_request)
    web_search.search_web(config, "Python", max_results=1)
    result = await probe(row, env={}, http_requester=test_request)
    assert result.ok and result.empty_result and result.billed == (protocol != "searxng")
    assert len(calls) == 2
    assert calls[0][:2] == calls[1][:2] == (method, request_url)
    assert calls[0][3] == calls[1][3]
    assert all(calls[1][2][k] == v for k, v in calls[0][2].items())
    if protocol == "deepseek-official":
        assert calls[0][3]["tools"][0]["type"] == "web_search_20250305"
    if protocol == "deepseek":
        assert calls[0][3] == {"query": "Python", "count": 1, "need_content": False}
    bad = await probe(row, env={}, http_requester=lambda *_a, **_kw: (200, b'{"data": []}'))
    assert not bad.ok and bad.error_kind == "protocol"


def test_v2_no_default_no_ambient_fallback_and_corrupt_version_guard(home: Path) -> None:
    existing = validate_search_sources(
        _sources(_row(apiKey=KEY), enabled=False, default=""), env={}
    )
    save_web_search_sources_store(existing)
    assert (
        resolve_web_search_config(
            env=ENV, default_api_key="wrong", default_base_url="https://api.deepseek.com"
        )
        is None
    )
    raw = {"schema_version": 99, "sources": [], "enabled": False}
    web_search_store_path().write_text(json.dumps(raw))
    frozen = web_search_store_path().read_bytes()
    with pytest.raises(ConfigError):
        save_web_search_sources_store(existing)
    with pytest.raises(ConfigError):
        save_web_search_store({"enabled": False})
    assert web_search_store_path().read_bytes() == frozen


def test_legacy_migration_preserves_tuning_and_flat_cannot_destroy_list(home: Path) -> None:
    legacy = {
        "provider": "deepseek",
        "source": "model-gw",
        "base_url": "https://model.example",
        "fetch_base_url": "https://model.example/v1/tools",
        "enabled": True,
        "max_tokens": 1024,
        "max_uses": 2,
        "max_results": 8,
        "search_max_queries": 3,
        "requests_per_second": 2,
        "timeout_seconds": 7.5,
        "send_original_question": True,
        "fetch": False,
        "fetch_max_chars": 10000,
        "digest": False,
        "digest_threshold_chars": 1500,
        "max_inflight_async": 2,
    }
    save_web_search_store(legacy)
    before = web_search_store_path().read_bytes()
    mapped = load_web_search_sources_store()
    assert web_search_store_path().read_bytes() == before
    assert mapped["sources"][0]["provider_ref"] == "model-gw"
    mapped = validate_search_sources(mapped, mapped, model_providers=[_provider()], env=ENV)
    save_web_search_sources_store(mapped)
    flat = load_web_search_store()
    assert all(flat[key] == value for key, value in legacy.items())
    snapshot = web_search_store_path().read_bytes()
    save_web_search_store(flat)  # exact old-client echo is a no-op
    assert web_search_store_path().read_bytes() == snapshot
    with pytest.raises(ConfigError):
        save_web_search_store({**flat, "max_results": 10})
    assert web_search_store_path().read_bytes() == snapshot


def test_candidate_invalid_and_legacy_changes_no_writes(home: Path) -> None:
    settings = Settings(
        api_key=SecretStr("some-model-key"),
        model="fake",
        base_url="https://api.deepseek.com/v1",
    )
    initial = validate_search_sources(_sources(_row(apiKey=KEY)), env={})
    save_web_search_sources_store(initial)
    revision = compute_settings_revision(home)
    before = {path.name: path.read_bytes() for path in home.iterdir() if path.is_file()}
    req: dict[str, Any] = dict(
        base=settings,
        current=settings,
        model=settings.model,
        base_url=settings.base_url,
        proxy="",
        judge_model="",
        user_name="User changed",
        agent_name="Agent",
        env={},
        soul="should not persist",
    )
    with pytest.raises(ValueError):
        save_all_settings(
            SettingsSaveRequest(
                **req,
                search_sources=_sources(
                    _row(providerRef="default", endpoint="https://evil.example")
                ),
            )
        )
    with pytest.raises(ValueError):
        save_all_settings(
            SettingsSaveRequest(
                **req,
                search_sources=_sources(_row(clearApiKey=True)),
            )
        )
    with pytest.raises(ValueError, match="多来源"):
        save_all_settings(
            SettingsSaveRequest(
                **req,
                web_search={"provider": "tavily", "enabled": True, "apiKey": "new"},
            )
        )
    assert compute_settings_revision(home) == revision
    assert {path.name: path.read_bytes() for path in home.iterdir() if path.is_file()} == before

    payload = web_search_settings_payload(settings, env={})
    # unchanged flat UI values must not erase v2 sources
    save_all_settings(SettingsSaveRequest(**req, web_search=payload))
    assert web_search_store_path().read_bytes() == before["web-search.json"]


async def test_real_transport_total_deadline_and_redirect_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx2

    from xsgent.app import sources

    class FakeResponse:
        status_code = 200

        async def __aenter__(self) -> FakeResponse:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            pass

        async def aiter_bytes(self):
            await asyncio.sleep(0.2)
            yield b'{"results": []}'

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            pass

        def stream(self, method: str, url: str, **kw: Any) -> FakeResponse:
            assert method == "POST" and url == "https://api.tavily.com/search"
            return FakeResponse()

    monkeypatch.setattr(httpx2, "AsyncClient", FakeClient)
    monkeypatch.setattr(sources, "_TEST_TIMEOUT_SECONDS", 0.02)
    outcome = await probe(_row(protocol="tavily", apiKey=KEY), env={})
    assert not outcome.ok and outcome.error_kind == "network"


async def test_independent_key_http_disallowed_before_probe() -> None:
    def fail(*_a: Any, **_kw: Any) -> tuple[int, bytes]:
        raise AssertionError("must not send plaintext key")

    row = _row(protocol="tavily", endpoint="http://local.example", apiKey=KEY)
    result = await probe(row, env={}, http_requester=fail)
    assert not result.ok and not result.billed
    with pytest.raises(ValueError, match="HTTPS"):
        validate_search_sources(_sources(row), env={})
