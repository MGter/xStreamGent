"""子系统 2：上下文管线（ContextPipeline）。

把请求消息组装、旧工具输出滚动压缩、硬预算裁剪与纯文本模型视觉降级
收拢为单一无副作用入口（不原地修改 session.messages）。
"""

from __future__ import annotations

from typing import Any, cast

from xsgent.agent.context import (
    ROLLING_COMPACT_MIN_CHARS,
    build_request_messages,
    estimate_messages_tokens,
)
from xsgent.agent.kernel.contracts import AssembledContext
from xsgent.attachments import replace_images_for_text_model


class ContextPipeline:
    """统一的上下文组装与滚动压缩管线（满足 ContextPipelineProtocol）。"""

    def __init__(
        self,
        *,
        rolling_keep_recent_tools: int | None = 6,
        rolling_min_chars: int = ROLLING_COMPACT_MIN_CHARS,
    ) -> None:
        self._rolling_keep_recent_tools = rolling_keep_recent_tools
        self._rolling_min_chars = rolling_min_chars

    def assemble(
        self,
        system_prompt: str,
        history: list[Any],
        *,
        max_tokens: int,
        supports_vision: bool | None = None,
        model_name: str = "",
        reserve_tokens: int = 0,
    ) -> AssembledContext:
        trimmed = build_request_messages(
            system_prompt,
            history,
            max(1, max_tokens - max(0, reserve_tokens)),
            rolling_keep_recent_tools=self._rolling_keep_recent_tools,
            rolling_min_chars=self._rolling_min_chars,
        )
        request_messages: list[Any] = list(trimmed.messages)
        dropped_images = 0
        if supports_vision is False:
            degraded: list[Any] = []
            for msg in request_messages:
                content = cast(dict[str, Any], msg).get("content")
                new_content, count = replace_images_for_text_model(
                    content, model=model_name or ""
                )
                if count:
                    dropped_images += count
                    copied = dict(cast(dict[str, Any], msg))
                    copied["content"] = new_content
                    degraded.append(copied)
                else:
                    degraded.append(msg)
            if dropped_images:
                request_messages = degraded

        estimated = estimate_messages_tokens(request_messages) + max(0, reserve_tokens)
        return AssembledContext(
            messages=request_messages,
            dropped_turns=trimmed.dropped_turns,
            shortened_tool_messages=trimmed.shortened_tool_messages,
            dropped_messages=trimmed.dropped_messages,
            rolling_compacted_tools=trimmed.rolling_compacted_tools,
            compacted_tool_call_ids=trimmed.compacted_tool_call_ids,
            dropped_images=dropped_images,
            estimated_tokens=estimated,
            budget_exceeded=estimated > max_tokens,
        )
