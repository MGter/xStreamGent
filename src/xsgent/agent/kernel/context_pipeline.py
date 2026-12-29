"""上下文组装、滚动压缩与基于实际请求用量的保守预算校准。

系统提示词/工具前缀监测仍由现有会话统计负责；动态通知由各自可信状态源去重。
不创建第二套前缀和通知账本，不修改 session.messages。
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from typing import Any, cast

from xsgent.agent.context import (
    ROLLING_COMPACT_MIN_CHARS,
    build_request_messages,
    estimate_messages_tokens,
)
from xsgent.agent.kernel.contracts import AssembledContext
from xsgent.attachments import replace_images_for_text_model


def visible_tool_result_ids(messages: Sequence[Any]) -> frozenset[str]:
    """Only unambiguous, actually sent tool results can support read dedup."""
    counts: Counter[str] = Counter()
    visible: set[str] = set()
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        call_id, content = msg.get("tool_call_id"), msg.get("content")
        if not isinstance(call_id, str) or not call_id:
            continue
        counts[call_id] += 1
        if isinstance(content, str) and (
            "[已滚动压缩较早工具输出" not in content
            and content != "[较早的工具输出已省略，以节省上下文]"
        ):
            visible.add(call_id)
    return frozenset(call_id for call_id in visible if counts[call_id] == 1)


class ContextPipeline:
    """统一上下文组装与实测 Token 校准管线。"""

    _CALIBRATION_MIN = 0.5
    _CALIBRATION_MAX = 2.5
    _CALIBRATION_ALPHA = 0.35

    def __init__(
        self,
        *,
        rolling_keep_recent_tools: int | None = 6,
        rolling_min_chars: int = ROLLING_COMPACT_MIN_CHARS,
    ) -> None:
        self._rolling_keep_recent_tools = rolling_keep_recent_tools
        self._rolling_min_chars = rolling_min_chars
        self._calibration_ratio: float = 1.0
        self._calibration_samples: int = 0
        self._calibration_scope: tuple[str, str, str, str, str] | None = None

    @property
    def calibration_ratio(self) -> float:
        """实测 prompt_tokens / 本地估算的校准系数（有界 EWMA）。"""
        return self._calibration_ratio

    @property
    def calibration_samples(self) -> int:
        return self._calibration_samples

    def select_scope(
        self,
        session_id: str,
        model: str,
        provider: str,
        protocol: str,
        prefix_fingerprint: str = "",
    ) -> None:
        """切换会话/模型/来源/协议时不继承其他路由的估算校准。"""
        scope = (session_id, model, provider, protocol, prefix_fingerprint)
        if scope != self._calibration_scope:
            self._calibration_scope = scope
            self._calibration_ratio = 1.0
            self._calibration_samples = 0

    def observe_usage(self, estimated_prompt_tokens: int, actual_prompt_tokens: int) -> float:
        """用服务端真实 ``prompt_tokens`` 校准本地估算系数（平滑且限幅防噪）。"""
        if estimated_prompt_tokens <= 0 or actual_prompt_tokens <= 0:
            return self._calibration_ratio
        sample = actual_prompt_tokens / estimated_prompt_tokens
        clamped = max(self._CALIBRATION_MIN, min(self._CALIBRATION_MAX, sample))
        if self._calibration_samples == 0:
            self._calibration_ratio = clamped
        else:
            alpha = self._CALIBRATION_ALPHA
            self._calibration_ratio = alpha * clamped + (1.0 - alpha) * self._calibration_ratio
        self._calibration_samples += 1
        return self._calibration_ratio

    def display_estimate(self, raw_estimated_tokens: int) -> int:
        """Observed estimate for display/early-compaction, never a hard admission budget."""
        return math.ceil(max(0, raw_estimated_tokens) * self._calibration_ratio)

    def calibrated_estimate(self, raw_estimated_tokens: int) -> int:
        """真实用量校准只可收紧预算，不能用低估系数扩大允许窗口。"""
        return math.ceil(max(0, raw_estimated_tokens) * max(1.0, self._calibration_ratio))

    def effective_max_tokens(self, max_tokens: int) -> int:
        """将真实 Token 预算折算为本地估算器的输入预算。"""
        return max(0, math.floor(max_tokens / max(1.0, self._calibration_ratio)))

    def assemble(
        self,
        system_prompt: str,
        history: list[Any],
        *,
        max_tokens: int,
        supports_vision: bool | None = None,
        model_name: str = "",
        reserve_tokens: int = 0,
        tool_schema_tokens: int = 0,
    ) -> AssembledContext:
        # reserve 是真实输出额度，Schema 与消息则都是本地粗估的输入。
        output_reserve = max(0, reserve_tokens)
        schema_estimate = max(0, tool_schema_tokens)
        budget_tokens = max(
            1, self.effective_max_tokens(max_tokens - output_reserve) - schema_estimate
        )
        trimmed = build_request_messages(
            system_prompt,
            history,
            budget_tokens,
            rolling_keep_recent_tools=self._rolling_keep_recent_tools,
            rolling_min_chars=self._rolling_min_chars,
        )
        request_messages: list[Any] = list(trimmed.messages)
        dropped_images = 0
        if supports_vision is False:
            degraded: list[Any] = []
            for msg in request_messages:
                content = cast(dict[str, Any], msg).get("content")
                new_content, count = replace_images_for_text_model(content, model=model_name or "")
                if count:
                    dropped_images += count
                    copied = dict(cast(dict[str, Any], msg))
                    copied["content"] = new_content
                    degraded.append(copied)
                else:
                    degraded.append(msg)
            if dropped_images:
                request_messages = degraded

        estimated = (
            self.calibrated_estimate(estimate_messages_tokens(request_messages) + schema_estimate)
            + output_reserve
        )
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
