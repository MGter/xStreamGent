"""上下文裁剪的单元测试：Token 估算、丢弃旧轮次、缩短工具输出。"""

from __future__ import annotations

from typing import Any, cast  # Any=任意类型；cast=类型检查器断言

import pytest  # 测试框架
from openai.types.chat import ChatCompletionMessageParam  # 消息类型

from xsgent.agent.context import (  # 被测函数与常量
    TOOL_PLACEHOLDER,
    build_request_messages,
    estimate_messages_tokens,
    estimate_tokens,
)


def _msg(role: str, content: str | None = None, **extra: Any) -> ChatCompletionMessageParam:
    """造一条消息字典。"""
    data: dict[str, Any] = {"role": role, "content": content}
    data.update(extra)
    return cast(ChatCompletionMessageParam, data)


def _tool_call_message(call_id: str = "c1") -> ChatCompletionMessageParam:
    """造一条带工具调用的 assistant 消息。"""
    return _msg(
        "assistant",
        None,
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
            }
        ],
    )


def _system_message(prompt: str = "sys") -> ChatCompletionMessageParam:
    """造一条 system 消息，方便手算预算。"""
    return _msg("system", prompt)


def test_estimate_tokens_rough() -> None:
    """空文本是 0；非空文本大于 0，中文按每字符约一个 token 估算。"""
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcdef") > 0
    # 中文两个字符按非 ASCII 计，估算值应比两个英文字符高
    assert estimate_tokens("你好") > estimate_tokens("ab")


def test_under_budget_keeps_everything() -> None:
    """预算充足时，历史原样保留，只在最前面加 system。"""
    history = [_msg("user", "q1"), _msg("assistant", "a1"), _msg("user", "q2")]

    result = build_request_messages("sys", history, 100_000)

    assert result.messages == [_system_message("sys"), *history]
    assert result.dropped_turns == 0
    assert result.shortened_tool_messages == 0
    assert result.dropped_messages == 0


def test_drops_oldest_turns_when_over_budget() -> None:
    """预算只够最近两轮时，最早的一轮被整轮丢弃。"""
    history = [
        _msg("user", "u1"),
        _msg("assistant", "a1"),
        _msg("user", "u2"),
        _msg("assistant", "a2"),
        _msg("user", "u3"),
    ]
    kept_messages = [_system_message("sys"), *history[2:]]
    budget = estimate_messages_tokens(kept_messages)  # 刚好装下 system + 后两轮

    result = build_request_messages("sys", history, budget)

    assert result.messages == kept_messages
    assert result.dropped_turns == 1  # 第一轮被丢弃


def test_long_tool_output_is_shortened_first() -> None:
    """当前轮的工具输出过长时，先截到 2000 字符附提示，而不是直接丢消息。"""
    history = [
        _msg("user", "q"),
        _tool_call_message(),
        _msg("tool", "x" * 10_000, tool_call_id="c1"),
    ]

    result = build_request_messages("sys", history, 2000)

    assert result.dropped_turns == 0
    assert result.shortened_tool_messages == 1
    assert result.dropped_messages == 0
    tool = result.messages[-1]
    content = tool["content"]  # type: ignore[typeddict-item]
    assert isinstance(content, str)
    assert content.startswith("x" * 2000)
    assert "已截断" in content
    assert len(content) < 3000
    # 消息结构没有变化：user、assistant(tool_calls)、tool 都还在
    assert len(result.messages) == 4


def test_tiny_budget_replaces_tool_output_then_drops_group() -> None:
    """预算极小时：先换占位符，再整组丢掉 assistant(tool_calls)+tool，只留 user。"""
    history = [
        _msg("user", "q"),
        _tool_call_message(),
        _msg("tool", "x" * 10_000, tool_call_id="c1"),
    ]

    result = build_request_messages("sys", history, 50)

    # system + user 被保留；assistant 工具调用和它的 tool 结果作为一组一起被丢
    assert result.messages == [_system_message("sys"), _msg("user", "q")]
    assert result.dropped_messages == 2
    assert result.shortened_tool_messages == 1


def test_user_message_is_never_dropped() -> None:
    """用户当前提问超过预算也保留，让 API 去报真实的上下文错误。"""
    huge_user = _msg("user", "x" * 5000)

    result = build_request_messages("sys", [huge_user], 10)

    assert result.messages == [_system_message("sys"), huge_user]
    assert result.dropped_turns == 0
    assert result.dropped_messages == 0


def test_tool_calls_and_results_stay_paired_after_dropping_turns() -> None:
    """丢掉旧轮次后，留下的每条 tool 消息都仍有对应的 assistant tool_calls。"""
    history = [
        _msg("user", "u1"),
        _tool_call_message("c1"),
        _msg("tool", "r1", tool_call_id="c1"),
        _msg("assistant", "a1"),
        _msg("user", "u2"),
        _tool_call_message("c2"),
        _msg("tool", "r2", tool_call_id="c2"),
        _msg("assistant", "a2"),
        _msg("user", "u3"),
    ]
    # 预算只装得下最后一轮 user
    result = build_request_messages("sys", history, 30)

    assert result.dropped_turns >= 1
    assert result.messages[1]["role"] == "user"
    # 收集已声明的 tool_call id 和出现的 tool 结果 id，确保没有孤儿 tool 消息
    declared: set[str] = set()
    for message in result.messages:
        data = cast(dict[str, Any], message)
        for call in data.get("tool_calls") or []:
            declared.add(call["id"])
        if data.get("role") == "tool":
            assert data["tool_call_id"] in declared


def test_empty_history_returns_only_system() -> None:
    """没有历史时只返回 system 消息。"""
    result = build_request_messages("sys", [], 1000)
    assert result.messages == [_system_message("sys")]


def test_tool_placeholder_is_reused_as_marker() -> None:
    """占位符常量内容稳定，测试里的 TINY budget 场景确实会用到它。"""
    assert TOOL_PLACEHOLDER.startswith("[较早的工具输出")


def test_non_positive_budget_raises() -> None:
    """预算必须为正数。"""
    for bad in (0, -1):
        with pytest.raises(ValueError, match="max_tokens"):
            build_request_messages("sys", [_msg("user", "q")], bad)
