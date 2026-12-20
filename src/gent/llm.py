"""OpenAI 兼容接口的流式客户端。

对外只有一个 LLM 类：调用 OpenAI SDK，请求“流式”回复，
再把 SDK 返回的一小块一小块数据当作纯文本逐段交出去。
"""

# 让类型注解延迟求值，不必担心类名还没定义。
from __future__ import annotations

from collections.abc import AsyncIterator  # 异步迭代器类型，表示可用 async for 遍历
from typing import Any  # 表示“任意类型”的类型标注

from openai import APIStatusError, AsyncOpenAI, OpenAIError  # SDK 的客户端与异常类
from openai.types.chat import ChatCompletionMessageParam  # 消息字典的类型标注

from gent.config import Settings


class LLMError(RuntimeError):
    """模型请求失败（已经转换成面向用户的错误信息）。"""


def _format_error(exc: OpenAIError) -> str:
    """把 SDK 抛出的异常翻译成一行中文提示。"""
    if isinstance(exc, APIStatusError):  # HTTP 层错误，例如 401、500，带状态码
        return f"API 请求失败（HTTP {exc.status_code}）：{exc.message}"
    return f"API 请求失败：{exc}"  # 其他错误（网络断开、超时等）


class LLM:
    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        """保存配置并创建 SDK 客户端；client 参数用于测试时注入假客户端。"""
        self._settings = settings  # 记住配置，后面每次请求都要用模型名
        # client 为空就创建真正的客户端；不为空就直接使用传入的（测试用）
        self._client = client or AsyncOpenAI(
            api_key=settings.api_key.get_secret_value(),  # SecretStr 转回明文 key
            base_url=settings.base_url,  # 可指向任意 OpenAI 兼容网关
            max_retries=2,  # 网络错误或 5xx 时 SDK 自动重试 2 次
            timeout=60.0,  # 单次请求超时 60 秒
        )

    async def stream(
        self, messages: list[ChatCompletionMessageParam]
    ) -> AsyncIterator[str]:
        """逐段产出模型回复的文本内容。"""
        # await 表示等待网络请求完成；等待期间事件循环可以处理别的任务
        try:
            stream = await self._client.chat.completions.create(
                model=self._settings.model,  # 用哪个模型
                messages=messages,  # 发给模型的对话历史（system + user）
                stream=True,  # 打开流式模式：服务器会分多次返回结果
            )
        except OpenAIError as exc:  # 建立连接、发请求阶段失败
            # 转成自己的异常类型，CLI 只认 LLMError，不依赖 SDK 细节
            raise LLMError(_format_error(exc)) from exc

        try:
            async for chunk in stream:  # 服务器每送来一块数据，就进入一次循环
                if not chunk.choices:  # 有些块只有元信息、没有候选回答，跳过
                    continue
                # 取第一个候选回答的“增量文本”；字段可能为 None
                content: Any = chunk.choices[0].delta.content
                if content:  # 空串或 None 都跳过
                    yield content  # 把这段文字交出去，调用方会立即打印
        except OpenAIError as exc:  # 读取流的过程中出错
            raise LLMError(_format_error(exc)) from exc
        finally:  # 无论正常结束、抛出异常还是被取消，都会执行
            await stream.close()  # 关闭 HTTP 流，释放连接
