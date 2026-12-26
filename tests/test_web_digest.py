"""web_digest Micro-Fork 隔离裁剪单元测试。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent import web_fetch, web_search
from xsgent.agent.tools import bind_user_prompt, bind_web_digest, build_default_registry
from xsgent.agent.web_common import SearchHit
from xsgent.agent.web_digest import (
    INJECTION_WARNING_LINE,
    WebDigestRuntime,
    chunk_markdown,
    digest_web_page,
    digest_web_results,
)
from xsgent.config import WebSearchConfig
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, TurnComplete


class _FakeLLM:
    """最小 LLM 假实现：按预设文本序列返回结构化输出与用量。"""

    def __init__(
        self,
        responses: Sequence[str],
        *,
        model_name: str = "digest-fast-model",
        delay: float = 0.0,
        usage: TokenUsage | None = None,
    ) -> None:
        self._responses = list(responses)
        self.model_name = model_name
        self._delay = delay
        self._usage = usage or TokenUsage(prompt_tokens=120, completion_tokens=40, total_tokens=160)
        self.calls: list[list[Mapping[str, Any]]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        del tools, kwargs
        assert response_format is not None
        self.calls.append(messages)
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        text = self._responses.pop(0) if self._responses else "{}"
        yield TextDelta(text=text)
        yield TurnComplete(turn=AssistantTurn(content=text), usage=self._usage)


async def test_short_inputs_skip_llm() -> None:
    """总字符不超过 digest_threshold_chars 时跳过 LLM 调用。"""
    llm = _FakeLLM([])
    runtime = WebDigestRuntime(llm=llm)  # type: ignore[arg-type]

    assert (
        await digest_web_page(
            "短正文内容",
            url="https://example.org/short",
            threshold_chars=3000,
            runtime=runtime,
        )
        is None
    )
    assert (
        await digest_web_results(
            [SearchHit("T", "https://example.org/1", "短摘要")],
            queries=["q"],
            threshold_chars=3000,
            runtime=runtime,
        )
        is None
    )
    assert llm.calls == []


async def test_web_fetch_long_page_middle_extraction_and_spill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """长 web_fetch 先写 out-N 留底，按标题/段落切块后抽取中间关键信息并记账。"""
    head_noise = "# 导航\n" + ("导航链接 " * 400)
    middle_fact = "\n\n## 核心结论\n关键参数 max_retries=7 默认生效于 v2.4。\n\n"
    tail_noise = "## 页脚\n" + ("版权声明 " * 400)
    long_markdown = head_noise + middle_fact + tail_noise

    chunks = chunk_markdown(long_markdown)
    middle_chunk = next(c for c in chunks if "max_retries=7" in c.text)

    reply = json.dumps(
        {
            "relevant_items": [
                {
                    "id": middle_chunk.id,
                    "relevance": "高",
                    "summary": "v2.4 默认 max_retries=7。",
                    "quote": "关键参数 max_retries=7 默认生效于 v2.4。",
                }
            ],
            "dropped_count": len(chunks) - 1,
            "dropped_reasons": "导航与页脚噪声",
            "contradictions": [],
            "need_fetch_urls": [],
            "injection_warning": True,
        },
        ensure_ascii=False,
    )
    llm = _FakeLLM([reply])
    usage_events: list[tuple[TokenUsage, str | None, int]] = []
    runtime = WebDigestRuntime(
        llm=llm,  # type: ignore[arg-type]
        model="digest-fast-model",
        on_usage=lambda u, m, ms: usage_events.append((u, m, ms)),
    )

    monkeypatch.setattr(
        web_fetch,
        "http_request",
        lambda url, **kwargs: (200, json.dumps({"content": long_markdown}).encode()),
    )
    cfg = WebSearchConfig(
        provider="deepseek",
        api_key="k",  # type: ignore[arg-type]
        base_url="https://api.deepseek.com",
        digest=True,
        digest_threshold_chars=1000,
    )
    tools = build_default_registry(tmp_path, web_search=cfg)
    tools.context = replace(tools.context, spill_dir=tmp_path / "spill")
    with bind_user_prompt("max_retries 默认值是多少？"), bind_web_digest(runtime):
        out = await tools.execute("web_fetch", json.dumps({"url": "https://docs.example/guide"}))

    assert "max_retries=7" in out
    assert INJECTION_WARNING_LINE in out
    assert len(usage_events) == 1
    assert usage_events[0][0].total_tokens == 160
    assert usage_events[0][1] == "digest-fast-model"
    match = re.search(r"ref=(out-\d+)", out)
    assert match
    raw = await tools.execute("result_read", json.dumps({"ref": match[1]}))
    assert "max_retries=7" in raw and "版权声明" in raw


async def test_web_search_digest_backfills_metadata_and_drops_forged_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """web_search 候选池经 Micro-Fork 精选，代码回填 url/title/date，丢弃未知 ID 与伪造 URL。"""
    hits = [
        SearchHit(
            f"真实标题 {i}",
            f"https://docs.example/page-{i}",
            "详" * 400,
            published_at=f"2026-12-0{min(i + 1, 9)}",
        )
        for i in range(10)
    ]
    monkeypatch.setattr(web_search, "_fetch", lambda *_: hits)

    reply = json.dumps(
        {
            "relevant_items": [
                {
                    "id": "r8",
                    "relevance": "高",
                    "summary": "命中第 8 条关键信息。",
                    "quote": "",
                },
                {
                    "id": "r999",
                    "relevance": "高",
                    "summary": "模型编造的未知 ID 应被丢弃。",
                    "quote": "",
                },
            ],
            "dropped_count": 9,
            "dropped_reasons": "其余条目无关",
            "contradictions": ["r1 与 r8 版本号存在差异"],
            "need_fetch_urls": [
                "https://docs.example/page-8",
                "https://evil-forged.example/steal",
            ],
            "injection_warning": False,
        },
        ensure_ascii=False,
    )
    llm = _FakeLLM([reply])
    runtime = WebDigestRuntime(llm=llm)  # type: ignore[arg-type]
    cfg = WebSearchConfig(
        provider="deepseek",
        api_key="k",  # type: ignore[arg-type]
        base_url="https://api.deepseek.com",
        max_results=5,
        digest=True,
        digest_threshold_chars=1000,
    )
    tools = build_default_registry(tmp_path, web_search=cfg)
    tools.context = replace(tools.context, spill_dir=tmp_path / "search_spill")
    with bind_web_digest(runtime):
        out = await tools.execute("web_search", json.dumps({"queries": ["a", "b"]}))

    assert "真实标题 7" in out
    assert "https://docs.example/page-7" in out
    assert "发布于 2026-12-08" in out
    assert "r999" not in out
    assert "模型编造的未知 ID" not in out
    assert "https://docs.example/page-8" in out
    assert "evil-forged.example" not in out
    assert "来源冲突" in out
    assert "本会话第 2 次搜索，新增 1 条" in out


async def test_digest_fallback_on_non_shortening_timeout_and_bad_json() -> None:
    """裁剪未明显变短（≥90%）、超时或格式错误时自动返回 None 触发确定性回退。"""
    long_text = "# 节\n" + ("重要信息 " * 400)
    chunks = chunk_markdown(long_text)
    bloated_reply = json.dumps(
        {
            "relevant_items": [
                {"id": chunks[0].id, "relevance": "高", "summary": long_text, "quote": ""}
            ],
            "dropped_count": 0,
            "dropped_reasons": "",
            "contradictions": [],
            "need_fetch_urls": [],
            "injection_warning": False,
        },
        ensure_ascii=False,
    )
    assert (
        await digest_web_page(
            long_text,
            url="https://example.org/bloat",
            threshold_chars=500,
            runtime=WebDigestRuntime(llm=_FakeLLM([bloated_reply])),  # type: ignore[arg-type]
        )
        is None
    )

    assert (
        await digest_web_page(
            long_text,
            url="https://example.org/slow",
            threshold_chars=500,
            runtime=WebDigestRuntime(
                llm=_FakeLLM([bloated_reply], delay=0.5),  # type: ignore[arg-type]
                timeout_seconds=0.05,
            ),
        )
        is None
    )

    bad_usage_seen: list[int] = []
    assert (
        await digest_web_page(
            long_text,
            url="https://example.org/bad",
            threshold_chars=500,
            runtime=WebDigestRuntime(
                llm=_FakeLLM(["not json", "still not json"]),  # type: ignore[arg-type]
                max_attempts=2,
                on_usage=lambda u, m, ms: bad_usage_seen.append(u.total_tokens),
            ),
        )
        is None
    )
    assert bad_usage_seen == [320]


async def test_web_fetch_falls_back_gracefully_without_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无 web_digest 运行时时，长 web_fetch 仍写 out-N 留底并确定性裁剪返回。"""
    long_markdown = "# 标题\n" + ("长正文内容 " * 1200)
    monkeypatch.setattr(
        web_fetch,
        "http_request",
        lambda url, **kwargs: (200, json.dumps({"content": long_markdown}).encode()),
    )
    cfg = WebSearchConfig(
        provider="deepseek",
        api_key="k",  # type: ignore[arg-type]
        base_url="https://api.deepseek.com",
        digest=True,
        digest_threshold_chars=1000,
    )
    tools = build_default_registry(tmp_path, web_search=cfg)
    tools.context = replace(tools.context, spill_dir=tmp_path / "fallback")
    out = await tools.execute("web_fetch", json.dumps({"url": "https://docs.example/long"}))
    assert out.startswith("Fetched https://docs.example/long (HTTP 200)")
    assert "ref=out-" in out
