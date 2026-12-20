"""会话标题生成测试：模型总结、清理、长度限制与本地兜底。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

from openai.types.chat import ChatCompletionMessageParam

from xsgent.agent.session import Session, SessionStore
from xsgent.agent.title import (
    clean_title,
    ensure_session_title,
    fallback_title,
    generate_session_title,
)
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TextDelta, TokenUsage, TurnComplete


class FakeTitleLLM:
    """只处理标题请求的假 LLM。"""

    def __init__(
        self,
        text: str = "修复登录问题",
        *,
        usage: TokenUsage | None = None,
        fail: bool = False,
    ) -> None:
        self.text = text
        self.usage = usage
        self.fail = fail
        self.requests: list[list[Any]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append(messages)
        if self.fail:
            raise RuntimeError("title request failed")
        yield TextDelta(self.text)
        yield TurnComplete(AssistantTurn(content=self.text), usage=self.usage)


def _llm(fake: FakeTitleLLM) -> LLM:
    return cast(LLM, fake)


def _session(tmp_path: Path) -> Session:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.append_message(
        cast(
            ChatCompletionMessageParam,
            {"role": "user", "content": "帮我修一下登录 bug"},
        )
    )
    session.append_message(
        cast(
            ChatCompletionMessageParam,
            {"role": "assistant", "content": "已定位到登录逻辑的问题。"},
        )
    )
    return session


def test_clean_title_strips_wrappers_and_limits() -> None:
    """去掉标题前缀/引号，合并空白，并限制到 30 个字符。"""
    assert clean_title("  标题：修复 空指针\n") == "修复 空指针"
    assert clean_title('" Title: 修复登录 "') == "修复登录"
    assert clean_title("   ") == ""
    long_title = clean_title("x" * 80)
    assert long_title.endswith("…")
    assert len(long_title) == 30


async def test_ensure_title_uses_model_and_records_usage(tmp_path: Path) -> None:
    """模型返回的标题写回会话，标题调用的用量计入会话；不污染消息历史。"""
    session = _session(tmp_path)
    message_count = len(session.messages)
    fake = FakeTitleLLM("修复登录问题", usage=TokenUsage(5, 3, 8))

    title = await ensure_session_title(_llm(fake), session)

    assert title == "修复登录问题"
    assert session.title == "修复登录问题"
    assert session.usage == TokenUsage(5, 3, 8)
    assert len(session.messages) == message_count
    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert request[0]["role"] == "system"
    assert "session title" in request[0]["content"]
    assert "do not describe the assistant" in request[0]["content"]
    assert "User request:" in request[1]["content"]
    assert "帮我修一下登录 bug" in request[1]["content"]
    assert "已定位到登录逻辑的问题。" not in request[1]["content"]


async def test_ensure_title_falls_back_to_first_user_message(tmp_path: Path) -> None:
    """模型调用失败时退回首个用户问题的截断标题，不抛异常。"""
    session = _session(tmp_path)
    fake = FakeTitleLLM(fail=True)
    title = await ensure_session_title(_llm(fake), session)
    assert title == "帮我修一下登录 bug"
    assert session.title == title


async def test_ensure_title_skips_existing_title(tmp_path: Path) -> None:
    """已经有标题时不再调用模型。"""
    session = _session(tmp_path)
    session.set_title("已有标题")
    fake = FakeTitleLLM("新标题")
    assert await ensure_session_title(_llm(fake), session) == "已有标题"
    assert fake.requests == []


async def test_generate_title_returns_none_when_llm_fails(tmp_path: Path) -> None:
    """直接调用生成函数失败时返回 None。"""
    session = _session(tmp_path)
    fake = FakeTitleLLM(fail=True)
    assert await generate_session_title(_llm(fake), session) is None


def test_fallback_title_truncates_first_user_message(tmp_path: Path) -> None:
    """兜底标题来自首个用户消息并受长度限制。"""
    session = Session(
        id="test",
        created_at="2026-12-20T00:00:00+08:00",
        cwd="/tmp",
    )
    session.append_message(
        cast(
            ChatCompletionMessageParam,
            {"role": "user", "content": "这是一个非常长的用户问题" * 10},
        )
    )
    title = fallback_title(session)
    assert title.startswith("这是一个非常长的用户问题")
    assert len(title) == 30
    assert title.endswith("…")
