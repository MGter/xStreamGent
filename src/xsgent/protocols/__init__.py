"""模型接口协议适配：让 LLM 客户端能和 OpenAI Chat Completions 以外的接口对话。

- ``stream_turn``：OpenAI Responses、Anthropic Messages、Gemini API 的流式对话。输入是
  Chat Completions 形状的会话（xsgent 的会话就按这个形状保存），输出是 xsgent.llm 里的
  事件，和 ``LLM.stream_turn`` 一致。
- ``list_models``：四种接口各自的模型列表。
- ``describe_endpoint_url``：对话请求实际访问的 URL，给设置页展示。

直接用 httpx2 发 HTTP 请求，不依赖各家的 SDK。导入本包不会导入 httpx2 和 xsgent.llm
（都推迟到真正发请求时），所以 llm.py 可以在模块顶部引用这里的名字。
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from xsgent.protocols import anthropic, gemini, openai_responses
from xsgent.protocols._base import (
    API_KINDS,
    API_LABELS,
    DEFAULT_BASE_URLS,
    REASONING_EFFORTS,
    Endpoint,
    ProtocolError,
    ProtocolStreamError,
    chat_url,
    describe_endpoint_url,
    request_headers,
)
from xsgent.protocols._http import (
    ERROR_BODY_LIMIT,
    SSEDecoder,
    SSEEvent,
    describe_transport_error,
    error_message,
    new_client,
    send,
)
from xsgent.protocols.models import ModelInfo, extract_model_info, list_model_info, list_models

if TYPE_CHECKING:
    import httpx2

    from xsgent.llm import StreamEvent, TurnComplete

_log = logging.getLogger(__name__)

__all__ = [
    "API_KINDS",
    "API_LABELS",
    "DEFAULT_BASE_URLS",
    "REASONING_EFFORTS",
    "Endpoint",
    "ModelInfo",
    "ProtocolError",
    "ProtocolStreamError",
    "describe_endpoint_url",
    "extract_model_info",
    "list_model_info",
    "list_models",
    "stream_turn",
]


class _Parser(Protocol):
    """各协议流式解析器的共同接口。"""

    done: bool  # 已经收到协议自己的结束事件，不必再读流

    def feed(self, event: str, data: Any) -> list[StreamEvent]: ...

    def finish(self) -> TurnComplete: ...


def _no_recovery(
    state: dict[str, Any] | None, body: Mapping[str, Any], error: ProtocolError
) -> bool:
    return False


@dataclass(frozen=True)
class _Adapter:
    """一种协议的两半：把会话写成请求体，把流式响应解析成事件。"""

    build_body: Callable[
        [
            Endpoint,
            Sequence[Mapping[str, Any]],
            Sequence[Mapping[str, Any]] | None,
            Mapping[str, Any] | None,
            dict[str, Any] | None,
        ],
        dict[str, Any],
    ]
    parser: Callable[[Endpoint, dict[str, Any] | None], _Parser]
    # 请求被拒绝后问一次适配器：调整 state 之后重新组装请求体还有没有可能成功
    recover: Callable[[dict[str, Any] | None, Mapping[str, Any], ProtocolError], bool] = (
        _no_recovery
    )


_ADAPTERS: dict[str, _Adapter] = {
    "openai-responses": _Adapter(openai_responses.build_body, openai_responses.Parser),
    "anthropic": _Adapter(anthropic.build_body, anthropic.Parser, anthropic.recover),
    "gemini": _Adapter(gemini.build_body, gemini.Parser),
}


class _Reader:
    """响应的原始字节 → SSE 事件 → JSON → 协议解析器。"""

    def __init__(self, parser: _Parser) -> None:
        self._decoder = SSEDecoder()
        self._parser = parser
        self._payloads = 0  # 已经解析出的 JSON 事件数
        self._head = bytearray()  # 还没见到任何事件时留下的正文开头，报错时用
        self.finished = False  # 协议的结束事件或 [DONE] 已到

    def feed(self, chunk: bytes) -> Iterator[StreamEvent]:
        """喂入一块响应正文，逐个产出这一块里的事件。

        用生成器而不是先攒成列表：同一块里排在错误事件前面的增量要先交出去。
        """
        if not self._payloads and len(self._head) < ERROR_BODY_LIMIT:
            self._head += chunk[: ERROR_BODY_LIMIT - len(self._head)]
        yield from self._handle(self._decoder.feed(chunk))

    def close(self) -> Iterator[StreamEvent]:
        """流读完了：处理末尾没有空行收尾的那个事件。"""
        if not self.finished:
            yield from self._handle(self._decoder.flush())

    def _handle(self, sse_events: list[SSEEvent]) -> Iterator[StreamEvent]:
        for sse in sse_events:
            if self.finished:
                break
            data = sse.data.strip()
            if data == "[DONE]":
                self.finished = True
                break
            try:
                payload = json.loads(data)
            except ValueError:
                continue  # 看不懂的数据跳过，不让整轮失败
            if not isinstance(payload, dict | list):
                continue
            self._payloads += 1
            yield from self._parser.feed(sse.event, payload)
            if self._parser.done:
                self.finished = True

    def finish(self) -> TurnComplete:
        """给出这一轮的完整回复；连一个事件都没有收到时说明对方回的根本不是流。"""
        if not self._payloads:
            # 常见于地址填错（回了网页）、网关把错误包在 200 里、或者连接被悄悄掐断
            detail = error_message(bytes(self._head))
            if detail:
                raise ProtocolStreamError(f"服务器返回的不是流式响应：{detail}")
            raise ProtocolStreamError("服务器返回了空响应")
        return self._parser.finish()


def stream_turn(
    endpoint: Endpoint,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None = None,
    *,
    response_format: Mapping[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    client: httpx2.AsyncClient | None = None,
    retry_stats: dict[str, int] | None = None,
    on_sent: Callable[[dict[str, Any], bool], None] | None = None,
    guard_body: Callable[[dict[str, Any]], None] | None = None,
    on_started: Callable[[Any], None] | None = None,
) -> AsyncGenerator[StreamEvent, None]:
    """请求一轮回复，返回异步生成器：增量事件边到边产出，最后是一个 TurnComplete。

    - messages / tools / response_format 都是 Chat Completions 的形状。
    - endpoint.api 只能是 openai-responses、anthropic、gemini；openai-chat（仍由 llm.py
      里的 OpenAI SDK 负责）和不认识的种类在调用时就抛 ValueError。
    - state 是调用方持有的字典，和一个 LLM 实例同寿命（一次用户提问的整个工具循环）；
      适配器把跨请求要带回的数据放在里面（目前是 Gemini 的思考签名）。
    - client 供测试注入；不传时按 endpoint 的代理与超时创建，生成器结束或被关闭时关掉。

    建连阶段的失败（已按 endpoint.max_retries 重试过）抛 ProtocolError；开始读流之后的
    失败抛 ProtocolStreamError。
    """
    adapter = _ADAPTERS.get(endpoint.api)
    if adapter is None:
        if endpoint.api == "openai-chat":
            raise ValueError("openai-chat 的对话请求由 xsgent.llm 负责，不经过协议适配层")
        raise ValueError(f"不支持的接口类型：{endpoint.api}")
    return _stream(
        adapter,
        endpoint,
        messages,
        tools,
        response_format,
        state,
        client,
        retry_stats,
        on_sent,
        guard_body,
        on_started,
    )


async def _stream(
    adapter: _Adapter,
    endpoint: Endpoint,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
    response_format: Mapping[str, Any] | None,
    state: dict[str, Any] | None,
    client: httpx2.AsyncClient | None,
    retry_stats: dict[str, int] | None = None,
    on_sent: Callable[[dict[str, Any], bool], None] | None = None,
    guard_body: Callable[[dict[str, Any]], None] | None = None,
    on_started: Callable[[Any], None] | None = None,
) -> AsyncGenerator[StreamEvent, None]:
    import httpx2

    if not endpoint.model.strip():
        raise ProtocolError("还没有指定模型")
    url = chat_url(endpoint.api, endpoint.base_url, endpoint.model)
    headers = request_headers(endpoint, json_body=True)
    body = adapter.build_body(endpoint, messages, tools, response_format, state)
    if guard_body is not None:
        guard_body(body)
    reader = _Reader(adapter.parser(endpoint, state))
    http = client if client is not None else new_client(endpoint)
    try:
        try:
            response = await send(
                http,
                endpoint,
                "POST",
                url,
                headers=headers,
                body=body,
                retry_stats=retry_stats,
                on_sent=on_sent,
                on_started=on_started,
            )
        except ProtocolError as exc:
            if not adapter.recover(state, body, exc):
                raise
            _log.warning(
                "模型接口拒绝了请求，调整后重发一次：%s",
                "<redacted>" if on_sent is not None else exc,
            )
            if retry_stats is not None:
                retry_stats["retry_count"] = retry_stats.get("retry_count", 0) + 1
            body = adapter.build_body(endpoint, messages, tools, response_format, state)
            if guard_body is not None:
                guard_body(body)
            response = await send(
                http,
                endpoint,
                "POST",
                url,
                headers=headers,
                body=body,
                retry_stats=retry_stats,
                on_sent=on_sent,
                on_started=on_started,
            )
        try:
            async with aclosing(response.aiter_bytes()) as chunks:
                async for chunk in chunks:
                    for event in reader.feed(chunk):
                        yield event
                    if reader.finished:
                        break
        except (httpx2.HTTPError, OSError) as exc:
            raise ProtocolStreamError(
                f"API 流式响应中断：{describe_transport_error(exc)}", retryable=True
            ) from exc
        finally:
            await response.aclose()
    finally:
        if client is None:
            await http.aclose()
    # 连接已经释放，剩下的只是把收尾的事件交出去
    for event in reader.close():
        yield event
    yield reader.finish()
