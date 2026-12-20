"""OpenAI 兼容接口的流式客户端。

对外只有 LLM 类：调用 OpenAI SDK 请求流式回复，并把两类东西交给上层：
- 模型边生成边到达的文本片段（TextDelta）；
- 一轮结束时拼装好的完整回复（TurnComplete），其中可能包含工具调用请求。
"""

# 让类型注解延迟求值，不必担心类名还没定义。
from __future__ import annotations

from collections.abc import AsyncIterator  # 异步迭代器类型，表示可用 async for 遍历
from dataclasses import dataclass, field  # 定义数据结构的小工具

from openai import APIStatusError, AsyncOpenAI, OpenAIError  # SDK 的客户端与异常类

# 消息和工具参数的类型标注（只用于类型检查，不影响运行）
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from xsgent.config import Settings


class LLMError(RuntimeError):
    """模型请求失败（已经转换成面向用户的错误信息）。"""


@dataclass(frozen=True)
class TokenUsage:
    """一次模型调用的 Token 用量。"""

    prompt_tokens: int = 0  # 输入（提示词 + 历史）消耗
    completion_tokens: int = 0  # 输出（模型生成）消耗
    total_tokens: int = 0  # 两者之和

    def __add__(self, other: TokenUsage) -> TokenUsage:
        """两个用量相加，用来累计会话总量。"""
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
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


@dataclass(frozen=True)
class TextDelta:
    """流式文本的一小段：模型每生成一段，就产生一个这个事件。"""

    text: str


@dataclass(frozen=True)
class TurnComplete:
    """一轮回复结束的事件，turn 是拼装完整的回复，usage 是本次用量（可能为空）。"""

    turn: AssistantTurn
    usage: TokenUsage | None = None


# 一轮流式回复可能产出的事件类型
StreamEvent = TextDelta | TurnComplete


@dataclass
class _PendingToolCall:
    """拼装中的工具调用：流式数据会分批到达，先暂存在这里。"""

    id: str = ""  # 调用 id，通常第一块就带着
    name: str = ""  # 工具名，可能被拆成多块，所以用 += 拼接
    arguments: list[str] = field(default_factory=list)  # 参数 JSON 的各个片段


def _format_error(exc: OpenAIError) -> str:
    """把 SDK 抛出的异常翻译成一行中文提示。"""
    if isinstance(exc, APIStatusError):  # HTTP 层错误，例如 401、500，带状态码
        return f"API 请求失败（HTTP {exc.status_code}）：{exc.message}"
    return f"API 请求失败：{exc}"  # 其他错误（网络断开、超时等）


class LLM:
    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        """保存配置并创建 SDK 客户端；client 参数用于测试时注入假客户端。"""
        self._settings = settings  # 记住配置，后面每次请求都要用模型名
        # 自己创建的客户端要由自己关闭；测试注入的假客户端不归我们管
        self._owns_client = client is None
        # client 为空就创建真正的客户端；不为空就直接使用传入的（测试用）
        self._client = client or AsyncOpenAI(
            api_key=settings.api_key.get_secret_value(),  # SecretStr 转回明文 key
            base_url=settings.base_url,  # 可指向任意 OpenAI 兼容网关
            max_retries=2,  # 网络错误或 5xx 时 SDK 自动重试 2 次
            timeout=60.0,  # 单次请求超时 60 秒
        )

    async def stream_turn(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """请求一轮回复：文本增量边到边产出，最后产出拼装好的 TurnComplete。"""
        try:
            if tools:  # 有工具时把工具描述一起发给模型
                stream = await self._client.chat.completions.create(
                    model=self._settings.model,
                    messages=messages,
                    tools=tools,  # 告诉模型它有哪些工具可用
                    stream=True,  # 流式模式：结果分多次返回
                    stream_options={"include_usage": True},  # 最后一块带上 Token 用量
                )
            else:  # 不传 tools 字段（有些接口不接受空的 tools 列表）
                stream = await self._client.chat.completions.create(
                    model=self._settings.model,
                    messages=messages,
                    stream=True,
                    stream_options={"include_usage": True},  # 最后一块带上 Token 用量
                )
        except OpenAIError as exc:  # 建立连接、发请求阶段失败
            # 转成自己的异常类型，CLI 只认 LLMError，不依赖 SDK 细节
            raise LLMError(_format_error(exc)) from exc

        text_parts: list[str] = []  # 收集这一轮的所有文本片段
        pending: dict[int, _PendingToolCall] = {}  # 下标 → 拼装中的工具调用
        usage: TokenUsage | None = None  # 这一轮的 Token 用量（服务端返回才有）
        try:
            async for chunk in stream:  # 服务器每送来一块数据，就进入一次循环
                # 用量通常在最后一个只有 usage、没有 choices 的块里
                if chunk.usage is not None:
                    usage = TokenUsage(
                        prompt_tokens=chunk.usage.prompt_tokens,
                        completion_tokens=chunk.usage.completion_tokens,
                        total_tokens=chunk.usage.total_tokens,
                    )
                if not chunk.choices:  # 有些块只有元信息、没有候选回答，跳过
                    continue
                delta = chunk.choices[0].delta  # 这一块里的增量内容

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
        except OpenAIError as exc:  # 读取流的过程中出错
            raise LLMError(_format_error(exc)) from exc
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
            AssistantTurn(content="".join(text_parts), tool_calls=tool_calls),
            usage=usage,
        )

    async def aclose(self) -> None:
        """关闭自己创建的 HTTP 客户端，释放连接。"""
        if self._owns_client:
            await self._client.close()
