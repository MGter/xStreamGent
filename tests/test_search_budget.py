from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from xsgent.agent import web_search
from xsgent.agent.tools import ToolRegistry, build_default_registry
from xsgent.agent.web_search import SearchHit
from xsgent.config import WebSearchConfig


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ToolRegistry:
    config = WebSearchConfig()
    monkeypatch.setitem(
        web_search._SEARCHERS,
        config.provider,
        lambda *_: [SearchHit("标题", "https://example.org/a")],
    )
    tools = build_default_registry(tmp_path, web_search=config)
    tools.context = replace(tools.context, spill_dir=tmp_path / "one")
    return tools


async def _search(tools: ToolRegistry, query: str = "q", **kwargs: str) -> str:
    return await tools.execute("web_search", json.dumps(dict(query=query, **kwargs)))


async def test_concurrent_dedup_and_session_isolation(
    registry: ToolRegistry, tmp_path: Path
) -> None:
    outputs = await asyncio.gather(*(_search(registry) for _ in range(20)))
    assert sum("标题" in text for text in outputs) == 1
    assert sum("阶段总结" in text for text in outputs) == 2
    assert sum("continue_reason" in text for text in outputs) == 1
    assert len(set(re.findall(r"ref=out-\d+", "\n".join(outputs)))) == 20
    assert "已提供继续理由" in await _search(registry, continue_reason="核对发布日期")
    first = registry.context
    registry.context = replace(first, spill_dir=tmp_path / "two")
    text = await _search(registry)
    assert "第 1 次" in text and "标题" in text
    registry.context = first
    assert "第 22 次" in await _search(registry)


async def test_topic_streak_and_reset(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _search(registry)
    assert "收敛" not in await _search(registry, "a", topic="Python")
    assert "收敛" not in await _search(registry, "b", topic=" python ")
    assert "收敛" not in await _search(registry, "b", topic="C")
    assert "连续 3 次低收益" in await _search(registry, "c", topic="python")
    monkeypatch.setattr(web_search, "_fetch", lambda *_: [SearchHit("新", "https://example.org/b")])
    assert "收敛" not in await _search(registry, "python")
    assert "收敛" not in await _search(registry, "python")


async def test_layers_and_readback(registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    await _search(registry)
    hits = [
        SearchHit("重复标题", "https://EXAMPLE.org:443/a/?utm_source=x#part"),
        SearchHit("新", "https://example.org/a?id=1", "简介"),
        SearchHit("其他", "https://example.org/a?id=2", "x" * 600 + "原文末尾"),
    ]
    monkeypatch.setattr(web_search, "_fetch", lambda *_: hits)
    monkeypatch.setenv("XSGENT_WEB_SEARCH_DETAIL_LIMIT", "1")
    text = await _search(registry)
    assert "重复标题" not in text and "新增 2 条" in text
    assert "简介" in text and "id=2" in text and "原文末尾" not in text
    match = re.search(r"ref=(out-\d+)", text)
    assert match
    raw = await registry.execute("result_read", json.dumps({"ref": match[1]}))
    assert "重复标题" in raw and "原文末尾" in raw


async def test_thresholds_and_empty_results(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("LOW_YIELD_STREAK", "SUMMARY_INTERVAL", "REASON_AFTER", "MIN_NEW_URLS"):
        monkeypatch.setenv("XSGENT_WEB_SEARCH_" + name, "2")
    assert "收敛" not in await _search(registry)
    monkeypatch.setattr(web_search, "_fetch", lambda *_: [])
    text = await _search(registry)
    assert all(s in text for s in ("没有找到", "收敛", "阶段总结", "继续理由"))


async def test_multi_query_dedup_partial_failure_and_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """queries 并发扇出：重复查询只发一次；部分失败保留成功结果；calls 按有效查询数累加。"""
    seen_queries: list[str] = []

    def fake_fetch(config: WebSearchConfig, query: str, limit: int | None) -> list[SearchHit]:
        del config, limit
        seen_queries.append(query)
        if query == "bad":
            raise web_search.ToolError("上游超时")
        if query == "a":
            return [SearchHit("A1", "https://example.org/a1", "a1")]
        return [
            SearchHit("B1", "https://example.org/b1", "b1"),
            SearchHit("A1 重复", "https://example.org/a1"),
        ]

    monkeypatch.setattr(web_search, "_fetch", fake_fetch)
    tools = build_default_registry(tmp_path, web_search=WebSearchConfig(max_results=5))
    tools.context = replace(tools.context, spill_dir=tmp_path / "mq")
    out = await tools.execute(
        "web_search",
        json.dumps({"query": "a", "queries": ["a", "b", "bad"]}),
    )
    assert sorted(seen_queries) == ["a", "b", "bad"]
    assert "本会话第 3 次搜索" in out
    assert "网页搜索：3 个查询（deepseek，共 2 条）" in out
    assert "A1" in out and "B1" in out
    assert "部分查询失败" in out and "bad：上游超时" in out

    # 全部查询失败才抛 ToolError
    monkeypatch.setattr(
        web_search, "_fetch", lambda *_: (_ for _ in ()).throw(web_search.ToolError("boom"))
    )
    with pytest.raises(web_search.ToolError, match="所有网页搜索查询均失败"):
        await tools.execute("web_search", json.dumps({"queries": ["x", "y"]}))


async def test_multi_query_concurrent_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多查询并发执行时两个请求同时在飞。"""
    import threading
    import time

    both_started = threading.Event()
    lock = threading.Lock()
    in_flight = 0

    def fake_fetch(config: WebSearchConfig, query: str, limit: int | None) -> list[SearchHit]:
        nonlocal in_flight
        del config, limit
        with lock:
            in_flight += 1
            if in_flight >= 2:
                both_started.set()
        deadline = time.monotonic() + 1.0
        while not both_started.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        return [SearchHit(query, f"https://example.org/{query}")]

    monkeypatch.setattr(web_search, "_fetch", fake_fetch)
    tools = build_default_registry(tmp_path, web_search=WebSearchConfig(max_results=5))
    out = await tools.execute("web_search", json.dumps({"queries": ["q1", "q2"]}))
    assert both_started.is_set()
    assert "q1" in out and "q2" in out


async def test_multi_query_round_robin_and_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """轮询合并顺序与 URL 去重正确，10 条查询会经过共享限速器排队。"""
    from xsgent.agent import web_common

    acquire_calls = 0

    async def fake_acquire(self: web_common.SearchRateLimiter) -> None:
        nonlocal acquire_calls
        acquire_calls += 1

    monkeypatch.setattr(web_common.SearchRateLimiter, "acquire", fake_acquire)

    def fake_fetch(config: WebSearchConfig, query: str, limit: int | None) -> list[SearchHit]:
        del config, limit
        if query == "q1":
            return [
                SearchHit("A1", "https://example.org/a1"),
                SearchHit("A2", "https://example.org/a2"),
            ]
        return [
            SearchHit("B1", "https://example.org/b1"),
            SearchHit("A1-dup", "https://example.org/a1/"),
            SearchHit("B2", "https://example.org/b2"),
        ]

    monkeypatch.setattr(web_search, "_fetch", fake_fetch)
    tools = build_default_registry(tmp_path, web_search=WebSearchConfig(max_results=4))
    out = await tools.execute("web_search", json.dumps({"queries": ["q1", "q2"]}))
    assert out.index("A1") < out.index("B1") < out.index("A2") < out.index("B2")
    assert "A1-dup" not in out
    assert acquire_calls == 2


async def test_multi_query_validation_and_context_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """10 条查询返回 50 条结果时，上下文只保留 ≤ max_results 条，其余进留底可读回。"""
    def fake_fetch(config: WebSearchConfig, query: str, limit: int | None) -> list[SearchHit]:
        del config, limit
        return [
            SearchHit(f"{query}-标题-{i}", f"https://example.org/{query}/{i}", "详" * 200)
            for i in range(5)
        ]

    monkeypatch.setattr(web_search, "_fetch", fake_fetch)
    monkeypatch.setenv("XSGENT_WEB_SEARCH_DETAIL_LIMIT", "2")
    tools = build_default_registry(tmp_path, web_search=WebSearchConfig(max_results=5))
    tools.context = replace(tools.context, spill_dir=tmp_path / "budget")

    # 参数校验
    for bad_args in (
        {},
        {"queries": []},
        {"queries": ["ok", "   "]},
        {"queries": [f"q{i}" for i in range(11)]},
    ):
        with pytest.raises(web_search.ToolError):
            await tools.execute("web_search", json.dumps(bad_args))

    queries = [f"q{i}" for i in range(10)]
    out = await tools.execute("web_search", json.dumps({"queries": queries}))
    assert "共 5 条" in out
    assert "本会话第 10 次搜索" in out
    assert "其余新增来源" in out
    match = re.search(r"ref=(out-\d+)", out)
    assert match
    page1 = await tools.execute("result_read", json.dumps({"ref": match[1]}))
    page2 = await tools.execute("result_read", json.dumps({"ref": match[1], "offset": 114}))
    assert "网页搜索：10 个查询（deepseek，共 50 条）" in page1
    assert "q9-标题-4" in page2
    assert len(out) <= 8_000


async def test_deepseek_official_multi_query_skips_rate_limiter_and_ori_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """deepseek-official 支持多查询并发扇出合并，不经过 5 QPS 限速且不发送 ori_question。"""
    from xsgent.agent import web_common
    from xsgent.agent.tools import bind_user_prompt

    acquire_calls = 0

    async def fake_acquire(self: web_common.SearchRateLimiter) -> None:
        nonlocal acquire_calls
        acquire_calls += 1

    monkeypatch.setattr(web_common.SearchRateLimiter, "acquire", fake_acquire)
    captured_bodies: list[dict[str, object]] = []

    def fake_request(url: str, **kwargs: object) -> tuple[int, bytes]:
        body = kwargs.get("json_body")
        assert isinstance(body, dict)
        captured_bodies.append(body)
        q_text = str(body["messages"][0]["content"][0]["text"])  # type: ignore[index]
        tag = "a" if q_text.endswith("q1") else "b"
        return 200, json.dumps(
            {
                "content": [
                    {
                        "type": "web_search_tool_result",
                        "content": [
                            {
                                "type": "web_search_result",
                                "title": f"结果-{tag}",
                                "url": f"https://official.example/{tag}",
                                "snippet": f"摘要-{tag}",
                            }
                        ],
                    }
                ]
            }
        ).encode()

    monkeypatch.setattr(web_search, "_http_request", fake_request)
    cfg = WebSearchConfig(
        provider="deepseek-official",
        api_key="off-key",  # type: ignore[arg-type]
        base_url="https://api.deepseek.com/anthropic/v1",
        send_original_question=True,
    )
    tools = build_default_registry(tmp_path, web_search=cfg)
    with bind_user_prompt("敏感原始问题"):
        out = await tools.execute("web_search", json.dumps({"queries": ["q1", "q2"]}))

    assert acquire_calls == 0
    assert len(captured_bodies) == 2
    assert all("ori_question" not in b for b in captured_bodies)
    assert "结果-a" in out and "结果-b" in out
    assert "本会话第 2 次搜索" in out
