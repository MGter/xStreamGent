"""LLM 流式客户端的单元测试；用假客户端代替真实网络请求。"""

from __future__ import annotations

from collections.abc import AsyncIterator  # 异步迭代器类型标注
from types import SimpleNamespace  # 快速创建“只有属性”的假对象
from typing import Any, cast  # Any=任意类型；cast=告诉类型检查器“按这个类型看”

import httpx2  # OpenAI SDK 底层用的 HTTP 库，测试里用来构造带状态码的错误
import pytest  # 测试框架
from openai import APIStatusError, AsyncOpenAI  # SDK 的真实类型，用于构造异常/标注
from pydantic import SecretStr  # 构造测试配置时要包装 key

from xsgent.config import Settings  # 配置对象
from xsgent.llm import (  # 被测类、事件和数据结
    LLM,
    AssistantTurn,
    LLMError,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)

# 测试用的消息列表，格式和真实请求一致
MESSAGES: list[dict[str, str]] = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "hi"},
]

# 测试用的 tools 参数（结构模仿真实请求）
TOOLS: Any = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }
]


def _chunk(
    content: str | None = None,
    tool_calls: list[Any] | None = None,
    *,
    with_choice: bool = True,
    usage: Any = None,
) -> Any:
    """造一个假的流式数据块，形状模仿 SDK 返回的 chunk。"""
    if not with_choice:  # 模拟没有 choices 的块
        return SimpleNamespace(choices=[], usage=usage)
    # 正常的块：choices[0].delta 里放正文和/或工具调用增量
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=usage)


def _tool_delta(
    index: int,
    *,
    call_id: str | None = None,
    name: str | None = None,
    arguments: str | None = None,
) -> Any:
    """造一个工具调用的增量片段。"""
    return SimpleNamespace(
        index=index,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


class FakeStream:
    """假的流对象：能被 async for 遍历，也能被 close()。"""

    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks  # 预先准备好的块
        self.closed = False  # 记录有没有被关闭，方便断言

    async def __aiter__(self) -> AsyncIterator[Any]:
        # 逐个把块交出去，模拟网络一块一块到达
        for chunk in self._chunks:
            yield chunk

    async def close(self) -> None:
        self.closed = True  # 模拟关闭连接


class FakeCompletions:
    """假的 completions 对象：create() 不联网，只记录调用参数并返回假流。"""

    def __init__(self, chunks: list[Any] | None = None, error: Exception | None = None) -> None:
        self.stream = FakeStream(chunks or [])  # 默认返回空流
        self.error = error  # 非空时 create() 直接抛这个异常
        self.calls: list[dict[str, Any]] = []  # 记录每次 create() 收到的参数

    async def create(self, **kwargs: Any) -> FakeStream:
        # **kwargs 收集所有按名字传入的参数，这里把它们记下来
        self.calls.append(kwargs)
        if self.error is not None:  # 测试错误路径
            raise self.error
        return self.stream  # 正常路径返回假流


def _settings() -> Settings:
    """造一份测试用配置。"""
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


def _llm(completions: FakeCompletions) -> tuple[LLM, FakeStream]:
    """用假对象拼出 LLM 内部的 client 形状，并把它注入 LLM。"""
    # OpenAI 客户端里用到的路径是 client.chat.completions，用 SimpleNamespace 模仿
    fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    # cast 只影响类型检查，不改变运行时行为；运行时传进去的就是这个假对象
    return LLM(_settings(), client=cast(AsyncOpenAI, fake)), completions.stream


async def test_stream_turn_yields_text_and_skips_empty() -> None:
    """纯文本回复：跳过空块，产出文本增量，最后给出完整的 TurnComplete。"""
    first = _chunk("你")
    first.model = "actual-model"
    completions = FakeCompletions(  # 准备一串包含各种情况的块
        [
            first,
            _chunk(None),  # 正文为 None
            _chunk(""),  # 正文为空串
            _chunk(with_choice=False),  # 没有 choices
            _chunk("好"),  # 正常文本
        ]
    )
    llm, stream = _llm(completions)

    # 异步列表推导：把所有产出的事件收集起来
    events = [event async for event in llm.stream_turn(MESSAGES)]  # type: ignore[arg-type]

    # 文本增量事件
    assert [event.text for event in events if isinstance(event, TextDelta)] == ["你", "好"]
    # 恰好一个“本轮完成”事件
    completes = [event for event in events if isinstance(event, TurnComplete)]
    assert len(completes) == 1
    # 完整回复里拼接好了全部文本，且没有工具调用
    assert completes[0].turn == AssistantTurn(content="你好", tool_calls=[])
    assert completes[0].turn.response_model == "actual-model"

    assert stream.closed  # 结束后流已被关闭
    assert completions.calls == [  # 没有传 tools；SDK 收到的参数完全符合预期
        {
            "model": "test-model",
            "messages": MESSAGES,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
    ]


async def test_stream_turn_assembles_split_tool_call() -> None:
    """工具调用的名字/参数分块到达时，应该按 index 拼成完整调用。"""
    completions = FakeCompletions(
        [
            # 第一块：带来了文本和第一个工具调用的开头
            _chunk(
                "我先读文件",
                [
                    _tool_delta(
                        0,
                        call_id="call_a",
                        name="read_file",
                        arguments='{"pa',
                    )
                ],
            ),
            # 第二块：继续第一个调用的参数（id、name 为空）
            _chunk(tool_calls=[_tool_delta(0, arguments='th": "a.txt"}')]),
            # 第三块：同一轮里的第二个工具调用，分成两段到达
            _chunk(tool_calls=[_tool_delta(1, call_id="call_b", name="run_command")]),
            _chunk(tool_calls=[_tool_delta(1, arguments='{"command": "ls"}')]),
        ]
    )
    llm, stream = _llm(completions)

    events = [
        event
        async for event in llm.stream_turn(MESSAGES, tools=TOOLS)  # type: ignore[arg-type]
    ]

    # 文本增量被正常产出
    assert [event.text for event in events if isinstance(event, TextDelta)] == ["我先读文件"]
    turn = next(event.turn for event in events if isinstance(event, TurnComplete))
    # 两个工具调用都拼装完整，参数 JSON 字符串被拼接回来
    assert turn == AssistantTurn(
        content="我先读文件",
        tool_calls=[
            ToolCall(id="call_a", name="read_file", arguments='{"path": "a.txt"}'),
            ToolCall(id="call_b", name="run_command", arguments='{"command": "ls"}'),
        ],
    )
    # tools 参数被一起发给 SDK
    assert completions.calls[0]["tools"] is TOOLS
    assert stream.closed


async def test_stream_turn_reports_usage() -> None:
    """最后的 usage 块会被收集到 TurnComplete.usage 里。"""
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12)
    completions = FakeCompletions(
        [
            _chunk("pong"),  # 正文块
            _chunk(with_choice=False, usage=usage),  # 最后只有 usage 的块
        ]
    )
    llm, _ = _llm(completions)

    events = [event async for event in llm.stream_turn(MESSAGES)]  # type: ignore[arg-type]
    complete = next(event for event in events if isinstance(event, TurnComplete))

    assert complete.turn.content == "pong"
    assert complete.usage == TokenUsage(prompt_tokens=10, completion_tokens=2, total_tokens=12)


async def test_initial_request_error_is_wrapped() -> None:
    """请求阶段的 SDK 异常应该转换成带 HTTP 状态码的 LLMError。"""
    request = httpx2.Request("POST", "http://test.example/v1/chat/completions")  # 造请求
    response = httpx2.Response(401, request=request)  # 造 401 响应
    error = APIStatusError("bad key", response=response, body=None)  # 造 SDK 的异常
    completions = FakeCompletions(error=error)  # 让 create() 抛这个异常
    llm, _ = _llm(completions)

    # 断言抛出 LLMError，且信息里包含 HTTP 401
    with pytest.raises(LLMError, match="HTTP 401") as exc_info:
        async for _ in llm.stream_turn(MESSAGES):  # type: ignore[arg-type]
            pass  # 不会走到这里
    assert "bad key" in str(exc_info.value)  # 原始错误信息也要保留


# ---------- H4：断流重试与推理内容 ----------


class FlakyStream(FakeStream):
    """先吐出 chunks，再抛 error（模拟流读到一半断开）。"""

    def __init__(self, chunks: list[Any], error: Exception) -> None:
        super().__init__(chunks)
        self._error = error

    async def __aiter__(self) -> AsyncIterator[Any]:
        for chunk in self._chunks:
            yield chunk
        raise self._error


class SequenceCompletions:
    """每次 create() 依次返回下一个流。"""

    def __init__(self, streams: list[FakeStream]) -> None:
        self.streams = list(streams)
        self.calls = 0

    async def create(self, **kwargs: Any) -> FakeStream:
        self.calls += 1
        return self.streams.pop(0)


def _seq_llm(streams: list[FakeStream]) -> tuple[LLM, SequenceCompletions]:
    completions = SequenceCompletions(streams)
    fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return LLM(_settings(), client=cast(AsyncOpenAI, fake)), completions


def _conn_error() -> Exception:
    from openai import APIConnectionError

    return APIConnectionError(request=httpx2.Request("POST", "http://test.example/v1"))


def _status_error(code: int) -> Exception:
    request = httpx2.Request("POST", "http://test.example/v1/chat/completions")
    return APIStatusError("boom", response=httpx2.Response(code, request=request), body=None)


@pytest.fixture(autouse=False)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    import xsgent.llm

    monkeypatch.setattr(xsgent.llm, "STREAM_RETRY_BASE_DELAY", 0.0)


async def test_stream_retries_when_interrupted_before_output(no_backoff: None) -> None:
    # 第一次只收到工具调用片段（尚未向上层产出）就断开，可以安全重试
    partial = [_chunk(tool_calls=[_tool_delta(0, call_id="c1", name="read_file")])]
    llm, completions = _seq_llm([FlakyStream(partial, _conn_error()), FakeStream([_chunk("好")])])
    events = [event async for event in llm.stream_turn(MESSAGES)]  # type: ignore[arg-type]
    assert completions.calls == 2
    final = events[-1]
    assert isinstance(final, TurnComplete)
    assert final.turn == AssistantTurn(content="好")


async def test_stream_does_not_retry_after_text_or_on_client_error(no_backoff: None) -> None:
    llm, completions = _seq_llm(
        [FlakyStream([_chunk("半句")], _conn_error()), FakeStream([_chunk("x")])]
    )
    with pytest.raises(LLMError):
        async for _ in llm.stream_turn(MESSAGES):  # type: ignore[arg-type]
            pass
    assert completions.calls == 1  # 已经展示过文本，不重试

    llm, completions = _seq_llm([FlakyStream([], _status_error(400)), FakeStream([_chunk("x")])])
    with pytest.raises(LLMError, match="HTTP 400"):
        async for _ in llm.stream_turn(MESSAGES):  # type: ignore[arg-type]
            pass
    assert completions.calls == 1  # 4xx 不重试


async def test_stream_gives_up_after_retry_budget(no_backoff: None) -> None:
    streams: list[FakeStream] = [FlakyStream([], _status_error(503)) for _ in range(3)]
    llm, completions = _seq_llm(streams)
    with pytest.raises(LLMError, match="HTTP 503"):
        async for _ in llm.stream_turn(MESSAGES):  # type: ignore[arg-type]
            pass
    assert completions.calls == 3  # 首次 + 2 次重试


async def test_reasoning_content_is_streamed_but_not_in_content() -> None:
    from xsgent.llm import ReasoningDelta

    def chunk(reasoning: str | None, content: str | None) -> Any:
        delta = SimpleNamespace(content=content, tool_calls=None, reasoning_content=reasoning)
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

    llm, _ = _llm(FakeCompletions([chunk("先想", None), chunk("一下", None), chunk(None, "答案")]))
    events = [event async for event in llm.stream_turn(MESSAGES)]  # type: ignore[arg-type]
    assert [e.text for e in events if isinstance(e, ReasoningDelta)] == ["先想", "一下"]
    final = events[-1]
    assert isinstance(final, TurnComplete)
    assert final.turn.content == "答案"
    assert final.turn.reasoning == "先想一下"


async def test_chat_reasoning_replayed_in_same_tool_loop_only() -> None:
    """openai-chat 同回合工具循环内回传 reasoning_content，新用户回合不回传。"""

    class CapturingCompletions:
        def __init__(self, responses: list[list[Any]]) -> None:
            self.responses = list(responses)
            self.calls: list[dict[str, Any]] = []

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls.append(kwargs)
            return FakeStream(self.responses.pop(0))

    r_chunk = SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=None,
                    reasoning_content="先查文件",
                    tool_calls=[
                        _tool_delta(0, call_id="c1", name="read_file", arguments='{"path":"a"}')
                    ],
                )
            )
        ],
        usage=None,
    )
    completions = CapturingCompletions([[r_chunk], [_chunk("完成")], [_chunk("第二回合")]])
    fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    llm = LLM(_settings(), client=cast(AsyncOpenAI, fake))

    # 第 1 步：模型发出 reasoning_content + tool_call
    _ = [e async for e in llm.stream_turn(MESSAGES, tools=TOOLS)]  # type: ignore[arg-type]
    # 第 2 步：同回合回传 tool 结果 -> 应自动补回 reasoning_content
    same_turn: list[dict[str, Any]] = [
        *MESSAGES,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    _ = [e async for e in llm.stream_turn(same_turn, tools=TOOLS)]  # type: ignore[arg-type]
    assert completions.calls[1]["messages"][2]["reasoning_content"] == "先查文件"
    # 不污染调用方原消息列表
    assert "reasoning_content" not in same_turn[2]

    # 新用户回合后 -> 不再回传旧回合的 reasoning_content
    next_turn: list[dict[str, Any]] = [
        *same_turn,
        {"role": "assistant", "content": "完成"},
        {"role": "user", "content": "再问一个"},
    ]
    _ = [e async for e in llm.stream_turn(next_turn, tools=TOOLS)]  # type: ignore[arg-type]
    assert "reasoning_content" not in completions.calls[2]["messages"][2]


async def test_chat_reasoning_replay_recovers_from_400() -> None:
    """网关若以 HTTP 400 拒绝 reasoning_content 回传，则剥离后重试且后续不再注入。"""

    class RejectReasoningCompletions:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls.append(kwargs)
            if any(
                isinstance(m, dict) and "reasoning_content" in m for m in kwargs["messages"]
            ):
                raise _status_error(400)
            if len(self.calls) == 1:
                delta = SimpleNamespace(
                    content=None,
                    reasoning_content="推理",
                    tool_calls=[
                        _tool_delta(0, call_id="c1", name="read_file", arguments='{"path":"a"}')
                    ],
                )
                return FakeStream(
                    [SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)]
                )
            return FakeStream([_chunk("ok")])

    completions = RejectReasoningCompletions()
    fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    llm = LLM(_settings(), client=cast(AsyncOpenAI, fake))

    _ = [e async for e in llm.stream_turn(MESSAGES, tools=TOOLS)]  # type: ignore[arg-type]
    same_turn: list[dict[str, Any]] = [
        *MESSAGES,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    events = [e async for e in llm.stream_turn(same_turn, tools=TOOLS)]  # type: ignore[arg-type]
    assert any(isinstance(e, TurnComplete) and e.turn.content == "ok" for e in events)
    assert len(completions.calls) == 3  # 首次 + 注入被 400 拒 + 剥离重试成功
    assert "reasoning_content" in completions.calls[1]["messages"][2]
    assert "reasoning_content" not in completions.calls[2]["messages"][2]
    assert llm._chat_reasoning_rejected is True


async def test_parallel_tool_calls_sent_and_recovers_from_400() -> None:
    """带 tools 时显式发送 parallel_tool_calls=True；网关 400 拒绝后剥离重试并记住。"""

    class RejectParallelCompletions:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls.append(kwargs)
            if kwargs.get("parallel_tool_calls"):
                req = httpx2.Request("POST", "http://test.example/v1/chat/completions")
                raise APIStatusError(
                    "unknown parameter parallel_tool_calls",
                    response=httpx2.Response(400, request=req),
                    body={"error": {"message": "unknown parameter parallel_tool_calls"}},
                )
            return FakeStream([_chunk("ok")])

    completions = RejectParallelCompletions()
    fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    llm = LLM(_settings(), client=cast(AsyncOpenAI, fake))

    events = [e async for e in llm.stream_turn(MESSAGES, tools=TOOLS)]  # type: ignore[arg-type]
    assert any(isinstance(e, TurnComplete) and e.turn.content == "ok" for e in events)
    assert len(completions.calls) == 2
    assert completions.calls[0]["parallel_tool_calls"] is True
    assert "parallel_tool_calls" not in completions.calls[1]
    assert llm._parallel_tool_calls_rejected is True

    # 后续请求不再发送 parallel_tool_calls
    _ = [e async for e in llm.stream_turn(MESSAGES, tools=TOOLS)]  # type: ignore[arg-type]
    assert "parallel_tool_calls" not in completions.calls[2]


