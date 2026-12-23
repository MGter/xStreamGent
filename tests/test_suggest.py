"""下一问建议：解析模型输出、请求内容与失败兜底。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionStore
from xsgent.agent.suggest import MAX_SUGGESTION_CHARS, generate_suggestions, parse_suggestions
from xsgent.llm import AssistantTurn, StreamEvent, TextDelta, TokenUsage, TurnComplete


class ScriptLLM:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.requests: list[list[Any]] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        yield TextDelta(self.reply)
        yield TurnComplete(AssistantTurn(content=self.reply), usage=TokenUsage(10, 5, 15))


def test_parse_suggestions_strips_numbering_and_dedupes() -> None:
    raw = "下面是建议：\n1. 跑一下测试\n- 跑一下测试\n2) “补充文档”\n\n"
    raw += "* 重构 llm.py\n(4) a\n5、b\n6. c"
    assert parse_suggestions(raw) == ["跑一下测试", "补充文档", "重构 llm.py", "a", "b"]


def test_parse_suggestions_truncates_long_lines() -> None:
    [item] = parse_suggestions("x" * 200)
    assert len(item) == MAX_SUGGESTION_CHARS and item.endswith("…")


def test_parse_suggestions_respects_limit() -> None:
    raw = "one\ntwo\nthree\nfour\nfive"
    assert parse_suggestions(raw, limit=3) == ["one", "two", "three"]
    assert parse_suggestions(raw, limit=99) == ["one", "two", "three", "four", "five"]


async def test_generate_suggestions_defaults_to_three_and_honors_count(tmp_path: Path) -> None:
    session = SessionStore().create(tmp_path)
    session.append_message({"role": "user", "content": "下一步做什么？"})
    session.append_message({"role": "assistant", "content": "可以跑测试。"})
    default_llm = ScriptLLM("1\n2\n3\n4\n5")
    assert await generate_suggestions(default_llm, session) == ["1", "2", "3"]  # type: ignore[arg-type]
    assert "exactly 3" in default_llm.requests[0][0]["content"]
    custom_llm = ScriptLLM("1\n2\n3\n4\n5")
    items = await generate_suggestions(custom_llm, session, count=5)  # type: ignore[arg-type]
    assert items == ["1", "2", "3", "4", "5"]
    assert "exactly 5" in custom_llm.requests[0][0]["content"]


async def test_generate_suggestions_uses_recent_exchange(tmp_path: Path) -> None:
    session = SessionStore().create(tmp_path)
    session.append_message({"role": "user", "content": "怎么加缓存？"})
    session.append_message({"role": "assistant", "content": "可以用 functools.lru_cache。"})
    llm = ScriptLLM("加个过期时间\n写测试\n对比 redis")
    items = await generate_suggestions(llm, session)  # type: ignore[arg-type]
    assert items == ["加个过期时间", "写测试", "对比 redis"]
    prompt = llm.requests[0][1]["content"]
    assert "怎么加缓存？" in prompt and "lru_cache" in prompt
    assert session.usage.total_tokens == 15


async def test_generate_suggestions_failure_is_silent(tmp_path: Path) -> None:
    session = SessionStore().create(tmp_path)
    assert await generate_suggestions(ScriptLLM("x"), session) == []  # type: ignore[arg-type]
    session.append_message({"role": "user", "content": "hi"})
    assert await generate_suggestions(ScriptLLM(RuntimeError("boom")), session) == []  # type: ignore[arg-type]
