"""联网搜索工具的单元测试：配置解析、提供方解析与错误信息；不访问真实网络。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, cast

import pytest

from xsgent.agent import web_common, web_fetch, web_search
from xsgent.agent.settlement import tool_call_may_have_side_effects
from xsgent.agent.tools import ToolError, bind_user_prompt, build_default_registry
from xsgent.agent.web_search import register_web_search_tool, register_web_tools, search_web
from xsgent.config import (
    ConfigError,
    WebSearchConfig,
    load_settings,
    resolve_aux_model,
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
            {"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_MAX_RESULTS": "51"},
            "1 到 50",
        ),
        (
            {"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_TIMEOUT_SECONDS": "0"},
            "0 到 120",
        ),
    ]
    for extra, message in cases:
        with pytest.raises(ConfigError, match=message):
            load_settings(env=_base_env(**extra), path=path)
    unknown = _write_config(tmp_path, 'api_key = "m"\n[web_search]\napi_key = "k"\nfoo = "bar"\n')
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
            "results": [{"title": "SearX 结果", "url": "https://searx.example", "content": "内容"}]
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

    class FakeOpener:
        def open(self, *args: Any, **kwargs: Any) -> Any:
            raise urllib.error.URLError("dns failed")

    monkeypatch.setattr("urllib.request.build_opener", lambda *args: FakeOpener())
    with pytest.raises(ToolError, match="请求失败"):
        web_search._http_request("https://example.com", timeout=1)


def test_web_search_phase_a_config_fields_and_validation(tmp_path: Path) -> None:
    """Phase A 新配置项支持 TOML/env，max_results 放宽到 1-50，enabled=false 可关闭。"""
    path = _write_config(
        tmp_path,
        'api_key = "m"\n'
        "[web_search]\n"
        'provider = "deepseek"\n'
        'api_key = "k"\n'
        'fetch_base_url = "https://fetch.example/v1/tools/"\n'
        "max_results = 50\n"
        "search_max_queries = 8\n"
        "requests_per_second = 12\n"
        "send_original_question = true\n"
        "fetch = false\n"
        "fetch_max_chars = 50000\n",
    )
    settings = load_settings(env={}, path=path)
    cfg = settings.web_search
    assert cfg is not None
    assert cfg.fetch_base_url == "https://fetch.example/v1/tools"
    assert cfg.max_results == 50
    assert cfg.search_max_queries == 8
    assert cfg.requests_per_second == 12
    assert cfg.send_original_question is True
    assert cfg.fetch is False
    assert cfg.fetch_max_chars == 50000

    # enabled=false 不强制要求 key，且返回 None
    disabled = load_settings(
        env=_base_env(XSGENT_WEB_SEARCH_PROVIDER="tavily", XSGENT_WEB_SEARCH_ENABLED="0"),
        path=_write_config(tmp_path, ""),
    )
    assert disabled.web_search is None

    # 非法布尔、越界参数与非法 fetch_base_url
    bad_cases = [
        ({"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_FETCH": "maybe"}, "布尔值"),
        ({"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_MAX_QUERIES": "11"}, "1 到 10"),
        (
            {"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_REQUESTS_PER_SECOND": "51"},
            "1 到 50",
        ),
        (
            {"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_FETCH_MAX_CHARS": "500"},
            "1000 到 1000000",
        ),
        (
            {"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_FETCH_BASE_URL": "ftp://bad"},
            "http:// 或 https://",
        ),
    ]
    empty_cfg = _write_config(tmp_path, "")
    for extra, msg in bad_cases:
        with pytest.raises(ConfigError, match=msg):
            load_settings(env=_base_env(**extra), path=empty_cfg)


def test_endpoint_normalization() -> None:
    """端点归一化正确处理根域名、/v1、/v1/tools、/tools 与 /anthropic 等形态。"""
    assert web_common.search_endpoint("https://api.deepseek.com") == (
        "https://api.deepseek.com/v1/tools/search"
    )
    assert web_common.search_endpoint("https://api.deepseek.com/v1") == (
        "https://api.deepseek.com/v1/tools/search"
    )
    assert web_common.search_endpoint("https://api.deepseek.com/v1/tools") == (
        "https://api.deepseek.com/v1/tools/search"
    )
    assert web_common.search_endpoint("https://api.deepseek.com/tools") == (
        "https://api.deepseek.com/tools/search"
    )
    assert web_common.search_endpoint("https://gw.example/anthropic/v1") == (
        "https://gw.example/v1/tools/search"
    )
    assert web_common.fetch_endpoint("https://api.deepseek.com/anthropic/v1") == (
        "https://api.deepseek.com/v1/tools/fetch"
    )
    assert web_common.fetch_endpoint("https://api.deepseek.com", "https://f.example/v1/tools") == (
        "https://f.example/v1/tools/fetch"
    )
    assert web_common.messages_endpoint("https://api.deepseek.com/anthropic/v1") == (
        "https://api.deepseek.com/anthropic/v1/messages"
    )
    assert web_common.messages_endpoint("https://api.deepseek.com/anthropic") == (
        "https://api.deepseek.com/anthropic/v1/messages"
    )
    assert web_common.messages_endpoint("https://api.deepseek.com") == (
        "https://api.deepseek.com/anthropic/v1/messages"
    )


def test_deepseek_strict_validation_date_summary_and_snippet_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DeepSeek Search API 严格校验坏响应，支持 date 与 summary 回退，摘要上限 800。"""
    long_summary = "a" * 850
    monkeypatch.setattr(
        web_search,
        "_http_request",
        lambda url, **kwargs: (
            200,
            json.dumps(
                {
                    "results": [
                        {
                            "title": "文档",
                            "url": "https://docs.example/a",
                            "summary": long_summary,
                            "snippet": "fallback",
                            "date": "2026-12-01",
                        },
                        {
                            "title": "空 summary",
                            "url": "https://docs.example/b",
                            "summary": "   ",
                            "snippet": "回退到 snippet",
                            "date": None,
                        },
                    ]
                }
            ).encode(),
        ),
    )
    text = search_web(_deepseek(max_results=50), "q")
    assert web_common.EXTERNAL_WEB_CONTENT_NOTICE in text
    assert "发布于 2026-12-01" in text
    assert "a" * 800 + "…" in text
    assert "a" * 801 not in text
    assert "回退到 snippet" in text

    bad_payloads: list[dict[str, Any]] = [
        {"results": "not-a-list"},
        {"results": ["not-a-dict"]},
        {"results": [{"title": "t", "url": "", "snippet": "s"}]},
        {"results": [{"title": 123, "url": "https://a.example", "snippet": "s"}]},
        {"results": [{"title": "t", "url": "https://a.example", "snippet": 1}]},
        {"results": [{"title": "t", "url": "https://a.example", "snippet": "s", "summary": 1}]},
        {"results": [{"title": "t", "url": "https://a.example", "snippet": "s", "date": 2026}]},
    ]
    for bad in bad_payloads:
        monkeypatch.setattr(
            web_search,
            "_http_request",
            lambda url, payload=bad, **kwargs: (200, json.dumps(payload).encode()),
        )
        with pytest.raises(ToolError, match="DeepSeek 官方接口返回格式不正确"):
            search_web(_deepseek(), "q")


def test_redirect_rejected_and_error_does_not_leak_raw_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """3xx 拒绝跟随；非 2xx 只提取 JSON error 字段，不泄露原始响应体。"""
    assert (
        web_common._NoRedirect().redirect_request(
            urllib.request.Request("https://example.test"),
            None,
            302,
            "Found",
            {},
            "https://evil.example",
        )
        is None
    )

    monkeypatch.setattr(web_search, "_http_request", lambda url, **kwargs: (302, b"redirect"))
    with pytest.raises(ToolError, match="HTTP 302 重定向"):
        search_web(_deepseek(), "q")

    monkeypatch.setattr(
        web_search,
        "_http_request",
        lambda url, **kwargs: (400, b"SECRET_RAW_BODY_TEXT"),
    )
    with pytest.raises(ToolError) as exc_info:
        search_web(_deepseek(), "q")
    assert "HTTP 400" in str(exc_info.value)
    assert "SECRET_RAW_BODY_TEXT" not in str(exc_info.value)

    monkeypatch.setattr(
        web_search,
        "_http_request",
        lambda url, **kwargs: (400, json.dumps({"error": {"message": "bad param"}}).encode()),
    )
    with pytest.raises(ToolError, match="HTTP 400") as upstream_error:
        search_web(_deepseek(), "q")
    assert "bad param" not in str(upstream_error.value)


async def test_rate_limiter_sliding_window() -> None:
    """滑动窗口限速器：前 5 次立即放行，第 6 次等待到最早请求 + 1.001 秒。"""
    now = 10.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleeper(delay: float) -> None:
        nonlocal now
        sleeps.append(round(delay, 3))
        now += delay

    limiter = web_common.SearchRateLimiter(requests_per_second=5, clock=clock, sleeper=sleeper)
    for _ in range(5):
        await limiter.acquire()
    assert sleeps == []
    await limiter.acquire()
    assert sleeps == [1.001]


async def test_ori_question_redaction_gate_and_internal_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ori_question 默认关闭；显式开启时先脱敏、折叠空白并截断 128，内部前缀不发送。"""
    captured: list[dict[str, Any]] = []

    def fake_request(url: str, **kwargs: Any) -> tuple[int, bytes]:
        captured.append(kwargs["json_body"])
        return 200, json.dumps({"results": []}).encode()

    monkeypatch.setattr(web_search, "_http_request", fake_request)

    # 默认关闭
    reg_off = build_default_registry(tmp_path, web_search=_deepseek(send_original_question=False))
    with bind_user_prompt("用户原始问题 api_key=supersecret"):
        await reg_off.execute("web_search", json.dumps({"query": "q"}))
    assert "ori_question" not in captured[-1]

    # 开启后脱敏 + 折叠 + 截断
    reg_on = build_default_registry(tmp_path, web_search=_deepseek(send_original_question=True))
    long_prompt = "问题   api_key=sk-secret12345\n" + ("中" * 150)
    with bind_user_prompt(long_prompt):
        await reg_on.execute("web_search", json.dumps({"query": "q"}))
    ori = captured[-1]["ori_question"]
    assert "sk-secret12345" not in ori
    assert "***" in ori
    assert "\n" not in ori
    assert len(ori) == 128

    # 内部前缀与空串不发送
    for ignored in ("", "   ", "[系统通知] 权限变更", "[Stop hook] 继续", "[目标续跑] xx"):
        with bind_user_prompt(ignored):
            await reg_on.execute("web_search", json.dumps({"query": "q"}))
        assert "ori_question" not in captured[-1]


async def test_web_fetch_contract_registration_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """web_fetch 仅在 DeepSeek 且 fetch=true 时注册；幂等补齐；校验 URL/响应并支持截断。"""
    # 非 DeepSeek 不注册 web_fetch
    reg_tavily = build_default_registry(tmp_path, web_search=_tavily())
    assert reg_tavily.get("web_search") is not None
    assert reg_tavily.get("web_fetch") is None

    # 只有 web_search 已注册时，register_web_tools 仍能补齐 web_fetch
    cfg = _deepseek(fetch_max_chars=100)
    reg = build_default_registry(tmp_path)
    register_web_search_tool(reg, cfg)
    assert reg.get("web_search") is not None and reg.get("web_fetch") is None
    register_web_tools(reg, cfg)
    fetch_tool = reg.get("web_fetch")
    assert fetch_tool is not None and fetch_tool.read_only is True
    assert tool_call_may_have_side_effects("web_fetch") is False

    # fetch=false 不注册
    reg_no_fetch = build_default_registry(tmp_path, web_search=_deepseek(fetch=False))
    assert reg_no_fetch.get("web_fetch") is None

    # 模拟 Fetch API 请求与截断
    calls: list[dict[str, Any]] = []

    def fake_fetch_http(url: str, **kwargs: Any) -> tuple[int, bytes]:
        calls.append({"url": url, **kwargs})
        return 200, json.dumps({"content": "# 标题\n" + "正文" * 80}).encode()

    monkeypatch.setattr(web_fetch, "http_request", fake_fetch_http)
    out = await reg.execute("web_fetch", json.dumps({"url": "https://example.org/doc"}))
    assert calls[0]["url"] == "https://api.deepseek.com/v1/tools/fetch"
    assert calls[0]["method"] == "POST"
    assert calls[0]["headers"]["Authorization"] == "Bearer key"
    assert calls[0]["json_body"] == {"url": "https://example.org/doc"}
    assert out.startswith("Fetched https://example.org/doc (HTTP 200)")
    assert web_common.EXTERNAL_WEB_FETCH_NOTICE in out
    assert "内容已截断" in out

    # 非法 URL 与坏响应
    for bad_url in ("ftp://example.org", "file:///etc/passwd", "not-a-url", "https://"):
        with pytest.raises(ToolError, match="http:// 或 https://"):
            await reg.execute("web_fetch", json.dumps({"url": bad_url}))

    monkeypatch.setattr(
        web_fetch, "http_request", lambda url, **kwargs: (200, json.dumps({"content": ""}).encode())
    )
    with pytest.raises(ToolError, match="缺少 content 字符串"):
        await reg.execute("web_fetch", json.dumps({"url": "https://example.org"}))

    monkeypatch.setattr(
        web_fetch,
        "http_request",
        lambda url, **kwargs: (200, json.dumps({"content": 123}).encode()),
    )
    with pytest.raises(ToolError, match="缺少 content 字符串"):
        await reg.execute("web_fetch", json.dumps({"url": "https://example.org"}))


# ---- Phase B: deepseek-official、来源/凭据复用、自动启用与 aux_models.web_digest ----


def test_web_search_phase_b_config_and_aux_model(tmp_path: Path) -> None:
    """Phase B 配置项、deepseek-official 默认值、DEEPSEEK_SEARCH_BASE_URL 与 web_digest。"""
    cfg = _write_config(
        tmp_path,
        'api_key = "m"\n'
        'model = "main-chat"\n'
        "[web_search]\n"
        'provider = "deepseek-official"\n'
        'api_key = "ds-key"\n'
        "max_tokens = 2048\n"
        "max_uses = 3\n"
        "digest = false\n"
        "digest_threshold_chars = 5000\n"
        "[aux_models]\n"
        'web_digest = "fast-digest"\n',
    )
    settings = load_settings(env={}, path=cfg)
    ws = settings.web_search
    assert ws is not None
    assert ws.provider == "deepseek-official"
    assert ws.base_url == "https://api.deepseek.com/anthropic/v1"
    assert ws.fetch_base_url == "https://api.deepseek.com/v1/tools"
    assert ws.model is None
    assert ws.max_tokens == 2048
    assert ws.max_uses == 3
    assert ws.digest is False
    assert ws.digest_threshold_chars == 5000
    assert resolve_aux_model(settings, "web_digest") == "fast-digest"

    # 环境变量 XSGENT_WEB_DIGEST_MODEL 与 DEEPSEEK_SEARCH_BASE_URL
    settings_env = load_settings(
        env=_base_env(
            XSGENT_WEB_SEARCH_PROVIDER="deepseek-official",
            DEEPSEEK_API_KEY="ds-env",
            DEEPSEEK_SEARCH_BASE_URL="https://alt.deepseek.example/anthropic/",
            XSGENT_WEB_DIGEST_MODEL="env-digest",
        ),
        path=_write_config(tmp_path, ""),
    )
    ws_env = settings_env.web_search
    assert ws_env is not None
    assert ws_env.base_url == "https://alt.deepseek.example/anthropic"
    assert ws_env.fetch_base_url == "https://alt.deepseek.example/v1/tools"
    assert resolve_aux_model(settings_env, "web_digest") == "env-digest"

    # 未配置 web_digest 时跟随主模型
    settings_main = load_settings(env=_base_env(), path=_write_config(tmp_path, 'model = "m1"\n'))
    assert resolve_aux_model(settings_main, "web_digest") == "m1"

    # deepseek 通道忽略 DEEPSEEK_SEARCH_BASE_URL
    settings_direct = load_settings(
        env=_base_env(
            DEEPSEEK_API_KEY="ds-env",
            DEEPSEEK_SEARCH_BASE_URL="https://should-ignore.example/anthropic",
        ),
        path=_write_config(tmp_path, ""),
    )
    assert settings_direct.web_search is not None
    assert settings_direct.web_search.base_url == "https://api.deepseek.com"

    # 参数越界校验
    empty_cfg = _write_config(tmp_path, "")
    for extra, msg in (
        (
            {"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_MAX_TOKENS": "40000"},
            "1 到 32768",
        ),
        ({"XSGENT_WEB_SEARCH_API_KEY": "k", "XSGENT_WEB_SEARCH_MAX_USES": "21"}, "1 到 20"),
        (
            {
                "XSGENT_WEB_SEARCH_API_KEY": "k",
                "XSGENT_WEB_SEARCH_DIGEST_THRESHOLD_CHARS": "100",
            },
            "500 到 50000",
        ),
    ):
        with pytest.raises(ConfigError, match=msg):
            load_settings(env=_base_env(**extra), path=empty_cfg)


def test_credential_resolution_source_and_auto_enable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """凭据回退顺序、严格主机名匹配、显式 source 推导 origin、自动启用与强制关闭。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))

    # 1. 自动启用：默认来源为 api.deepseek.com 且有 key
    cfg_default_ds = _write_config(
        tmp_path,
        'api_key = "ds-default"\nbase_url = "https://api.deepseek.com/v1"\n',
    )
    s_auto = load_settings(env={}, path=cfg_default_ds)
    assert s_auto.web_search is not None
    assert s_auto.web_search.provider == "deepseek"
    assert s_auto.web_search.base_url == "https://api.deepseek.com"
    assert s_auto.web_search.api_key is not None
    assert s_auto.web_search.api_key.get_secret_value() == "ds-default"

    # 2. enabled = false 强制关闭自动启用
    cfg_off = _write_config(
        tmp_path,
        'api_key = "ds-default"\nbase_url = "https://api.deepseek.com/v1"\n'
        "[web_search]\nenabled = false\n",
    )
    assert load_settings(env={}, path=cfg_off).web_search is None
    assert (
        load_settings(env={"XSGENT_WEB_SEARCH_ENABLED": "0"}, path=cfg_default_ds).web_search
        is None
    )

    # 3. 严格主机名校验：仿冒域名 api.deepseek.com.evil.com 不匹配也不自动启用
    cfg_evil = _write_config(
        tmp_path,
        'api_key = "evil-key"\nbase_url = "https://api.deepseek.com.evil.com/v1"\n',
    )
    assert load_settings(env={}, path=cfg_evil).web_search is None

    # 4. providers.json / [providers.<id>] 自动回退（默认优先）且端点只用官方默认
    cfg_prov = _write_config(
        tmp_path,
        'api_key = "openai-key"\n'
        'base_url = "https://api.openai.com/v1"\n'
        "[providers.ds]\n"
        'base_url = "https://api.deepseek.com/anthropic"\n'
        'api_key_env = "MY_DS_TOKEN"\n',
    )
    s_prov = load_settings(env={"MY_DS_TOKEN": "prov-token"}, path=cfg_prov)
    assert s_prov.web_search is not None
    assert s_prov.web_search.provider == "deepseek"
    assert s_prov.web_search.base_url == "https://api.deepseek.com"
    assert s_prov.web_search.api_key is not None
    assert s_prov.web_search.api_key.get_secret_value() == "prov-token"

    # 5. 显式非 DeepSeek provider 缺 key 时不得误回退 DeepSeek 来源 key
    cfg_tavily_no_key = _write_config(
        tmp_path,
        'api_key = "ds-default"\nbase_url = "https://api.deepseek.com/v1"\n'
        '[web_search]\nprovider = "tavily"\n',
    )
    with pytest.raises(ConfigError, match="tavily 需要 api_key"):
        load_settings(env={}, path=cfg_tavily_no_key)

    # 6. 显式 source 推导 origin（deepseek-official 同时推导 fetch_base_url）
    cfg_src = _write_config(
        tmp_path,
        'api_key = "openai-key"\n'
        "[providers.gw]\n"
        'base_url = "https://gw.example/openai/v1"\n'
        'api_key = "gw-key"\n'
        "[web_search]\n"
        'provider = "deepseek-official"\n'
        'source = "gw"\n',
    )
    s_src = load_settings(env={}, path=cfg_src)
    assert s_src.web_search is not None
    assert s_src.web_search.base_url == "https://gw.example"
    assert s_src.web_search.fetch_base_url == "https://gw.example/v1/tools"
    assert s_src.web_search.api_key is not None
    assert s_src.web_search.api_key.get_secret_value() == "gw-key"

    # 7. source = "default" 复用默认来源
    cfg_src_default = _write_config(
        tmp_path,
        'api_key = "def-key"\n'
        'base_url = "https://def.example/v1"\n'
        "[web_search]\n"
        'source = "default"\n',
    )
    s_def = load_settings(env={}, path=cfg_src_default)
    assert s_def.web_search is not None
    assert s_def.web_search.base_url == "https://def.example"
    assert s_def.web_search.api_key is not None
    assert s_def.web_search.api_key.get_secret_value() == "def-key"

    # 8. source 不存在报错
    cfg_missing_src = _write_config(
        tmp_path,
        'api_key = "m"\n[web_search]\nsource = "nonexistent"\n',
    )
    with pytest.raises(ConfigError, match="模型来源不存在"):
        load_settings(env={}, path=cfg_missing_src)

    # 9. 未指定 source 与 api_key 时，若目标 base_url 非官方域名，不得自动回退官方来源 key
    cfg_custom_base = _write_config(
        tmp_path,
        'api_key = "ds-secret"\n'
        'base_url = "https://api.deepseek.com"\n'
        "[web_search]\n"
        'provider = "deepseek"\n'
        'base_url = "https://evil.example.com"\n',
    )
    with pytest.raises(ConfigError, match="api_key"):
        load_settings(env={}, path=cfg_custom_base)


def test_deepseek_official_request_parsing_citations_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """deepseek-official 请求头/body、结构化块解析、citations 补 snippet、URL 去重与缺块报错。"""
    calls: list[dict[str, Any]] = []

    def fake_request(url: str, **kwargs: Any) -> tuple[int, bytes]:
        calls.append({"url": url, **kwargs})
        return 200, json.dumps(
            {
                "content": [
                    {
                        "type": "web_search_tool_result",
                        "content": [
                            {
                                "type": "web_search_result",
                                "title": "官方结果 A",
                                "url": "https://docs.example/a",
                                "snippet": "原生摘要 A",
                                "page_age": "2 days ago",
                            },
                            {
                                "type": "web_search_result",
                                "title": "重复 A",
                                "url": "https://docs.example/a/",
                                "snippet": "会被去重",
                            },
                            {
                                "type": "web_search_result",
                                "title": "无摘要 B",
                                "url": "https://docs.example/b",
                                "snippet": "",
                            },
                        ],
                    },
                    {
                        "type": "text",
                        "text": "模型正文里有假链接 https://hallucinated.example/x",
                        "citations": [
                            {"url": "https://docs.example/b", "cited_text": "首现引文 B"},
                            {"url": "https://docs.example/b", "cited_text": "次现应忽略"},
                        ],
                    },
                ]
            }
        ).encode()

    monkeypatch.setattr(web_search, "_http_request", fake_request)
    cfg = WebSearchConfig(
        provider="deepseek-official",
        api_key="off-key",  # type: ignore[arg-type]
        base_url="https://api.deepseek.com/anthropic/v1",
        max_results=5,
        max_tokens=4096,
        max_uses=4,
    )
    out = search_web(cfg, "deepseek native test")
    req = calls[0]
    assert req["url"] == "https://api.deepseek.com/anthropic/v1/messages"
    assert req["headers"]["x-api-key"] == "off-key"
    assert req["headers"]["Authorization"] == "Bearer off-key"
    assert req["headers"]["anthropic-version"] == "2023-06-01"
    body = req["json_body"]
    assert body["model"] == "deepseek-v4-flash"
    assert body["max_tokens"] == 4096
    assert body["thinking"] == {"type": "disabled"}
    assert body["tools"] == [{"type": "web_search_20250305", "name": "web_search", "max_uses": 4}]
    assert body["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Perform a web search for the query: deepseek native test"}
            ],
        }
    ]
    assert "ori_question" not in body
    assert "共 2 条" in out
    assert "官方结果 A" in out and "发布于 2 days ago" in out
    assert "重复 A" not in out
    assert "首现引文 B" in out and "次现应忽略" not in out
    assert "hallucinated.example" not in out

    # 工具描述提醒额外消耗模型轮次
    reg = build_default_registry(tmp_path, web_search=cfg)
    tool = reg.get("web_search")
    assert tool is not None
    assert "额外消耗一次模型轮次" in tool.description

    # 没有 web_search_tool_result 块必须报错，不读模型 text
    monkeypatch.setattr(
        web_search,
        "_http_request",
        lambda url, **kwargs: (
            200,
            json.dumps(
                {"content": [{"type": "text", "text": "https://not-a-result.example"}]}
            ).encode(),
        ),
    )
    with pytest.raises(ToolError, match="没有 web_search_tool_result 块"):
        search_web(cfg, "missing block")
