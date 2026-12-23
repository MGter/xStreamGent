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
