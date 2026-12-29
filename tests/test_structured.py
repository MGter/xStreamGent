"""L1：结构化输出校验、修复重试与重试上限。"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent

from xsgent.agent.approval import ApprovalOutcome, ApprovalService
from xsgent.agent.loop import AgentError
from xsgent.agent.session import Session
from xsgent.agent.structured import (
    StructuredOutputError,
    generate_structured,
    parse_structured_text,
    strip_code_fence,
    validate_json_schema,
)
from xsgent.agent.tools import build_default_registry
from xsgent.llm import (
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    TurnComplete,
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
    },
    "required": ["answer"],
    "additionalProperties": False,
}


class StructuredFakeLLM:
    """按剧本返回文本；记录是否传入 response_format。"""

    def __init__(self, replies: list[str], *, usage: TokenUsage | None = None) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []
        self.usage = usage or TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": tools,
                "response_format": response_format,
            }
        )
        reply = self.replies.pop(0)
        yield TextDelta(reply)
        yield TurnComplete(AssistantTurn(content=reply), usage=self.usage)


def test_validate_json_schema_common_keywords() -> None:
    assert validate_json_schema({"answer": "ok"}, SCHEMA) == []
    errors = validate_json_schema({"score": 101, "tags": ["a", "b", "c", "d"], "extra": 1}, SCHEMA)
    joined = "\n".join(errors)
    assert "缺少必填字段 'answer'" in joined
    assert "不能大于 100" in joined
    assert "数组长度不能大于 3" in joined
    assert "不允许额外字段 'extra'" in joined
    assert "期望类型 integer" in validate_json_schema({"answer": "x", "score": True}, SCHEMA)[0]
    assert validate_json_schema("x", {"type": ["string", "null"]}) == []


def test_strip_code_fence_and_parse() -> None:
    assert strip_code_fence("```json\n{\"a\": 1}\n```") == '{"a": 1}'
    value, errors = parse_structured_text('```json\n{"answer": "ok"}\n```', SCHEMA)
    assert value == {"answer": "ok"} and errors == []
    _, errors = parse_structured_text("not json", SCHEMA)
    assert errors and "不是合法 JSON" in errors[0]


async def test_generate_structured_retries_with_validation_feedback() -> None:
    fake = StructuredFakeLLM(
        [
            '{"answer": 1}',
            '```json\n{"answer": "ok", "score": 90, "tags": ["a"]}\n```',
        ]
    )
    result = await generate_structured(
        cast(LLM, fake),
        [cast(Any, {"role": "user", "content": "给个结果"})],
        SCHEMA,
        max_attempts=3,
    )
    assert result.value == {"answer": "ok", "score": 90, "tags": ["a"]}
    assert result.attempts == 2
    assert result.usage == TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30)
    first_call, second_call = fake.calls
    assert first_call["response_format"]["type"] == "json_schema"
    feedback = second_call["messages"][-1]
    assert feedback["role"] == "user" and "校验错误" in feedback["content"]
    assert "期望类型 string" in feedback["content"]


async def test_generate_structured_stops_at_max_attempts() -> None:
    fake = StructuredFakeLLM(["bad", "still bad", "never used"])
    with pytest.raises(StructuredOutputError) as caught:
        await generate_structured(
            cast(LLM, fake),
            [cast(Any, {"role": "user", "content": "给个结果"})],
            SCHEMA,
            max_attempts=2,
        )
    assert caught.value.attempts == 2
    assert len(fake.calls) == 2
    assert caught.value.usage.total_tokens == 30


async def test_agent_output_schema_repairs_final_answer(tmp_path: Path) -> None:
    fake = StructuredFakeLLM(["这不是 JSON", json.dumps({"answer": "ok"})])
    session = Session(id="s", created_at="now", cwd=str(tmp_path))

    async def approve(request: Any) -> ApprovalOutcome:
        del request
        return ApprovalOutcome.ALLOWED_ONCE

    notices: list[str] = []
    agent = make_agent(
        llm=cast(LLM, fake),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, [approve]),
        output_schema=SCHEMA,
        structured_max_attempts=3,
        on_notice=notices.append,
    )
    answer = await agent.run(session, "返回答案")
    assert json.loads(answer) == {"answer": "ok"}
    assert len(fake.calls) == 2
    assert any("结构化输出校验失败" in notice for notice in notices)
    assert "JSON Schema" in fake.calls[0]["messages"][0]["content"]


async def test_agent_output_schema_raises_after_limit(tmp_path: Path) -> None:
    fake = StructuredFakeLLM(["bad", "still bad", "never used"])
    session = Session(id="s", created_at="now", cwd=str(tmp_path))

    async def approve(request: Any) -> ApprovalOutcome:
        del request
        return ApprovalOutcome.ALLOWED_ONCE

    agent = make_agent(
        llm=cast(LLM, fake),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, [approve]),
        output_schema=SCHEMA,
        structured_max_attempts=2,
    )
    with pytest.raises(AgentError, match="2 次尝试后仍不合法"):
        await agent.run(session, "返回答案")
    assert len(fake.calls) == 2
