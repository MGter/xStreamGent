"""联网搜索工具的单元测试：配置解析、提供方解析与错误信息；不访问真实网络。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from xsgent.agent import web_search
from xsgent.agent.tools import ToolError, build_default_registry
from xsgent.agent.web_search import register_web_search_tool, search_web
from xsgent.config import (
    ConfigError,
    WebSearchConfig,
    load_settings,
)
from xsgent.remote.active import workspace_registry


def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _base_env(**extra: str) -> dict[str, str]:
    env = {"XSGENT_API_KEY": "test-key"}
    env.update(extra)
    return env


def _deepseek(**overrides: Any) -> WebSearchConfig:
    values: dict[str, Any] = {
        "provider": "deepseek",
        "api_key": "key",
        "base_url": "https://api.deepseek.com",
        "max_results": 5,
        "timeout_seconds": 20.0,
    }
    values.update(overrides)
    return WebSearchConfig(**values)


def _tavily(**overrides: Any) -> WebSearchConfig:
    values: dict[str, Any] = {
        "provider": "tavily",
        "api_key": "key",
        "base_url": "https://api.tavily.com",
        "max_results": 5,
        "timeout_seconds": 20.0,
    }
    values.update(overrides)
    return WebSearchConfig(**values)


def test_web_search_absent_by_default(tmp_path: Path) -> None:
    """未配置 [web_search] 时 settings.web_search 为 None，默认工具表不含 web_search。"""
    settings = load_settings(env=_base_env(), path=_write_config(tmp_path, ""))
    assert settings.web_search is None
    registry = build_default_registry(tmp_path, web_search=settings.web_search)
    assert registry.get("web_search") is None


def test_web_search_parse_file_config(tmp_path: Path) -> None:
    """[web_search] 表可配置提供方、key、结果数与超时，base_url 去掉末尾斜杠。"""
    path = _write_config(
        tmp_path,
        'api_key = "model-key"\n'
        "[web_search]\n"
        'provider = "brave"\n'
        'api_key = "search-key"\n'
        'base_url = "https://search.example/"\n'
        "max_results = 3\n"
        "timeout_seconds = 8.5\n",
    )
    settings = load_settings(env={}, path=path)
    config = settings.web_search
    assert config is not None
    assert config.provider == "brave"
    assert config.api_key is not None
    assert config.api_key.get_secret_value() == "search-key"
    assert config.base_url == "https://search.example"
    assert config.max_results == 3
    assert config.timeout_seconds == 8.5


def test_web_search_defaults_to_deepseek(tmp_path: Path) -> None:
    """只设置 DeepSeek key 或通用 key 时默认使用 DeepSeek Search API。"""
    for extra in ({"DEEPSEEK_API_KEY": "ds-key"}, {"XSGENT_WEB_SEARCH_API_KEY": "generic-key"}):
        settings = load_settings(env=_base_env(**extra), path=_write_config(tmp_path, ""))
        config = settings.web_search
        assert config is not None
        assert config.provider == "deepseek"
        assert config.base_url == "https://api.deepseek.com"
        key = "ds-key" if "DEEPSEEK_API_KEY" in extra else "generic-key"
        assert config.api_key is not None and config.api_key.get_secret_value() == key


def test_search_web_deepseek_request_and_formatting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DeepSeek Search API 用 POST /v1/tools/search、Bearer 鉴权，优先输出 summary。"""
    calls: list[dict[str, Any]] = []

    def fake_request(url: str, **kwargs: Any) -> tuple[int, bytes]:
        calls.append({"url": url, **kwargs})
        return 200, json.dumps(
            {
                "results": [
                    {
                        "title": "DeepSeek 文档",
                        "url": "https://api-docs.deepseek.com/",
                        "summary": "长摘要内容",
                        "snippet": "短摘要",
                    },
                    {
                        "title": "只有 snippet",
                        "url": "https://example.com/",
                        "snippet": "短摘要内容",
                    },
                ]
            }
        ).encode()

    monkeypatch.setattr(web_search, "_http_request", fake_request)
    text = search_web(_deepseek(), "DeepSeek 搜索", max_results=4)

    assert calls[0]["url"] == "https://api.deepseek.com/v1/tools/search"
    assert calls[0]["method"] == "POST"
    assert calls[0]["headers"]["Authorization"] == "Bearer key"
    assert calls[0]["json_body"] == {"query": "DeepSeek 搜索", "count": 4, "need_content": False}
    assert "网页搜索：DeepSeek 搜索（deepseek，共 2 条）" in text
    assert "长摘要内容" in text and "短摘要内容" in text


def test_web_search_env_overrides_and_provider_key_fallback(tmp_path: Path) -> None:
    """环境变量优先于配置文件，并支持各提供方的默认 API key 环境变量。"""
    settings = load_settings(
        env=_base_env(
            XSGENT_WEB_SEARCH_PROVIDER="serper",
            SERPER_API_KEY="serper-key",
            XSGENT_WEB_SEARCH_MAX_RESULTS="7",
            XSGENT_WEB_SEARCH_TIMEOUT_SECONDS="12",
        ),
        path=_write_config(tmp_path, ""),
    )
    config = settings.web_search
    assert config is not None
    assert config.provider == "serper"
    assert config.api_key is not None
    assert config.api_key.get_secret_value() == "serper-key"
    assert config.base_url == "https://google.serper.dev"
    assert config.max_results == 7
    assert config.timeout_seconds == 12.0


def test_web_search_searxng_requires_base_url(tmp_path: Path) -> None:
    """searxng 不需要 api_key，但必须配置 base_url。"""
    with pytest.raises(ConfigError, match="searxng 需要 base_url"):
        load_settings(
            env=_base_env(XSGENT_WEB_SEARCH_PROVIDER="searxng"),
            path=_write_config(tmp_path, ""),
        )
    settings = load_settings(
        env=_base_env(
            XSGENT_WEB_SEARCH_PROVIDER="searxng",
            XSGENT_WEB_SEARCH_BASE_URL="http://127.0.0.1:8080/",
        ),
        path=_write_config(tmp_path, ""),
    )
    assert settings.web_search is not None
    assert settings.web_search.api_key is None
    assert settings.web_search.base_url == "http://127.0.0.1:8080"


def test_web_search_validation_errors(tmp_path: Path) -> None:
    """未知提供方、缺少 key、越界结果数、非法超时和未知字段都会报配置错误。"""
    path = _write_config(tmp_path, "")
    cases = [
        ({"XSGENT_WEB_SEARCH_PROVIDER": "bing"}, "只能是"),
        ({"XSGENT_WEB_SEARCH_PROVIDER": "tavily"}, "需要 api_key"),
        (
            {"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_MAX_RESULTS": "11"},
            "1 到 10",
        ),
        (
            {"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_TIMEOUT_SECONDS": "0"},
            "0 到 120",
        ),
    ]
    for extra, message in cases:
        with pytest.raises(ConfigError, match=message):
            load_settings(env=_base_env(**extra), path=path)
    unknown = _write_config(
        tmp_path, 'api_key = "m"\n[web_search]\napi_key = "k"\nfoo = "bar"\n'
    )
    with pytest.raises(ConfigError, match="未知配置项"):
        load_settings(env={}, path=unknown)


def test_web_search_tool_registered_only_when_configured(tmp_path: Path) -> None:
    """配置后注册只读 web_search，重复注册幂等；远端工作区也会注册。"""
    config = _tavily()
    registry = build_default_registry(tmp_path, web_search=config)
    tool = registry.get("web_search")
    assert tool is not None
    assert tool.read_only is True
    schema = next(s for s in registry.schemas() if s["function"]["name"] == "web_search")
    parameters = cast(dict[str, Any], schema["function"].get("parameters"))
    assert "query" in parameters["properties"]

    before = len(registry.schemas())
    register_web_search_tool(registry, config)
    assert len(registry.schemas()) == before

    remote_registry = workspace_registry(tmp_path, web_search=config)
    assert remote_registry.get("web_search") is not None


def test_search_web_tavily_request_and_formatting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tavily 用 POST 并带上 api_key，结果格式化为标题/链接/摘要。"""
    calls: list[dict[str, Any]] = []

    def fake_request(url: str, **kwargs: Any) -> tuple[int, bytes]:
        calls.append({"url": url, **kwargs})
        return 200, json.dumps(
            {
                "results": [
                    {
                        "title": "Python 文档",
                        "url": "https://docs.python.org/",
                        "content": "官方 文档\n介绍",
                    },
                    {"title": "缺链接"},
                ]
            }
        ).encode()

    monkeypatch.setattr(web_search, "_http_request", fake_request)
    text = search_web(_tavily(), "  python docs  ", max_results=3)

    assert calls and calls[0]["url"] == "https://api.tavily.com/search"
    assert calls[0]["method"] == "POST"
    assert calls[0]["headers"]["Authorization"] == "Bearer key"
    assert calls[0]["json_body"]["query"] == "python docs"
    assert calls[0]["json_body"]["max_results"] == 3
    assert "网页搜索：python docs（tavily，共 1 条）" in text
    assert "1. Python 文档" in text
    assert "https://docs.python.org/" in text
    assert "官方 文档 介绍" in text


def test_search_web_providers_parse_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    """brave / serper / searxng 的请求参数与响应字段都能正确解析。"""
    responses = {
        "https://api.search.brave.com": {
            "web": {
                "results": [
                    {"title": "Brave 结果", "url": "https://brave.example", "description": "简介"}
                ]
            }
        },
        "https://google.serper.dev": {
            "organic": [
                {"title": "Serper 结果", "link": "https://serper.example", "snippet": "片段"}
            ]
        },
        "http://searx.local": {
            "results": [
                {"title": "SearX 结果", "url": "https://searx.example", "content": "内容"}
            ]
        },
    }
    seen: list[dict[str, Any]] = []

    def fake_request(url: str, **kwargs: Any) -> tuple[int, bytes]:
        seen.append({"url": url, **kwargs})
        for base, payload in responses.items():
            if url.startswith(base):
                return 200, json.dumps(payload).encode()
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(web_search, "_http_request", fake_request)

    brave = search_web(_tavily(provider="brave", base_url="https://api.search.brave.com"), "q")
    assert "Brave 结果" in brave and "简介" in brave
    assert seen[-1]["headers"]["X-Subscription-Token"] == "key"
    assert "count=5" in seen[-1]["url"]

    serper = search_web(
        _tavily(provider="serper", base_url="https://google.serper.dev"), "q", max_results=2
    )
    assert "Serper 结果" in serper and "片段" in serper
    assert seen[-1]["headers"]["X-API-KEY"] == "key"
    assert seen[-1]["json_body"] == {"q": "q", "num": 2}

    searx = search_web(
        _tavily(provider="searxng", api_key=None, base_url="http://searx.local"), "q"
    )
    assert "SearX 结果" in searx and "内容" in searx
    assert "format=json" in seen[-1]["url"]


def test_search_web_empty_query_and_no_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """空查询报错；没有结果时返回说明文本，而不是异常。"""
    with pytest.raises(ToolError, match="不能为空"):
        search_web(_tavily(), "   ")
    monkeypatch.setattr(
        web_search,
        "_http_request",
        lambda url, **kwargs: (200, b'{"results": []}'),
    )
    assert "没有找到" in search_web(_tavily(), "nothing")


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (401, b"{}", "鉴权失败"),
        (403, b"{}", "鉴权失败"),
        (402, b"{}", "余额不足"),
        (408, b"{}", "超时"),
        (429, b"{}", "限流"),
        (503, b"upstream down", "暂时不可用"),
        (400, b"bad query", "HTTP 400"),
        (200, b"not json", "不是合法 JSON"),
        (200, b"[]", "不是 JSON 对象"),
    ],
)
def test_search_web_error_mapping(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes, message: str
) -> None:
    """HTTP 与解析错误都会转换成中文 ToolError，便于模型理解和重试决策。"""
    monkeypatch.setattr(web_search, "_http_request", lambda url, **kwargs: (status, body))
    with pytest.raises(ToolError, match=message):
        search_web(_tavily(), "q")


def test_search_web_network_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """网络层 OSError 会包装成 ToolError。"""
    import urllib.error

    # 替换 urlopen 模拟 DNS 失败，验证真实 _http_request 的异常包装
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError("dns failed")

    monkeypatch.setattr("urllib.request.urlopen", fail)
    with pytest.raises(ToolError, match="请求失败"):
        web_search._http_request("https://example.com", timeout=1)
