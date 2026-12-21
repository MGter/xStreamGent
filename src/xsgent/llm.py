"""OpenAI 兼容接口的流式客户端。

对外只有 LLM 类：调用 OpenAI SDK 请求流式回复，并把两类东西交给上层：
- 模型边生成边到达的文本片段（TextDelta）；
- 一轮结束时拼装好的完整回复（TurnComplete），其中可能包含工具调用请求。
"""

# 让类型注解延迟求值，不必担心类名还没定义。
from __future__ import annotations

import asyncio  # 断流重试前的退避等待
import logging
from collections.abc import AsyncIterator  # 异步迭代器类型，表示可用 async for 遍历
from dataclasses import dataclass, field  # 定义数据结构的小工具
from typing import TYPE_CHECKING, Any

from xsgent.config import Settings

# openai SDK 导入约 0.45 s，占冷启动的大头：模块加载时只导入类型，
# 真正的 SDK 在第一次发请求时才导入（TUI 启动后还会在后台线程预热，见 preload_sdk）。
if TYPE_CHECKING:
    from openai import AsyncOpenAI, OpenAIError
    from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam


_log = logging.getLogger(__name__)

# 流在产出任何可见内容之前断开时，自动重新请求的次数与首次退避（秒，指数增长）
STREAM_RETRIES = 2
STREAM_RETRY_BASE_DELAY = 1.0


def preload_sdk() -> None:
    """提前导入 openai SDK，让第一次请求不必等导入；适合放在后台线程里调用。"""
    import openai  # noqa: F401


class LLMError(RuntimeError):
    """模型请求失败（已经转换成面向用户的错误信息）。"""


@dataclass(frozen=True)
class TokenUsage:
    """一次模型调用的 Token 用量。"""

    prompt_tokens: int = 0  # 输入（提示词 + 历史）消耗
    completion_tokens: int = 0  # 输出（模型生成）消耗
    total_tokens: int = 0  # 两者之和
    cached_tokens: int = 0  # 输入里命中服务端前缀缓存的部分（prompt_tokens_details）
    reasoning_tokens: int = 0  # 输出里推理/思考的部分（completion_tokens_details）

    def __add__(self, other: TokenUsage) -> TokenUsage:
        """两个用量相加，用来累计会话总量。"""
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )

    @property
    def cache_hit_rate(self) -> float | None:
        """输入 token 的缓存命中率；没有输入时为 None。"""
        return self.cached_tokens / self.prompt_tokens if self.prompt_tokens else None


def _parse_usage(raw: Any) -> TokenUsage:
    """解析 OpenAI 兼容的 usage；缓存/推理明细不同服务商位置不一，取得到就记。"""
    prompt_details = getattr(raw, "prompt_tokens_details", None)
    completion_details = getattr(raw, "completion_tokens_details", None)
    cached = getattr(prompt_details, "cached_tokens", None)
    if cached is None:  # DeepSeek 等：prompt_cache_hit_tokens
        cached = getattr(raw, "prompt_cache_hit_tokens", None)
    reasoning = getattr(completion_details, "reasoning_tokens", None)
    return TokenUsage(
        prompt_tokens=raw.prompt_tokens or 0,
        completion_tokens=raw.completion_tokens or 0,
        total_tokens=raw.total_tokens or 0,
        cached_tokens=int(cached or 0),
        reasoning_tokens=int(reasoning or 0),
    )


@dataclass(frozen=True)
class ToolCall:
    """模型请求执行一次工具调用；arguments 是原始 JSON 字符串。"""

    id: str  # 唯一标识，工具结果要用它对应回这次调用
    name: str  # 工具名，例如 read_file
    arguments: str  # 参数 JSON 字符串，例如 {"path": "a.txt"}


@dataclass
class AssistantTurn:
    """一轮完整的模型回复：可能只有文本，也可能包含工具调用请求。"""

    content: str  # 这一轮模型输出的文本（没有时为空串）
    tool_calls: list[ToolCall] = field(default_factory=list)  # 要调用的工具列表
    # 推理模型（DeepSeek-R1、Qwen 等）的思考过程；只用于展示/日志，不回传给模型
    reasoning: str = ""


@dataclass(frozen=True)
class TextDelta:
    """流式文本的一小段：模型每生成一段，就产生一个这个事件。"""

    text: str


@dataclass(frozen=True)
class ReasoningDelta:
    """推理模型思考过程（``reasoning_content``）的一小段；不进入会话历史。"""

    text: str


@dataclass(frozen=True)
class TurnComplete:
    """一轮回复结束的事件，turn 是拼装完整的回复，usage 是本次用量（可能为空）。"""

    turn: AssistantTurn
    usage: TokenUsage | None = None


# 一轮流式回复可能产出的事件类型
StreamEvent = TextDelta | ReasoningDelta | TurnComplete


class _StreamInterrupted(Exception):
    """流读到一半出错：带上转换好的 LLMError 和原始 SDK 异常，供重试判断。"""

    def __init__(self, error: LLMError, cause: Exception) -> None:
        super().__init__(str(error))
        self.error = error
        self.cause = cause


def _is_retryable(exc: Exception) -> bool:
    """连接中断、超时、限流与 5xx 可以重试；4xx（参数/鉴权错误）不重试。"""
    from openai import APIConnectionError, APIStatusError

    if isinstance(exc, APIConnectionError):  # 包含 APITimeoutError
        return True
    if isinstance(exc, APIStatusError):
        return exc.status_code == 429 or exc.status_code >= 500
    return False


@dataclass
class _PendingToolCall:
    """拼装中的工具调用：流式数据会分批到达，先暂存在这里。"""

    id: str = ""  # 调用 id，通常第一块就带着
    name: str = ""  # 工具名，可能被拆成多块，所以用 += 拼接
    arguments: list[str] = field(default_factory=list)  # 参数 JSON 的各个片段


def _format_error(exc: OpenAIError) -> str:
    """把 SDK 抛出的异常翻译成一行中文提示。"""
    from openai import APIStatusError

    if isinstance(exc, APIStatusError):  # HTTP 层错误，例如 401、500，带状态码
        return f"API 请求失败（HTTP {exc.status_code}）：{exc.message}"
    return f"API 请求失败：{exc}"  # 其他错误（网络断开、超时等）


class LLM:
    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        """保存配置并创建 SDK 客户端；client 参数用于测试时注入假客户端。"""
        self._settings = settings  # 记住配置，后面每次请求都要用模型名
        # 自己创建的客户端要由自己关闭；测试注入的假客户端不归我们管
        self._owns_client = client is None
        # 测试注入的客户端直接用；真正的客户端等第一次请求时再创建（见 _api）
        self._client: AsyncOpenAI | None = client

    def _api(self) -> AsyncOpenAI:
        """返回 SDK 客户端，第一次调用时才导入 openai 并创建。"""
        if self._client is None:
            from openai import AsyncOpenAI, DefaultAsyncHttpxClient

            settings = self._settings
            self._client = AsyncOpenAI(
                api_key=settings.api_key.get_secret_value(),  # SecretStr 转回明文 key
                base_url=settings.base_url,  # 可指向任意 OpenAI 兼容网关
                http_client=(
                    DefaultAsyncHttpxClient(proxy=settings.proxy) if settings.proxy else None
                ),
                # 429/5xx/连接错误时 SDK 自动指数退避重试，并遵守 retry-after
                max_retries=settings.llm_max_retries,
                timeout=float(settings.llm_timeout_seconds),  # 单次请求超时
            )
        return self._client

    async def stream_turn(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """请求一轮回复：文本增量边到边产出，最后产出拼装好的 TurnComplete。

        建连阶段的 429/5xx/连接错误由 SDK 自己退避重试；流读到一半断开时，如果还没有
        向上层产出任何可见内容（文本或思考过程），这里再重新请求最多 STREAM_RETRIES 次。
        已经产出内容的流断开就直接报错，避免重复展示。
        """
        attempt = 0
        while True:
            emitted = False
            try:
                async for event in self._stream_once(messages, tools):
                    if isinstance(event, TextDelta | ReasoningDelta):
                        emitted = True
                    yield event
                return
            except _StreamInterrupted as exc:
                if emitted or attempt >= STREAM_RETRIES or not _is_retryable(exc.cause):
                    raise exc.error from exc.cause
                delay = STREAM_RETRY_BASE_DELAY * (2**attempt)
                attempt += 1
                _log.warning("模型流中断，%.1fs 后重试（第 %d 次）：%s", delay, attempt, exc.error)
                await asyncio.sleep(delay)

    async def _stream_once(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None,
    ) -> AsyncIterator[StreamEvent]:
        """发一次流式请求并产出事件；读流时出错抛 _StreamInterrupted。"""
        from openai import OpenAIError

        client = self._api()
        try:
            if tools:  # 有工具时把工具描述一起发给模型
                stream = await client.chat.completions.create(
                    model=self._settings.model,
                    messages=messages,
                    tools=tools,  # 告诉模型它有哪些工具可用
                    stream=True,  # 流式模式：结果分多次返回
                    stream_options={"include_usage": True},  # 最后一块带上 Token 用量
                )
            else:  # 不传 tools 字段（有些接口不接受空的 tools 列表）
                stream = await client.chat.completions.create(
                    model=self._settings.model,
                    messages=messages,
                    stream=True,
                    stream_options={"include_usage": True},  # 最后一块带上 Token 用量
                )
        except OpenAIError as exc:  # 建立连接、发请求阶段失败（SDK 已按 max_retries 重试过）
            # 转成自己的异常类型，CLI 只认 LLMError，不依赖 SDK 细节
            raise LLMError(_format_error(exc)) from exc

        text_parts: list[str] = []  # 收集这一轮的所有文本片段
        reasoning_parts: list[str] = []  # 推理模型的思考过程
        pending: dict[int, _PendingToolCall] = {}  # 下标 → 拼装中的工具调用
        usage: TokenUsage | None = None  # 这一轮的 Token 用量（服务端返回才有）
        try:
            async for chunk in stream:  # 服务器每送来一块数据，就进入一次循环
                # 用量通常在最后一个只有 usage、没有 choices 的块里
                if chunk.usage is not None:
                    usage = _parse_usage(chunk.usage)
                if not chunk.choices:  # 有些块只有元信息、没有候选回答，跳过
                    continue
                delta = chunk.choices[0].delta  # 这一块里的增量内容

                # DeepSeek / Qwen 等 OpenAI 兼容接口把思考过程放在非标准字段里
                reasoning = getattr(delta, "reasoning_content", None)
                if isinstance(reasoning, str) and reasoning:
                    reasoning_parts.append(reasoning)
                    yield ReasoningDelta(reasoning)

                if delta.content:  # 有文本内容
                    text_parts.append(delta.content)  # 记下来
                    yield TextDelta(delta.content)  # 同时立刻交给上层打印

                # 工具调用也可能分块到达：按 index 找到对应的调用，逐块拼接
                for delta_call in delta.tool_calls or []:  # 没有工具调用时是 None
                    slot = pending.setdefault(delta_call.index, _PendingToolCall())
                    if delta_call.id:  # 第一块通常带有 id
                        slot.id = delta_call.id
                    function = delta_call.function  # 函数名和参数
                    if function is not None:
                        if function.name:  # 名字一般只在第一块出现
                            slot.name += function.name
                        if function.arguments:  # 参数是一段段 JSON 文本，先收集
                            slot.arguments.append(function.arguments)
        except OpenAIError as exc:  # 读取流的过程中出错：交给 stream_turn 决定是否重试
            raise _StreamInterrupted(LLMError(_format_error(exc)), exc) from exc
        finally:  # 无论正常结束、抛出异常还是被取消，都会执行
            await stream.close()  # 关闭 HTTP 流，释放连接

        # 把收集到的片段拼成最终的工具调用列表；按 index 排好顺序
        tool_calls: list[ToolCall] = []
        for index in sorted(pending):
            part = pending[index]
            tool_calls.append(
                ToolCall(
                    id=part.id or f"call_{index}",  # 万一模型没给 id，就补一个
                    name=part.name,
                    arguments="".join(part.arguments),  # 所有 JSON 片段拼回完整字符串
                )
            )
        # 产出“本轮完成”事件，带上完整文本和工具调用
        yield TurnComplete(
            AssistantTurn(
                content="".join(text_parts),
                tool_calls=tool_calls,
                reasoning="".join(reasoning_parts),
            ),
            usage=usage,
        )

    async def aclose(self) -> None:
        """关闭自己创建的 HTTP 客户端，释放连接。"""
        if self._owns_client and self._client is not None:  # 没发过请求就没有客户端
            await self._client.close()
