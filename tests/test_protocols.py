"""协议适配层（xsgent.protocols）的测试：用 httpx2.MockTransport 代替真实网络。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from typing import Any

import httpx2
import pytest

from xsgent.llm import (
    AssistantTurn,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    ToolCallDelta,
    TurnComplete,
)
from xsgent.protocols import (
    API_KINDS,
    API_LABELS,
    DEFAULT_BASE_URLS,
    Endpoint,
    ProtocolError,
    ProtocolStreamError,
    describe_endpoint_url,
    list_models,
    stream_turn,
)
from xsgent.protocols import _http as http_module
from xsgent.protocols._http import SSEDecoder, SSEEvent, error_message, new_client
from xsgent.protocols.gemini import SKIP_SIGNATURE, STATE_SIGNATURES

STREAM_KINDS = ("openai-responses", "anthropic", "gemini")
CACHE = {"type": "ephemeral"}

# 每种协议一个端点；base_url 故意带着结尾的斜杠
ENDPOINTS: dict[str, Endpoint] = {
    "openai-chat": Endpoint("openai-chat", "https://openai.test/v1/", "sk-chat", model="gpt-x"),
    "openai-responses": Endpoint(
        "openai-responses", "https://openai.test/v1/", "sk-resp", model="gpt-x"
    ),
    "anthropic": Endpoint("anthropic", "https://anthropic.test/", "sk-ant", model="claude-x"),
    "gemini": Endpoint("gemini", "https://gemini.test/", "g-key", model="gemini-2.5-pro"),
}
ANTHROPIC = ENDPOINTS["anthropic"]
GEMINI = ENDPOINTS["gemini"]
RESPONSES = ENDPOINTS["openai-responses"]

PATH_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"path": {"type": "string"}}}
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {"name": "read_file", "description": "读取文件", "parameters": PATH_SCHEMA},
    }
]


def call(call_id: str, name: str = "read_file", arguments: str = "{}") -> dict[str, Any]:
    """Chat Completions 形状的一次工具调用。"""
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def assistant(content: str | None, *calls: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = list(calls)
    return message


def tool(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def user(content: Any) -> dict[str, Any]:
    return {"role": "user", "content": content}


def system(content: str) -> dict[str, Any]:
    return {"role": "system", "content": content}


def image(url: str) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": url}}


# system + user + 带两个工具调用的 assistant + 两条工具结果 + user
CONVERSATION: list[dict[str, Any]] = [
    system("你是编码助手"),
    user("看看这两个文件"),
    assistant(
        "我来读一下",
        call("call_a", arguments='{"path": "a.txt"}'),
        call("call_b", arguments='{"path": "b.txt"}'),
    ),
    tool("call_a", "A 的内容"),
    tool("call_b", "错误：b.txt 不存在"),
    user("总结一下"),
]

# 第二个工具调用没有结果的历史（例如回合被中断过）
MISSING_RESULT: list[dict[str, Any]] = [
    user("看看这两个文件"),
    assistant(None, call("call_a"), call("call_b")),
    tool("call_a", "A 的内容"),
    user("继续"),
]

SIMPLE: list[dict[str, Any]] = [user("你好")]


def sse(*payloads: Any) -> bytes:
    """把若干 JSON 负载写成 SSE 正文；带 type 的负载同时写出 event: 行。"""
    lines: list[str] = []
    for payload in payloads:
        if isinstance(payload, dict) and isinstance(payload.get("type"), str):
            lines.append(f"event: {payload['type']}")
        lines.append("data: " + json.dumps(payload, ensure_ascii=False))
        lines.append("")
    return ("\n".join(lines) + "\n").encode()


class _Body(httpx2.AsyncByteStream):
    """分小块吐出正文的响应流；可以在发完后抛异常，模拟连接中途断开。"""

    def __init__(self, content: bytes, chunk: int, error: Exception | None) -> None:
        self._content = content
        self._chunk = chunk
        self._error = error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._content), self._chunk):
            yield self._content[start : start + self._chunk]
        if self._error is not None:
            raise self._error


@dataclass
class Reply:
    """假服务端的一次应答。"""

    status: int = 200
    content: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    chunk: int = 0  # 大于 0 时把正文切成这么大的块逐块发出
    error: Exception | None = None  # 正文发完后抛出的异常

    def build(self) -> httpx2.Response:
        if self.chunk or self.error is not None:
            stream = _Body(self.content, self.chunk or len(self.content) or 1, self.error)
            return httpx2.Response(self.status, headers=self.headers, stream=stream)
        return httpx2.Response(self.status, headers=self.headers, content=self.content)


def stream_reply(*payloads: Any, chunk: int = 0) -> Reply:
    headers = {"content-type": "text/event-stream"}
    return Reply(content=sse(*payloads), headers=headers, chunk=chunk)


def json_reply(data: Any, status: int = 200, headers: dict[str, str] | None = None) -> Reply:
    content = json.dumps(data, ensure_ascii=False).encode()
    return Reply(status=status, content=content, headers=headers or {})


def error_reply(message: str, status: int, headers: dict[str, str] | None = None) -> Reply:
    return json_reply({"error": {"message": message}}, status, headers)


class Server:
    """假服务端：记录收到的请求，按顺序应答；应答用完后重复最后一个。"""

    def __init__(self, *replies: Reply | Exception) -> None:
        self.requests: list[httpx2.Request] = []
        self._replies = list(replies)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        reply = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply.build()

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self))

    def body(self, index: int = -1) -> Any:
        """第 index 个请求的 JSON 正文。"""
        return json.loads(self.requests[index].content)

    def urls(self) -> list[str]:
        return [str(request.url) for request in self.requests]


async def run_turn(
    server: Server,
    endpoint: Endpoint,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> list[StreamEvent]:
    """对假服务端跑一轮 stream_turn，收集全部事件。"""
    async with server.client() as client:
        stream = stream_turn(endpoint, messages, tools, client=client, **kwargs)
        return [event async for event in stream]


async def run_until_error(
    server: Server, endpoint: Endpoint
) -> tuple[list[StreamEvent], ProtocolStreamError]:
    """跑一轮预期中途失败的请求，返回失败前收到的事件和异常。"""
    received: list[StreamEvent] = []
    with pytest.raises(ProtocolStreamError) as caught:
        async with server.client() as client:
            async for event in stream_turn(endpoint, SIMPLE, client=client):
                received.append(event)
    return received, caught.value


def final_turn(events: list[StreamEvent]) -> TurnComplete:
    """最后一个事件必须是 TurnComplete，且全程只有这一个。"""
    assert sum(isinstance(event, TurnComplete) for event in events) == 1
    last = events[-1]
    assert isinstance(last, TurnComplete)
    return last


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """把重试前的等待换成只记录时长：测试不真正睡眠。"""
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(http_module, "_sleep", fake_sleep)
    return recorded


# ---- 各协议流式事件的简写


def a_start(index: int, **block: Any) -> dict[str, Any]:
    """Anthropic 的 content_block_start。"""
    return {"type": "content_block_start", "index": index, "content_block": block}


def a_delta(index: int, kind: str, **fields: Any) -> dict[str, Any]:
    """Anthropic 的 content_block_delta。"""
    return {"type": "content_block_delta", "index": index, "delta": {"type": kind, **fields}}


def a_end(stop_reason: str, output_tokens: int, **delta: Any) -> dict[str, Any]:
    """Anthropic 的 message_delta。"""
    return {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, **delta},
        "usage": {"output_tokens": output_tokens},
    }


def g_chunk(*parts: dict[str, Any], finish: str | None = None, **extra: Any) -> dict[str, Any]:
    """Gemini 的一块 GenerateContentResponse。"""
    candidate: dict[str, Any] = {"content": {"role": "model", "parts": list(parts)}, "index": 0}
    if finish is not None:
        candidate["finishReason"] = finish
    return {"candidates": [candidate], **extra}


def g_call(name: str, args: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    """Gemini 的 functionCall part；extra 是和 functionCall 并列的字段（如思考签名）。"""
    function_call: dict[str, Any] = {"name": name}
    if args is not None:
        function_call["args"] = args
    return {"functionCall": function_call, **extra}


def r_event(kind: str, **fields: Any) -> dict[str, Any]:
    """Responses 的 response.* 事件。"""
    return {"type": f"response.{kind}", **fields}


def r_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    """Responses 的 function_call 输出条目。"""
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
    }


# 各协议最简单的一段成功流：只回一个“好”字
ANTHROPIC_OK: list[dict[str, Any]] = [
    {
        "type": "message_start",
        "message": {"model": "actual", "usage": {"input_tokens": 3, "output_tokens": 1}},
    },
    a_start(0, type="text", text=""),
    a_delta(0, "text_delta", text="好"),
    {"type": "content_block_stop", "index": 0},
    a_end("end_turn", 2),
    {"type": "message_stop"},
]
GEMINI_OK: list[dict[str, Any]] = [
    g_chunk({"text": "好"}, modelVersion="actual"),
    g_chunk(
        {"text": ""},
        finish="STOP",
        usageMetadata={"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5},
    ),
]
RESPONSES_OK: list[dict[str, Any]] = [
    r_event("created", response={"status": "in_progress", "model": "actual"}),
    r_event("output_text.delta", output_index=0, delta="好"),
    r_event("completed", response={"usage": {"input_tokens": 3, "output_tokens": 2}}),
]
OK_STREAMS: dict[str, list[dict[str, Any]]] = {
    "anthropic": ANTHROPIC_OK,
    "gemini": GEMINI_OK,
    "openai-responses": RESPONSES_OK,
}
OK_EVENTS: list[StreamEvent] = [
    TextDelta("好"),
    TurnComplete(
        AssistantTurn(content="好"),
        usage=TokenUsage(prompt_tokens=3, completion_tokens=2, total_tokens=5),
        finish_reason="stop",
    ),
]

# 各协议自己的 401 响应正文，以及期望提取出来的说明
AUTH_ERRORS: dict[str, tuple[Any, str]] = {
    "anthropic": (
        {
            "type": "error",
            "error": {"type": "authentication_error", "message": "invalid x-api-key"},
        },
        "invalid x-api-key",
    ),
    "gemini": (
        [{"error": {"code": 401, "message": "API key not valid", "status": "UNAUTHENTICATED"}}],
        "API key not valid",
    ),
    "openai-responses": (
        {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error"}},
        "Incorrect API key provided",
    ),
}


# ---------------------------------------------------------------- 公共常量与 URL


def test_api_kinds_have_labels_and_default_base_urls() -> None:
    assert API_KINDS == ("openai-chat", "openai-responses", "anthropic", "gemini")
    assert API_LABELS == {
        "openai-chat": "OpenAI Chat Completions",
        "openai-responses": "OpenAI Responses",
        "anthropic": "Anthropic Messages",
        "gemini": "Gemini API",
    }
    assert DEFAULT_BASE_URLS == {
        "openai-chat": "https://api.openai.com/v1",
        "openai-responses": "https://api.openai.com/v1",
        "anthropic": "https://api.anthropic.com",
        "gemini": "https://generativelanguage.googleapis.com/v1beta",
    }


GEMINI_SUFFIX = "/models/{model}:streamGenerateContent?alt=sse"


@pytest.mark.parametrize(
    ("api", "base_url", "expected"),
    [
        ("openai-chat", "https://gw.test/v1/", "https://gw.test/v1/chat/completions"),
        ("openai-responses", " https://gw.test/v1 ", "https://gw.test/v1/responses"),
        ("openai-responses", "", "https://api.openai.com/v1/responses"),
        ("anthropic", "", "https://api.anthropic.com/v1/messages"),
        ("anthropic", "https://gw.test/claude/", "https://gw.test/claude/v1/messages"),
        ("anthropic", "https://gw.test/claude/v1/", "https://gw.test/claude/v1/messages"),
        ("gemini", "", "https://generativelanguage.googleapis.com/v1beta" + GEMINI_SUFFIX),
        ("gemini", "https://gw.test/google", "https://gw.test/google/v1beta" + GEMINI_SUFFIX),
        ("gemini", "https://gw.test/v1alpha/", "https://gw.test/v1alpha" + GEMINI_SUFFIX),
    ],
)
def test_describe_endpoint_url_shows_the_chat_request_url(
    api: str, base_url: str, expected: str
) -> None:
    assert describe_endpoint_url(api, base_url) == expected


def test_describe_endpoint_url_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError, match="不支持的接口类型"):
        describe_endpoint_url("cohere", "https://x.test")


def test_endpoint_repr_hides_api_key_and_extra_headers() -> None:
    endpoint = Endpoint("anthropic", "https://x.test", "sk-secret", headers=(("x-token", "t0p"),))
    assert "sk-secret" not in repr(endpoint)
    assert "t0p" not in repr(endpoint)


def test_importing_the_package_loads_neither_httpx2_nor_llm() -> None:
    """llm.py 要在模块顶部引用本包：这里一旦反过来导入 xsgent.llm 就会成环。"""
    code = (
        "import sys, xsgent.protocols; "
        "print(sorted(name for name in ('httpx2', 'xsgent.llm') if name in sys.modules))"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


# ---------------------------------------------------------------- SSE 解码


def test_sse_decoder_joins_multiline_data_and_skips_comments() -> None:
    decoder = SSEDecoder()
    events = decoder.feed(
        b": keep-alive\n"
        b"event: note\n"
        b"id: 7\n"
        b"data: first\n"
        b"data:second\n"
        b"\n"
        b"event: empty\n"
        b"\n"
        b"data: [DONE]\n"
        b"\n"
    )
    # 没有 data 的事件不派发，它的 event 名也不会串到下一个事件上
    assert events == [SSEEvent("note", "first\nsecond"), SSEEvent("", "[DONE]")]


def test_sse_decoder_handles_crlf_and_events_split_across_chunks() -> None:
    decoder = SSEDecoder()
    stream = "event: a\r\ndata: 你好\r\n\r\ndata: x\rdata: y\r\r".encode()
    events: list[SSEEvent] = []
    for index in range(len(stream)):  # 逐字节喂入：\r\n 和多字节字符都会被切开
        events.extend(decoder.feed(stream[index : index + 1]))
    events.extend(decoder.flush())
    assert events == [SSEEvent("a", "你好"), SSEEvent("", "x\ny")]


def test_sse_decoder_keeps_unicode_line_separators_inside_data() -> None:
    """JSON 字符串里未转义的 U+2028 / U+0085 不是 SSE 的换行，不能把事件切碎。"""
    payload = {"text": "第一行\u2028第二行\u0085第三行\x0c"}
    events = SSEDecoder().feed(sse(payload))
    assert [json.loads(event.data) for event in events] == [payload]


def test_sse_decoder_flushes_last_event_without_trailing_blank_line() -> None:
    decoder = SSEDecoder()
    assert decoder.feed(b"\xef\xbb\xbfdata: one\n\ndata: two") == [SSEEvent("", "one")]
    assert decoder.flush() == [SSEEvent("", "two")]
    assert decoder.flush() == []


def test_sse_decoder_rejects_oversized_line() -> None:
    decoder = SSEDecoder(max_line_bytes=16)
    decoder.feed(b"data: 0123456789")
    with pytest.raises(ProtocolStreamError, match="单行数据超过"):
        decoder.feed(b"0123456789")


# ---------------------------------------------------------------- 错误信息提取


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"error": {"message": "bad key", "type": "auth"}}', "bad key"),
        (b'{"error": "quota exceeded"}', "quota exceeded"),
        (b'{"message": "no such route"}', "no such route"),
        (b'{"detail": "Not Found"}', "Not Found"),
        (b'{"detail": [{"msg": "field required"}]}', '[{"msg": "field required"}]'),
        (b'[{"error": {"code": 400, "message": "bad\\n  request"}}]', "bad request"),
        (b"<html><head><title>502 Bad Gateway</title></head></html>", "502 Bad Gateway"),
        (b"upstream  connect\nerror", "upstream connect error"),
        (b'{"code": 7}', '{"code": 7}'),
        (b"   ", ""),
    ],
)
def test_error_message_extracts_one_line_from_error_bodies(body: bytes, expected: str) -> None:
    assert error_message(body) == expected


def test_error_message_truncates_unrecognized_text_to_300_chars() -> None:
    assert error_message("x" * 1000) == "x" * 300 + "…"


# ---------------------------------------------------------------- stream_turn 通用行为


def test_stream_turn_rejects_openai_chat_and_unknown_kinds() -> None:
    with pytest.raises(ValueError, match="openai-chat"):
        stream_turn(ENDPOINTS["openai-chat"], SIMPLE)
    with pytest.raises(ValueError, match="不支持的接口类型"):
        stream_turn(Endpoint("cohere", "https://x.test", "k", model="m"), SIMPLE)


@pytest.mark.parametrize("api", STREAM_KINDS)
async def test_stream_turn_without_model_fails_before_sending(api: str) -> None:
    server = Server(stream_reply(*OK_STREAMS[api]))
    with pytest.raises(ProtocolError, match="还没有指定模型"):
        await run_turn(server, replace(ENDPOINTS[api], model=" "), SIMPLE)
    assert server.requests == []


@pytest.mark.parametrize("api", STREAM_KINDS)
async def test_minimal_stream_yields_text_then_single_turn_complete(api: str) -> None:
    server = Server(stream_reply(*OK_STREAMS[api]))
    events = await run_turn(server, ENDPOINTS[api], SIMPLE)
    assert events == OK_EVENTS
    assert isinstance(events[-1], TurnComplete) and events[-1].turn.response_model == "actual"


@pytest.mark.parametrize("api", STREAM_KINDS)
async def test_http_401_raises_protocol_error_without_retry(api: str, sleeps: list[float]) -> None:
    body, text = AUTH_ERRORS[api]
    server = Server(json_reply(body, status=401))
    with pytest.raises(ProtocolError) as caught:
        await run_turn(server, ENDPOINTS[api], SIMPLE)
    error = caught.value
    assert not isinstance(error, ProtocolStreamError)
    assert error.status_code == 401
    assert error.retryable is False
    assert str(error) == f"API 请求失败（HTTP 401）：{text}"
    assert len(server.requests) == 1
    assert sleeps == []


@pytest.mark.parametrize("api", STREAM_KINDS)
async def test_http_500_is_retried_then_succeeds(api: str, sleeps: list[float]) -> None:
    server = Server(error_reply("boom", 500), stream_reply(*OK_STREAMS[api]))
    assert await run_turn(server, ENDPOINTS[api], SIMPLE) == OK_EVENTS
    assert len(server.requests) == 2
    assert server.requests[0].content == server.requests[1].content
    assert sleeps == [0.5]


async def test_retries_back_off_exponentially_up_to_the_cap(sleeps: list[float]) -> None:
    server = Server(error_reply("overloaded", 503))
    with pytest.raises(ProtocolError) as caught:
        await run_turn(server, replace(ANTHROPIC, max_retries=6), SIMPLE)
    assert caught.value.status_code == 503
    assert caught.value.retryable is True
    assert str(caught.value) == "API 请求失败（HTTP 503）：overloaded"
    assert len(server.requests) == 7
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]


@pytest.mark.parametrize(
    ("header", "expected"), [("2", 2.0), ("120", 30.0), ("soon", 0.5), ("0", 0.5)]
)
async def test_rate_limit_honours_numeric_retry_after(
    header: str, expected: float, sleeps: list[float]
) -> None:
    limited = error_reply("slow down", 429, {"retry-after": header})
    server = Server(limited, stream_reply(*RESPONSES_OK))
    assert await run_turn(server, RESPONSES, SIMPLE) == OK_EVENTS
    assert sleeps == [expected]


async def test_max_retries_zero_fails_on_first_server_error(sleeps: list[float]) -> None:
    server = Server(Reply(status=502, content=b"<html><title>502 Bad Gateway</title></html>"))
    with pytest.raises(ProtocolError, match=r"API 请求失败（HTTP 502）：502 Bad Gateway"):
        await run_turn(server, replace(GEMINI, max_retries=0), SIMPLE)
    assert len(server.requests) == 1
    assert sleeps == []


async def test_connection_error_is_retried_then_succeeds(sleeps: list[float]) -> None:
    server = Server(httpx2.ConnectError("connection refused"), stream_reply(*ANTHROPIC_OK))
    assert await run_turn(server, ANTHROPIC, SIMPLE) == OK_EVENTS
    assert len(server.requests) == 2
    assert sleeps == [0.5]


async def test_connect_timeout_after_retries_raises_protocol_error_with_cause() -> None:
    server = Server(httpx2.ConnectTimeout(""))
    with pytest.raises(ProtocolError) as caught:
        await run_turn(server, replace(GEMINI, max_retries=1), SIMPLE)
    assert str(caught.value) == "API 请求失败：连接超时"
    assert caught.value.status_code is None
    assert caught.value.retryable is True
    assert isinstance(caught.value.__cause__, httpx2.ConnectTimeout)
    assert len(server.requests) == 2


async def test_redirect_is_reported_instead_of_followed() -> None:
    server = Server(Reply(status=307, headers={"location": "https://other.test/v1/messages"}))
    with pytest.raises(ProtocolError, match=r"HTTP 307.*重定向到 https://other\.test/v1/messages"):
        await run_turn(server, ANTHROPIC, SIMPLE)
    assert len(server.requests) == 1


async def test_base_url_without_scheme_is_rejected_before_sending() -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    with pytest.raises(ProtocolError, match="API 地址不合法"):
        await run_turn(server, replace(ANTHROPIC, base_url="gw.test"), SIMPLE)
    assert server.requests == []


async def test_non_ascii_api_key_fails_with_protocol_error() -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    with pytest.raises(ProtocolError, match="API 请求失败：请求无法发出"):
        await run_turn(server, replace(ANTHROPIC, api_key="密钥"), SIMPLE)
    assert server.requests == []


async def test_mid_stream_disconnect_raises_stream_error_after_partial_events() -> None:
    server = Server(Reply(content=sse(*ANTHROPIC_OK[:3]), error=httpx2.ReadError("")))
    received, error = await run_until_error(server, ANTHROPIC)
    assert received == [TextDelta("好")]
    assert str(error) == "API 流式响应中断：连接中断"
    assert error.status_code is None
    assert error.retryable is True
    assert isinstance(error.__cause__, httpx2.ReadError)
    assert len(server.requests) == 1  # 流开始之后的失败不在这一层重试


@pytest.mark.parametrize("api", STREAM_KINDS)
async def test_success_body_that_is_not_a_stream_raises_stream_error(api: str) -> None:
    """有的网关把错误包在 HTTP 200 里：不能当成一轮空回复悄悄放过。"""
    server = Server(error_reply("令牌已过期", 200))
    with pytest.raises(ProtocolStreamError, match="服务器返回的不是流式响应：令牌已过期"):
        await run_turn(server, ENDPOINTS[api], SIMPLE)


async def test_empty_success_body_raises_stream_error() -> None:
    server = Server(Reply())
    with pytest.raises(ProtocolStreamError, match="服务器返回了空响应"):
        await run_turn(server, GEMINI, SIMPLE)


@pytest.mark.parametrize("api", STREAM_KINDS)
async def test_stream_without_terminal_event_still_completes(api: str) -> None:
    """流没等到协议的结束事件就关了：已经收到的内容照样作为一轮回复交出去。"""
    kept = 3 if api == "anthropic" else 1 if api == "gemini" else 2
    body = sse(*OK_STREAMS[api][:kept]).rstrip(b"\n")  # 连收尾的空行也没有
    server = Server(Reply(content=body))
    events = await run_turn(server, ENDPOINTS[api], SIMPLE)
    assert events[0] == TextDelta("好")
    assert final_turn(events).turn == AssistantTurn(content="好")


async def test_done_sentinel_and_unparsable_data_are_tolerated() -> None:
    extra = sse(r_event("output_text.delta", delta="[DONE] 之后的多余事件"))
    body = b": ping\n\ndata: not json\n\n" + sse(*RESPONSES_OK[:2]) + b"data: [DONE]\n\n" + extra
    server = Server(Reply(content=body))
    events = await run_turn(server, RESPONSES, SIMPLE)
    assert events == [TextDelta("好"), TurnComplete(AssistantTurn(content="好"))]


async def test_extra_headers_are_applied_last_and_override_defaults() -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    extra = (("Anthropic-Version", "2026-10-21"), ("X-Trace", "abc"))
    await run_turn(server, replace(ANTHROPIC, headers=extra), SIMPLE)
    headers = server.requests[0].headers
    assert headers.get_list("anthropic-version") == ["2026-10-21"]
    assert headers["x-trace"] == "abc"


async def test_empty_api_key_sends_no_auth_header() -> None:
    server = Server(stream_reply(*RESPONSES_OK))
    await run_turn(server, replace(RESPONSES, api_key=""), SIMPLE)
    assert "authorization" not in server.requests[0].headers


async def test_lone_surrogates_in_history_do_not_break_the_request() -> None:
    """工具输出里孤立的代理字符无法按 UTF-8 编码：替换掉，而不是让请求永远发不出去。"""
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, ANTHROPIC, [user("坏字节 \udcff 在这")])
    assert server.body()["messages"][0]["content"][0]["text"] == "坏字节 ? 在这"


async def test_own_client_is_created_from_endpoint_and_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    created: list[httpx2.AsyncClient] = []

    def fake_new_client(endpoint: Endpoint) -> httpx2.AsyncClient:
        assert endpoint is ANTHROPIC
        created.append(server.client())
        return created[-1]

    monkeypatch.setattr("xsgent.protocols.new_client", fake_new_client)

    assert [event async for event in stream_turn(ANTHROPIC, SIMPLE)] == OK_EVENTS
    assert created[0].is_closed

    # 上层提前关闭生成器（例如用户中断）时同样要关掉客户端
    stream = stream_turn(ANTHROPIC, SIMPLE)
    assert await anext(stream) == TextDelta("好")
    await stream.aclose()
    assert created[1].is_closed


async def test_injected_client_is_left_open() -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    async with server.client() as client:
        async for _ in stream_turn(ANTHROPIC, SIMPLE, client=client):
            pass
        assert not client.is_closed


async def test_new_client_uses_endpoint_timeout_with_capped_connect() -> None:
    client = new_client(replace(ANTHROPIC, timeout=120.0))
    try:
        assert client.timeout.read == 120.0
        assert client.timeout.connect == 30.0
    finally:
        await client.aclose()
    with pytest.raises(ProtocolError, match="代理设置不可用"):
        new_client(replace(ANTHROPIC, proxy="127.0.0.1:7890"))


@pytest.mark.parametrize("api", STREAM_KINDS)
async def test_tool_history_is_sent_as_text_when_request_defines_no_tools(api: str) -> None:
    """请求不带工具定义时，历史里的工具调用写成文本：Anthropic 拒收没有 tools 的工具块。"""
    server = Server(stream_reply(*OK_STREAMS[api]))
    await run_turn(server, ENDPOINTS[api], CONVERSATION)
    body = server.body()
    sent = json.dumps(body, ensure_ascii=False)
    assert "tools" not in body
    for marker in ("tool_use", "tool_result", "functionCall", "functionResponse", "function_call"):
        assert marker not in sent
    calls_text = (
        '我来读一下\n[调用工具 read_file] {"path": "a.txt"}\n[调用工具 read_file] {"path": "b.txt"}'
    )
    results_text = (
        "[工具 read_file 的结果]\nA 的内容\n\n[工具 read_file 的结果]\n错误：b.txt 不存在"
    )
    if api == "anthropic":
        assert body["messages"][1:] == [
            {"role": "assistant", "content": [{"type": "text", "text": calls_text}]},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": results_text},
                    {"type": "text", "text": "总结一下", "cache_control": CACHE},
                ],
            },
        ]
    elif api == "gemini":
        assert body["contents"][1:] == [
            {"role": "model", "parts": [{"text": calls_text}]},
            {"role": "user", "parts": [{"text": results_text}, {"text": "总结一下"}]},
        ]
    else:
        assert body["input"][1:] == [
            {"role": "assistant", "content": [{"type": "output_text", "text": calls_text}]},
            {"role": "user", "content": [{"type": "input_text", "text": results_text}]},
            {"role": "user", "content": [{"type": "input_text", "text": "总结一下"}]},
        ]


# ---------------------------------------------------------------- Anthropic Messages


async def test_anthropic_request_shape() -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, ANTHROPIC, CONVERSATION, TOOLS)

    request = server.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://anthropic.test/v1/messages"
    assert request.headers["x-api-key"] == "sk-ant"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["content-type"] == "application/json"
    assert "authorization" not in request.headers

    read_a = {"type": "tool_use", "id": "call_a", "name": "read_file", "input": {"path": "a.txt"}}
    read_b = {"type": "tool_use", "id": "call_b", "name": "read_file", "input": {"path": "b.txt"}}
    failed = {
        "type": "tool_result",
        "tool_use_id": "call_b",
        "content": "错误：b.txt 不存在",
        "is_error": True,
    }
    assert server.body() == {
        "model": "claude-x",
        "max_tokens": 8192,
        "stream": True,
        "system": [{"type": "text", "text": "你是编码助手", "cache_control": CACHE}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "看看这两个文件"}]},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "我来读一下"}, read_a, read_b],
            },
            {
                # 两条工具结果和紧跟着的用户消息合并成一条，结果排在最前面
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "call_a", "content": "A 的内容"},
                    failed,
                    {"type": "text", "text": "总结一下", "cache_control": CACHE},
                ],
            },
        ],
        "tools": [{"name": "read_file", "description": "读取文件", "input_schema": PATH_SCHEMA}],
    }


async def test_anthropic_uses_configured_max_output_tokens_and_omits_empty_fields() -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, replace(ANTHROPIC, max_output_tokens=64000), SIMPLE)
    body = server.body()
    assert body["max_tokens"] == 64000
    assert "system" not in body
    assert "tools" not in body


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://api.anthropic.com", "https://api.anthropic.com/v1/messages"),
        ("https://api.anthropic.com/v1", "https://api.anthropic.com/v1/messages"),
        ("https://gw.test/claude/v1/", "https://gw.test/claude/v1/messages"),
        ("https://gw.test/claude/", "https://gw.test/claude/v1/messages"),
    ],
)
async def test_anthropic_base_url_with_or_without_v1(base_url: str, expected: str) -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, replace(ANTHROPIC, base_url=base_url), SIMPLE)
    assert server.urls() == [expected]


async def test_anthropic_stream_parsing() -> None:
    start_usage = {
        "input_tokens": 10,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 20,
        "output_tokens": 1,
    }
    stream = [
        {"type": "message_start", "message": {"id": "msg_1", "usage": start_usage}},
        a_start(0, type="thinking", thinking="", signature=""),
        a_delta(0, "thinking_delta", thinking=""),  # 保活用的空增量不产生事件
        a_delta(0, "thinking_delta", thinking="先想一想"),
        a_delta(0, "signature_delta", signature="sig"),
        {"type": "content_block_stop", "index": 0},
        {"type": "ping"},
        a_start(1, type="text", text=""),
        a_delta(1, "text_delta", text="你"),
        a_delta(1, "text_delta", text="好\u2028啊"),
        {"type": "content_block_stop", "index": 1},
        a_start(2, type="tool_use", id="toolu_1", name="read_file", input={}),
        a_delta(2, "input_json_delta", partial_json=""),
        a_delta(2, "input_json_delta", partial_json='{"path": '),
        a_delta(2, "input_json_delta", partial_json='"中文.txt"}'),
        {"type": "content_block_stop", "index": 2},
        a_start(3, type="tool_use", id="toolu_2", name="list_dir", input={}),  # 没有参数增量
        {"type": "content_block_stop", "index": 3},
        {"type": "some_future_event", "payload": 1},
        a_end("tool_use", 42),
        {"type": "message_stop"},
    ]
    server = Server(stream_reply(*stream, chunk=7))  # 切成小块：事件和多字节字符都会跨块
    assert await run_turn(server, ANTHROPIC, SIMPLE) == [
        ReasoningDelta("先想一想"),
        TextDelta("你"),
        TextDelta("好\u2028啊"),
        ToolCallDelta(index=2),
        TurnComplete(
            AssistantTurn(
                content="你好\u2028啊",
                tool_calls=[
                    ToolCall("toolu_1", "read_file", '{"path": "中文.txt"}'),
                    ToolCall("toolu_2", "list_dir", "{}"),
                ],
                reasoning="先想一想",
            ),
            # 输入 = 10 + 命中缓存 100 + 写入缓存 20
            usage=TokenUsage(
                prompt_tokens=130, completion_tokens=42, total_tokens=172, cached_tokens=100,
                cache_reported=True, cache_write_tokens=20,
            ),
            finish_reason="tool_calls",
        ),
    ]


async def test_anthropic_synthesizes_result_for_unanswered_tool_call() -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, ANTHROPIC, MISSING_RESULT, TOOLS)
    messages = server.body()["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert [block["type"] for block in messages[1]["content"]] == ["tool_use", "tool_use"]
    assert messages[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "call_a", "content": "A 的内容"},
        {"type": "tool_result", "tool_use_id": "call_b", "content": "（没有记录到结果）"},
        {"type": "text", "text": "继续", "cache_control": CACHE},
    ]


async def test_anthropic_orphan_tool_messages_become_user_text() -> None:
    history = [
        user("开始"),
        tool("call_lost", "没人认领的结果"),
        assistant("", call("call_a")),
        tool("call_other", "对不上号的结果"),
        tool("call_a", ""),
    ]
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, ANTHROPIC, history, TOOLS)
    messages = server.body()["messages"]
    assert messages[0]["content"] == [
        {"type": "text", "text": "开始"},
        {"type": "text", "text": "没人认领的结果"},
    ]
    assert messages[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "call_a"},  # 空结果不带 content
        {"type": "text", "text": "对不上号的结果", "cache_control": CACHE},
    ]


async def test_anthropic_sanitizes_tool_ids_and_keeps_them_unique() -> None:
    history = [
        user("开始"),
        assistant(None, call("call:1/a"), call("call_0", arguments="不是 JSON")),
        tool("call_0", "第二个"),
        tool("call:1/a", "第一个"),
        # 别的服务商给不带 id 的调用补的 call_0，在下一轮又出现了一次
        assistant(None, call("call_0", arguments="[1]")),
        tool("call_0", "第三个"),
    ]
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, ANTHROPIC, history, TOOLS)
    blocks = [block for message in server.body()["messages"] for block in message["content"]]
    uses = [block for block in blocks if block["type"] == "tool_use"]
    results = [block for block in blocks if block["type"] == "tool_result"]
    # 参数不是 JSON 对象时发空对象
    assert [(use["id"], use["input"]) for use in uses] == [
        ("call_1_a", {}),
        ("call_0", {}),
        ("call_0_2", {}),
    ]
    assert [(result["tool_use_id"], result["content"]) for result in results] == [
        ("call_1_a", "第一个"),
        ("call_0", "第二个"),
        ("call_0_2", "第三个"),
    ]


async def test_anthropic_wraps_later_system_messages_and_fixes_conversation_edges() -> None:
    history = [
        system("第一段"),
        system("第二段"),
        assistant("上次说到这里"),
        system("注意时间"),
        user(None),
        {"role": "narrator", "content": "不认识的角色"},
        assistant("   "),
        assistant("先这样"),
    ]
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, ANTHROPIC, history)
    body = server.body()
    reminder = "<system-reminder>\n注意时间\n</system-reminder>"
    assert body["system"] == [{"type": "text", "text": "第一段\n\n第二段", "cache_control": CACHE}]
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "（继续）"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "上次说到这里"}]},
        {"role": "user", "content": [{"type": "text", "text": reminder}]},
        {"role": "assistant", "content": [{"type": "text", "text": "先这样"}]},
        {"role": "user", "content": [{"type": "text", "text": "（继续）", "cache_control": CACHE}]},
    ]


async def test_anthropic_system_only_request_still_has_a_user_message() -> None:
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, ANTHROPIC, [system("只有提示词")])
    assert server.body()["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "（继续）", "cache_control": CACHE}]}
    ]


async def test_anthropic_converts_images() -> None:
    parts = [
        {"type": "text", "text": "这两张图"},
        image("data:image/png;base64,AAAA\nBBBB"),
        image("https://img.test/cat.jpg"),
    ]
    server = Server(stream_reply(*ANTHROPIC_OK))
    await run_turn(server, ANTHROPIC, [user(parts)])
    inline = {"type": "base64", "media_type": "image/png", "data": "AAAABBBB"}
    linked = {"type": "url", "url": "https://img.test/cat.jpg"}
    assert server.body()["messages"][0]["content"] == [
        {"type": "text", "text": "这两张图"},
        {"type": "image", "source": inline},
        {"type": "image", "source": linked, "cache_control": CACHE},
    ]


@pytest.mark.parametrize(
    ("error_type", "status", "retryable"),
    [
        ("overloaded_error", 529, True),
        ("api_error", 500, True),
        ("rate_limit_error", 429, True),
        ("invalid_request_error", 400, False),
        ("mystery_error", None, False),
    ],
)
async def test_anthropic_error_event_raises_stream_error(
    error_type: str, status: int | None, retryable: bool
) -> None:
    failure = {"type": "error", "error": {"type": error_type, "message": "Overloaded"}}
    server = Server(stream_reply(*ANTHROPIC_OK[:3], failure))
    received, error = await run_until_error(server, ANTHROPIC)
    assert received == [TextDelta("好")]
    assert str(error) == f"API 流式响应出错：{error_type}：Overloaded"
    assert error.status_code == status
    assert error.retryable is retryable
    assert len(server.requests) == 1


async def test_anthropic_refusal_raises_instead_of_returning_partial_turn() -> None:
    refused = a_end("refusal", 2, stop_details={"type": "refusal", "category": "cyber"})
    server = Server(stream_reply(*ANTHROPIC_OK[:4], refused, {"type": "message_stop"}))
    received, error = await run_until_error(server, ANTHROPIC)
    assert received == [TextDelta("好")]
    assert str(error) == "模型拒绝了这次请求（stop_reason: refusal）：cyber"
    assert error.retryable is False


async def test_anthropic_tool_input_given_whole_in_block_start() -> None:
    """有的兼容网关不发 input_json_delta，直接把完整参数放在 content_block_start 里。"""
    whole = a_start(0, type="tool_use", id="toolu_1", name="read_file", input={"path": "a.txt"})
    server = Server(stream_reply(whole, {"type": "message_stop"}))
    events = await run_turn(server, ANTHROPIC, SIMPLE)
    expected = ToolCall("toolu_1", "read_file", '{"path": "a.txt"}')
    assert events == [
        ToolCallDelta(index=0),
        TurnComplete(AssistantTurn(content="", tool_calls=[expected])),
    ]


# ---------------------------------------------------------------- Gemini API


async def test_gemini_request_shape() -> None:
    server = Server(stream_reply(*GEMINI_OK))
    await run_turn(server, GEMINI, CONVERSATION, TOOLS)

    request = server.requests[0]
    assert request.method == "POST"
    assert str(request.url) == (
        "https://gemini.test/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
    )
    assert request.headers["x-goog-api-key"] == "g-key"
    assert "authorization" not in request.headers

    def response(result: str) -> dict[str, Any]:
        return {"functionResponse": {"name": "read_file", "response": {"result": result}}}

    declaration = {
        "name": "read_file",
        "description": "读取文件",
        "parametersJsonSchema": PATH_SCHEMA,
    }
    assert server.body() == {
        "systemInstruction": {"parts": [{"text": "你是编码助手"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "看看这两个文件"}]},
            {
                "role": "model",
                "parts": [
                    {"text": "我来读一下"},
                    g_call("read_file", {"path": "a.txt"}),
                    g_call("read_file", {"path": "b.txt"}),
                ],
            },
            {
                "role": "user",
                "parts": [
                    response("A 的内容"),
                    response("错误：b.txt 不存在"),
                    {"text": "总结一下"},
                ],
            },
        ],
        "tools": [{"functionDeclarations": [declaration]}],
    }


@pytest.mark.parametrize(
    ("base_url", "model", "expected"),
    [
        ("https://gw.test", "gemini-2.5-pro", "https://gw.test/v1beta/models/gemini-2.5-pro"),
        ("https://gw.test/v1beta/", "models/gemini-x", "https://gw.test/v1beta/models/gemini-x"),
        ("https://gw.test/google/v1", "g", "https://gw.test/google/v1/models/g"),
        ("https://gw.test/v1alpha", "g", "https://gw.test/v1alpha/models/g"),
        ("https://gw.test/v1x-proxy", "g", "https://gw.test/v1x-proxy/v1beta/models/g"),
    ],
)
async def test_gemini_base_url_gets_version_segment_when_missing(
    base_url: str, model: str, expected: str
) -> None:
    server = Server(stream_reply(*GEMINI_OK))
    await run_turn(server, replace(GEMINI, base_url=base_url, model=model), SIMPLE)
    assert server.urls() == [f"{expected}:streamGenerateContent?alt=sse"]


# 思考、正文，再加两个并行的函数调用（模型只给第一个带思考签名）
GEMINI_TOOL_STREAM: list[dict[str, Any]] = [
    g_chunk({"text": "先想一想", "thought": True}),
    g_chunk({"text": "你"}, usageMetadata={"promptTokenCount": 100, "totalTokenCount": 100}),
    g_chunk({"text": "好"}, {"text": ""}),
    g_chunk(
        g_call("read_file", {"path": "中文.txt"}, thoughtSignature="sig-1"),
        g_call("list_dir"),
        finish="STOP",
        usageMetadata={
            "promptTokenCount": 100,
            "candidatesTokenCount": 20,
            "thoughtsTokenCount": 7,
            "cachedContentTokenCount": 60,
            "totalTokenCount": 127,
        },
    ),
]


async def test_gemini_stream_parsing() -> None:
    server = Server(stream_reply(*GEMINI_TOOL_STREAM, chunk=11))
    events = await run_turn(server, GEMINI, SIMPLE)
    assert events[:-1] == [
        ReasoningDelta("先想一想"),
        TextDelta("你"),
        TextDelta("好"),
        ToolCallDelta(index=0),
    ]
    complete = final_turn(events)
    assert complete.turn.content == "你好"
    assert complete.turn.reasoning == "先想一想"
    first, second = complete.turn.tool_calls
    assert (first.name, first.arguments) == ("read_file", '{"path":"中文.txt"}')
    assert (second.name, second.arguments) == ("list_dir", "{}")
    assert re.fullmatch(r"call_[0-9a-f]{12}", first.id)
    assert re.fullmatch(r"call_[0-9a-f]{12}", second.id)
    assert first.id != second.id
    # 输出 = 回复 20 + 思考 7
    assert complete.usage == TokenUsage(
        prompt_tokens=100,
        completion_tokens=27,
        total_tokens=127,
        cached_tokens=60,
        reasoning_tokens=7,
        cache_reported=True,
    )


async def test_gemini_keeps_server_call_ids_and_sums_usage_without_total() -> None:
    usage = {"promptTokenCount": 9, "candidatesTokenCount": 4, "thoughtsTokenCount": 2}
    same_id = {"functionCall": {"id": "fc-1", "name": "read_file", "args": {}}}
    server = Server(stream_reply(g_chunk(same_id, same_id, usageMetadata=usage)))
    complete = final_turn(await run_turn(server, GEMINI, SIMPLE))
    first, second = complete.turn.tool_calls
    assert first.id == "fc-1"
    assert second.id != "fc-1"  # 同一轮里重复的 id 会让结果对不上号，换一个新的
    assert complete.usage == TokenUsage(
        prompt_tokens=9, completion_tokens=6, total_tokens=15, reasoning_tokens=2
    )


async def test_gemini_synthesizes_missing_result_and_orders_responses_like_calls() -> None:
    history = [
        user("开始"),
        assistant(
            None,
            call("call_a", "read_file", '{"path": "a.txt"}'),
            call("call_b", "list_dir", "不是 JSON"),
            call("call_c", "grep", '{"pattern": "x"}'),
        ),
        # 结果的顺序和调用不一致，中间那个调用没有结果
        tool("call_c", "C 的结果"),
        tool("call_zzz", "对不上号的结果"),
        tool("call_a", "A 的结果"),
    ]
    server = Server(stream_reply(*GEMINI_OK))
    await run_turn(server, GEMINI, history, TOOLS)
    contents = server.body()["contents"]

    def response(name: str, result: str) -> dict[str, Any]:
        return {"functionResponse": {"name": name, "response": {"result": result}}}

    assert contents[1] == {
        "role": "model",
        "parts": [
            g_call("read_file", {"path": "a.txt"}),
            g_call("list_dir", {}),
            g_call("grep", {"pattern": "x"}),
        ],
    }
    assert contents[2] == {
        "role": "user",
        "parts": [
            response("read_file", "A 的结果"),
            response("list_dir", "（没有记录到结果）"),
            response("grep", "C 的结果"),
            {"text": "对不上号的结果"},
        ],
    }
    assert '"id"' not in json.dumps(contents)


async def test_gemini_thought_signature_round_trips_through_state() -> None:
    state: dict[str, Any] = {}
    server = Server(stream_reply(*GEMINI_TOOL_STREAM), stream_reply(*GEMINI_OK))
    endpoint = replace(GEMINI, model="gemini-3-pro-preview")
    history = [user("看看文件")]

    complete = final_turn(await run_turn(server, endpoint, history, TOOLS, state=state))
    first, second = complete.turn.tool_calls
    assert state == {STATE_SIGNATURES: {first.id: "sig-1"}}

    # 像 agent 循环那样把这一轮和工具结果追加进历史，再请求下一轮
    replayed = [call(item.id, item.name, item.arguments) for item in (first, second)]
    history.append(assistant(complete.turn.content, *replayed))
    history.append(tool(first.id, "文件内容"))
    history.append(tool(second.id, "目录内容"))
    await run_turn(server, endpoint, history, TOOLS, state=state)

    assert server.body()["contents"][1]["parts"] == [
        {"text": "你好"},
        g_call("read_file", {"path": "中文.txt"}, thoughtSignature="sig-1"),
        # 并行调用里模型只给第一个签名：其余的原样不带，也不补占位值
        g_call("list_dir", {}),
    ]


def signatures_sent(body: dict[str, Any]) -> list[str | None]:
    """请求体里每个 functionCall 带的 thoughtSignature（没有则为 None）。"""
    return [
        part.get("thoughtSignature")
        for content in body["contents"]
        for part in content["parts"]
        if "functionCall" in part
    ]


async def test_gemini_3_gets_placeholder_signature_for_current_turn_only() -> None:
    """签名丢了（新的 LLM 实例、换过模型）时，Gemini 3 要用占位值跳过当前回合的校验。"""
    history = [
        user("第一个问题"),
        assistant(None, call("old_1")),
        tool("old_1", "旧结果"),
        assistant("答完了"),
        user("第二个问题"),
        assistant(None, call("new_1"), call("new_2")),
        tool("new_1", "结果一"),
        tool("new_2", "结果二"),
        assistant(None, call("new_3")),
        tool("new_3", "结果三"),
        # 工具结果后面插进来的提醒会并入同一条内容，不算新回合的开始
        system("注意时间"),
    ]
    server = Server(stream_reply(*GEMINI_OK))

    await run_turn(server, replace(GEMINI, model="models/Gemini-3-Flash"), history, TOOLS)
    assert signatures_sent(server.body()) == [None, SKIP_SIGNATURE, None, SKIP_SIGNATURE]

    # 已经存下真实签名的调用不动
    state = {STATE_SIGNATURES: {"new_1": "real-sig"}}
    await run_turn(server, replace(GEMINI, model="gemini-3-pro"), history, TOOLS, state=state)
    assert signatures_sent(server.body()) == [None, "real-sig", None, SKIP_SIGNATURE]

    # 老一代模型不校验，也就不补
    await run_turn(server, GEMINI, history, TOOLS)
    assert signatures_sent(server.body()) == [None, None, None, None]


async def test_gemini_generation_config_only_when_needed() -> None:
    server = Server(stream_reply(*GEMINI_OK))
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    as_schema = {
        "type": "json_schema",
        "json_schema": {"name": "t", "strict": True, "schema": schema},
    }

    await run_turn(server, GEMINI, SIMPLE)
    assert "generationConfig" not in server.body()

    limited = replace(GEMINI, max_output_tokens=2048)
    await run_turn(server, limited, SIMPLE, response_format=as_schema)
    assert server.body()["generationConfig"] == {
        "maxOutputTokens": 2048,
        "responseMimeType": "application/json",
        "responseJsonSchema": schema,
    }

    await run_turn(server, GEMINI, SIMPLE, response_format={"type": "json_object"})
    assert server.body()["generationConfig"] == {"responseMimeType": "application/json"}


async def test_gemini_converts_images_and_fixes_conversation_edges() -> None:
    history = [
        assistant("上次说到这里"),
        user([image("data:image/jpeg;base64,QUJD"), image("https://img.test/cat.jpg")]),
        system("注意时间"),
        assistant("先这样"),
    ]
    server = Server(stream_reply(*GEMINI_OK))
    await run_turn(server, GEMINI, history)
    body = server.body()
    assert "systemInstruction" not in body
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "（继续）"}]},
        {"role": "model", "parts": [{"text": "上次说到这里"}]},
        {
            "role": "user",
            "parts": [
                {"inlineData": {"mimeType": "image/jpeg", "data": "QUJD"}},
                {"text": "[图片：https://img.test/cat.jpg]"},
                {"text": "<system-reminder>\n注意时间\n</system-reminder>"},
            ],
        },
        {"role": "model", "parts": [{"text": "先这样"}]},
        {"role": "user", "parts": [{"text": "（继续）"}]},
    ]


async def test_gemini_block_reason_raises_stream_error() -> None:
    server = Server(stream_reply({"promptFeedback": {"blockReason": "SAFETY"}}))
    received, error = await run_until_error(server, GEMINI)
    assert received == []
    assert str(error) == "请求被拦截：SAFETY"
    assert error.status_code is None
    assert len(server.requests) == 1


async def test_gemini_error_object_in_stream_raises_stream_error() -> None:
    failure = {
        "error": {"code": 503, "message": "The model is overloaded.", "status": "UNAVAILABLE"}
    }
    server = Server(stream_reply(GEMINI_TOOL_STREAM[1], failure))
    received, error = await run_until_error(server, GEMINI)
    assert received == [TextDelta("你")]
    assert str(error) == "API 流式响应出错：The model is overloaded."
    assert error.status_code == 503
    assert error.retryable is True


async def test_gemini_blocked_candidate_without_content_raises_stream_error() -> None:
    server = Server(stream_reply({"candidates": [{"finishReason": "SAFETY", "index": 0}]}))
    _, error = await run_until_error(server, GEMINI)
    assert str(error) == "模型没有返回内容（finishReason: SAFETY）"


async def test_gemini_empty_reply_at_token_limit_is_not_an_error() -> None:
    """思考把输出额度用完时回复是空的：这仍是一轮正常的回复，连通性测试不该因此报错。"""
    usage = {"promptTokenCount": 4, "thoughtsTokenCount": 16, "totalTokenCount": 20}
    server = Server(stream_reply(g_chunk(finish="MAX_TOKENS", usageMetadata=usage)))
    expected = TokenUsage(
        prompt_tokens=4, completion_tokens=16, total_tokens=20, reasoning_tokens=16
    )
    events = await run_turn(server, GEMINI, SIMPLE)
    assert events == [
        TurnComplete(AssistantTurn(content=""), usage=expected, finish_reason="length")
    ]


# ---------------------------------------------------------------- OpenAI Responses


async def test_responses_request_shape() -> None:
    server = Server(stream_reply(*RESPONSES_OK))
    await run_turn(server, RESPONSES, CONVERSATION, TOOLS)

    request = server.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://openai.test/v1/responses"
    assert request.headers["authorization"] == "Bearer sk-resp"

    def function_call(call_id: str, arguments: str) -> dict[str, Any]:
        # 只带 call_id，不带 id
        return {
            "type": "function_call",
            "call_id": call_id,
            "name": "read_file",
            "arguments": arguments,
        }

    declaration = {
        "type": "function",
        "name": "read_file",
        "description": "读取文件",
        "parameters": PATH_SCHEMA,
        "strict": False,
    }
    assert server.body() == {
        "model": "gpt-x",
        "stream": True,
        "store": False,
        "instructions": "你是编码助手",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "看看这两个文件"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "我来读一下"}]},
            function_call("call_a", '{"path": "a.txt"}'),
            function_call("call_b", '{"path": "b.txt"}'),
            {"type": "function_call_output", "call_id": "call_a", "output": "A 的内容"},
            {"type": "function_call_output", "call_id": "call_b", "output": "错误：b.txt 不存在"},
            {"role": "user", "content": [{"type": "input_text", "text": "总结一下"}]},
        ],
        "tools": [declaration],
    }


async def test_responses_optional_fields_images_and_later_system_messages() -> None:
    history = [
        system("第一段"),
        {"role": "developer", "content": "第二段"},
        user([{"type": "text", "text": "看图"}, image("data:image/png;base64,AAAA")]),
        system("注意时间"),
    ]
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    as_schema = {
        "type": "json_schema",
        "json_schema": {"name": "title", "strict": True, "schema": schema},
    }
    server = Server(stream_reply(*RESPONSES_OK))
    limited = replace(RESPONSES, max_output_tokens=4096)
    await run_turn(server, limited, history, response_format=as_schema)
    body = server.body()
    assert body["instructions"] == "第一段\n\n第二段"
    assert body["max_output_tokens"] == 4096
    assert body["text"] == {
        "format": {"type": "json_schema", "name": "title", "schema": schema, "strict": True}
    }
    assert "tools" not in body
    assert body["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "看图"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
        },
        {"role": "system", "content": [{"type": "input_text", "text": "注意时间"}]},
    ]

    await run_turn(
        server, RESPONSES, [system("只有提示词")], response_format={"type": "json_object"}
    )
    body = server.body()
    assert body["text"] == {"format": {"type": "json_object"}}
    assert "max_output_tokens" not in body
    assert body["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "（继续）"}]}
    ]


async def test_responses_synthesizes_output_for_unanswered_call_and_demotes_orphans() -> None:
    history = [*MISSING_RESULT[:3], tool("call_zzz", "对不上号的结果"), MISSING_RESULT[3]]
    server = Server(stream_reply(*RESPONSES_OK))
    await run_turn(server, RESPONSES, history, TOOLS)
    items = server.body()["input"]
    assert [item.get("type", item.get("role")) for item in items] == [
        "user",
        "function_call",
        "function_call",
        "function_call_output",
        "function_call_output",
        "user",
        "user",
    ]
    assert items[3:] == [
        {"type": "function_call_output", "call_id": "call_a", "output": "A 的内容"},
        {"type": "function_call_output", "call_id": "call_b", "output": "（没有记录到结果）"},
        {"role": "user", "content": [{"type": "input_text", "text": "对不上号的结果"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "继续"}]},
    ]


async def test_responses_stream_parsing() -> None:
    usage = {
        "input_tokens": 100,
        "input_tokens_details": {"cached_tokens": 60},
        "output_tokens": 30,
        "output_tokens_details": {"reasoning_tokens": 12},
        "total_tokens": 130,
    }
    reasoning = {"type": "reasoning", "id": "rs_1"}
    stream = [
        r_event("created", response={"id": "resp_1", "status": "in_progress"}),
        r_event("output_item.added", output_index=0, item=reasoning),
        r_event("reasoning_summary_part.added", output_index=0, summary_index=0),
        r_event("reasoning_summary_text.delta", output_index=0, delta="先想"),
        r_event("reasoning_summary_part.added", output_index=0, summary_index=1),
        r_event("reasoning_summary_text.delta", output_index=0, delta="再做"),
        r_event("output_item.done", output_index=0, item=reasoning),
        r_event("output_item.added", output_index=1, item={"type": "message", "id": "msg_1"}),
        r_event("output_text.delta", output_index=1, delta="你"),
        r_event("output_text.delta", output_index=1, delta="好"),
        r_event("output_text.done", output_index=1, text="你好"),
        # 两个函数调用的事件交错到达，下标大的先开始
        r_event("output_item.added", output_index=3, item=r_call("call_2", "list_dir", "")),
        r_event("output_item.added", output_index=2, item=r_call("call_1", "read_file", "")),
        r_event("function_call_arguments.delta", output_index=2, delta='{"path":'),
        r_event("function_call_arguments.delta", output_index=3, delta="{"),
        r_event("function_call_arguments.delta", output_index=2, delta='"中文.txt"}'),
        r_event("function_call_arguments.delta", output_index=3, delta="}"),
        r_event("function_call_arguments.done", output_index=2, arguments='{"path":"中文.txt"}'),
        # 第一个调用没有 output_item.done：用累积的增量；第二个有：以它给的完整参数为准
        r_event(
            "output_item.done", output_index=3, item=r_call("call_2", "list_dir", '{"path": "."}')
        ),
        r_event("completed", response={"id": "resp_1", "status": "completed", "usage": usage}),
        r_event("output_text.delta", output_index=1, delta="结束之后的多余事件"),
    ]
    server = Server(stream_reply(*stream, chunk=13))
    assert await run_turn(server, RESPONSES, SIMPLE) == [
        ReasoningDelta("先想"),
        ReasoningDelta("\n\n"),
        ReasoningDelta("再做"),
        TextDelta("你"),
        TextDelta("好"),
        ToolCallDelta(index=3),
        TurnComplete(
            AssistantTurn(
                content="你好",
                tool_calls=[
                    ToolCall("call_1", "read_file", '{"path":"中文.txt"}'),
                    ToolCall("call_2", "list_dir", '{"path": "."}'),
                ],
                reasoning="先想\n\n再做",
            ),
            usage=TokenUsage(
                prompt_tokens=100,
                completion_tokens=30,
                total_tokens=130,
                cached_tokens=60,
                reasoning_tokens=12,
                cache_reported=True,
            ),
            finish_reason="tool_calls",
        ),
    ]


async def test_responses_falls_back_to_completed_output_when_no_deltas_arrived() -> None:
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "你"}, {"type": "output_text", "text": "好"}],
    }
    response = {
        "status": "completed",
        "output": [
            {"type": "reasoning", "id": "rs_1", "summary": []},
            message,
            r_call("call_1", "read_file", '{"path":"a.txt"}'),
        ],
        "usage": {"input_tokens": 7, "output_tokens": 3},
    }
    server = Server(stream_reply(r_event("completed", response=response)))
    expected = ToolCall("call_1", "read_file", '{"path":"a.txt"}')
    assert await run_turn(server, RESPONSES, SIMPLE) == [
        TextDelta("你好"),  # 上层靠增量事件显示正文，补一个
        TurnComplete(
            AssistantTurn(content="你好", tool_calls=[expected]),
            usage=TokenUsage(prompt_tokens=7, completion_tokens=3, total_tokens=10),
            finish_reason="tool_calls",
        ),
    ]


@pytest.mark.parametrize(
    ("event", "message", "status"),
    [
        (
            r_event("failed", response={"error": {"code": "server_error", "message": "炸了"}}),
            "API 流式响应出错：炸了",
            500,
        ),
        (
            r_event("incomplete", response={"incomplete_details": {"reason": "content_filter"}}),
            "回复没有完成：content_filter",
            None,
        ),
        (
            {"type": "error", "code": "rate_limit_exceeded", "message": "慢一点", "param": None},
            "API 流式响应出错：慢一点",
            429,
        ),
        (
            {"type": "error", "error": {"type": "invalid_request_error", "message": "参数不对"}},
            "API 流式响应出错：参数不对",
            None,
        ),
    ],
)
async def test_responses_failure_events_raise_stream_error(
    event: dict[str, Any], message: str, status: int | None
) -> None:
    server = Server(stream_reply(*RESPONSES_OK[:2], event))
    received, error = await run_until_error(server, RESPONSES)
    assert received == [TextDelta("好")]
    assert str(error) == message
    assert error.status_code == status
    assert len(server.requests) == 1


async def test_responses_refusal_text_is_shown_as_reply() -> None:
    stream = [
        r_event("refusal.delta", output_index=0, delta="我不能"),
        r_event("refusal.delta", output_index=0, delta="帮这个忙"),
        r_event("completed", response={"status": "completed"}),
    ]
    server = Server(stream_reply(*stream))
    assert await run_turn(server, RESPONSES, SIMPLE) == [
        TextDelta("我不能"),
        TextDelta("帮这个忙"),
        TurnComplete(AssistantTurn(content="我不能帮这个忙"), finish_reason="stop"),
    ]


# ---------------------------------------------------------------- 模型列表


async def models_from(server: Server, endpoint: Endpoint) -> list[str]:
    async with server.client() as client:
        return await list_models(endpoint, client=client)


@pytest.mark.parametrize("api", ["openai-chat", "openai-responses"])
@pytest.mark.parametrize(
    "payload",
    [
        {
            "object": "list",
            "data": [{"id": "gpt-b"}, {"id": "GPT-a"}, {"id": "gpt-b"}, {"id": " "}],
        },
        [{"id": "gpt-b"}, "GPT-a"],
        {"models": [{"name": "gpt-b"}, {"id": "GPT-a", "name": "ignored"}]},
    ],
)
async def test_openai_model_list_accepts_common_shapes(api: str, payload: Any) -> None:
    server = Server(json_reply(payload))
    assert await models_from(server, ENDPOINTS[api]) == ["GPT-a", "gpt-b"]
    request = server.requests[0]
    assert request.method == "GET"
    assert str(request.url) == "https://openai.test/v1/models"
    assert request.headers["authorization"] == f"Bearer {ENDPOINTS[api].api_key}"
    assert "content-type" not in request.headers


async def test_anthropic_model_list_follows_pagination() -> None:
    first = {
        "data": [{"id": "claude-b"}, {"id": "claude-c"}],
        "has_more": True,
        "last_id": "claude-c",
    }
    second = {"data": [{"id": "claude-a"}], "has_more": True}  # 没给 last_id：用最后一项的 id
    third = {"data": [{"id": "Claude-d"}], "has_more": False, "last_id": "Claude-d"}
    server = Server(json_reply(first), json_reply(second), json_reply(third))
    assert await models_from(server, ANTHROPIC) == ["claude-a", "claude-b", "claude-c", "Claude-d"]
    assert server.urls() == [
        "https://anthropic.test/v1/models?limit=1000",
        "https://anthropic.test/v1/models?limit=1000&after_id=claude-c",
        "https://anthropic.test/v1/models?limit=1000&after_id=claude-a",
    ]
    for request in server.requests:
        assert request.headers["x-api-key"] == "sk-ant"
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert "authorization" not in request.headers


async def test_anthropic_model_list_stops_when_cursor_repeats() -> None:
    page = {"data": [{"id": "claude-a"}], "has_more": True, "last_id": "claude-a"}
    server = Server(json_reply(page))
    assert await models_from(server, ANTHROPIC) == ["claude-a"]
    assert len(server.requests) == 2


async def test_gemini_model_list_filters_and_follows_pagination() -> None:
    def model(name: str, *methods: str) -> dict[str, Any]:
        return {"name": f"models/{name}", "supportedGenerationMethods": list(methods)}

    first = {
        "models": [
            model("gemini-2.5-pro", "generateContent", "countTokens"),
            model("text-embedding-004", "embedContent"),
            {"name": "models/gemini-custom"},  # 没有这个字段的条目照样保留
        ],
        "nextPageToken": "page 2",
    }
    second = {"models": [model("gemini-2.5-flash", "generateContent")]}
    server = Server(json_reply(first), json_reply(second))
    assert await models_from(server, GEMINI) == [
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-custom",
    ]
    assert [(request.url.path, dict(request.url.params)) for request in server.requests] == [
        ("/v1beta/models", {"pageSize": "1000"}),
        ("/v1beta/models", {"pageSize": "1000", "pageToken": "page 2"}),
    ]
    assert all(request.headers["x-goog-api-key"] == "g-key" for request in server.requests)


@pytest.mark.parametrize("api", API_KINDS)
async def test_model_list_404_raises_protocol_error(api: str, sleeps: list[float]) -> None:
    server = Server(error_reply("no models here", 404))
    with pytest.raises(ProtocolError) as caught:
        await models_from(server, ENDPOINTS[api])
    assert caught.value.status_code == 404
    assert str(caught.value) == "API 请求失败（HTTP 404）：no models here"
    assert len(server.requests) == 1
    assert sleeps == []


async def test_model_list_retries_server_errors(sleeps: list[float]) -> None:
    server = Server(Reply(status=503), json_reply({"data": [{"id": "gpt-a"}]}))
    assert await models_from(server, ENDPOINTS["openai-chat"]) == ["gpt-a"]
    assert sleeps == [0.5]


async def test_model_list_is_capped_at_500_keeping_api_order() -> None:
    payload = {"data": [{"id": f"model-{index:04d}"} for index in range(999, -1, -1)]}
    server = Server(json_reply(payload))
    models = await models_from(server, ENDPOINTS["openai-chat"])
    # 按接口返回的顺序取前 500 个（聚合网关通常把新模型排在前面），然后再排序
    assert len(models) == 500
    assert (models[0], models[-1]) == ("model-0500", "model-0999")


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (error_reply("令牌已过期", 200), "模型列表接口返回了无法识别的内容：令牌已过期"),
        (Reply(content=b"<html><title>Welcome</title></html>"), "接口返回的不是 JSON：Welcome"),
    ],
)
async def test_model_list_rejects_unrecognized_success_bodies(reply: Reply, message: str) -> None:
    server = Server(reply)
    for api in API_KINDS:
        with pytest.raises(ProtocolError, match=message):
            await models_from(server, ENDPOINTS[api])


async def test_model_list_creates_and_closes_its_own_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = Server(json_reply({"data": [{"id": "gpt-a"}]}))
    created: list[httpx2.AsyncClient] = []

    def fake_new_client(endpoint: Endpoint) -> httpx2.AsyncClient:
        created.append(server.client())
        return created[-1]

    monkeypatch.setattr("xsgent.protocols.models.new_client", fake_new_client)
    assert await list_models(ENDPOINTS["openai-chat"]) == ["gpt-a"]
    assert created[0].is_closed


async def test_model_list_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError, match="不支持的接口类型"):
        await list_models(Endpoint("cohere", "https://x.test", "k"))


async def test_list_model_info_extracts_context_window_across_protocols() -> None:
    """OpenAI 兼容网关与 Gemini 接口都能提取模型的上下文窗口与输出上限。"""
    from xsgent.protocols import list_model_info

    oai_server = Server(
        json_reply(
            {
                "data": [
                    {
                        "id": "group/swam",
                        "max_input_tokens": 1_000_000,
                        "max_output_tokens": 384_000,
                        "reasoning_levels": ["high"],
                    },
                    {
                        "id": "codex/gpt-6.3-astra",
                        "context_window": 272_000,
                        "max_context_window": 872_000,
                        "max_output_tokens": 128_000,
                    },
                ]
            }
        )
    )
    async with oai_server.client() as client:
        oai_infos = await list_model_info(ENDPOINTS["openai-chat"], client=client)
    by_id = {info.id: info for info in oai_infos}
    assert by_id["group/swam"].context_window == 1_000_000
    assert by_id["group/swam"].max_output_tokens == 384_000
    assert by_id["group/swam"].reasoning_levels == ("high",)
    assert by_id["codex/gpt-6.3-astra"].context_window == 272_000

    gem_server = Server(
        json_reply(
            {
                "models": [
                    {
                        "name": "models/gemini-2.5-pro",
                        "supportedGenerationMethods": ["generateContent"],
                        "inputTokenLimit": 1_048_576,
                        "outputTokenLimit": 65_536,
                    }
                ]
            }
        )
    )
    async with gem_server.client() as client:
        gem_infos = await list_model_info(GEMINI, client=client)
    assert len(gem_infos) == 1
    assert gem_infos[0].id == "gemini-2.5-pro"
    assert gem_infos[0].context_window == 1_048_576
    assert gem_infos[0].max_output_tokens == 65_536
