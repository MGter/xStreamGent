"""0037 PR2：纯流式事件 reducer（从 Agent._collect_turn_inner 抽出，零反向依赖 Agent）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from xsgent.llm import (
    AssistantTurn,
    ReasoningDelta,
    TextDelta,
    TokenUsage,
    ToolCallDelta,
    TurnComplete,
)


@dataclass(frozen=True)
class CollectedModelTurn:
    """单次完成的模型调用结果；不通过 Agent 可变字段传递请求元数据."""

    turn: AssistantTurn
    usage: TokenUsage | None
    model: str | None
    finish_reason: str | None
    duration_ms: int
    ttft_ms: int | None
    stream_gen_ms: int | None
    estimated_prompt_tokens: int


@dataclass(frozen=True)
class StreamStepEffects:
    """单条模型流事件产生的有序副作用声明，由调用方按序派发回调。"""

    became_responding: bool = False
    first_text_latency_s: float | None = None
    down_tokens_update: int | None = None
    text_delta: str | None = None
    reasoning_delta: str | None = None
    completed: TurnComplete | None = None


@dataclass
class TurnStreamReducer:
    """消费模型流事件并计算下行 token 估算、首字/推理/生成耗时与完成元数据。"""

    started: float
    complete: TurnComplete | None = None
    responded: bool = False
    first_token_at: float | None = None
    first_reasoning_at: float | None = None
    first_text_at: float | None = None
    first_tool_at: float | None = None
    down_chars: int = 0
    down_ascii: int = 0
    last_down_tokens: int = 0

    def _update_down_tokens(self, chunk: str) -> int | None:
        """按累计字符更新下行估算（公式同 estimate_tokens），仅在估算值变化时返回新值。"""
        self.down_chars += len(chunk)
        self.down_ascii += len(chunk.encode("ascii", "ignore"))
        estimated = (
            (self.down_ascii // 3 + (self.down_chars - self.down_ascii) + 1)
            if self.down_chars
            else 0
        )
        if estimated != self.last_down_tokens:
            self.last_down_tokens = estimated
            return estimated
        return None

    def step(self, event: object, *, now: float) -> StreamStepEffects:
        """消费一条流事件，更新内部状态并返回有序副作用。"""
        if isinstance(event, TextDelta):
            if self.first_token_at is None:
                self.first_token_at = now
            became_responding = False
            first_text_latency_s: float | None = None
            if not self.responded:
                self.first_text_at = now
                first_text_latency_s = now - self.started
                self.responded = True
                became_responding = True
            down_update = self._update_down_tokens(event.text)
            return StreamStepEffects(
                became_responding=became_responding,
                first_text_latency_s=first_text_latency_s,
                down_tokens_update=down_update,
                text_delta=event.text,
            )
        if isinstance(event, ReasoningDelta):
            if self.first_token_at is None:
                self.first_token_at = now
            if self.first_reasoning_at is None:
                self.first_reasoning_at = now
            down_update = self._update_down_tokens(event.text)
            return StreamStepEffects(
                down_tokens_update=down_update,
                reasoning_delta=event.text,
            )
        if isinstance(event, ToolCallDelta):
            if self.first_token_at is None:
                self.first_token_at = now
            if self.first_tool_at is None:
                self.first_tool_at = now
            return StreamStepEffects()
        if isinstance(event, TurnComplete):
            self.complete = event
            return StreamStepEffects(completed=event)
        return StreamStepEffects()

    def populate_timings(self, timings: dict[str, int | None], *, finished: float) -> None:
        """按既有语义填充 ttft_ms / stream_gen_ms / reasoning_ms / generation_ms。"""
        output_candidates = [t for t in (self.first_text_at, self.first_tool_at) if t is not None]
        first_output_at = min(output_candidates) if output_candidates else None
        if self.first_token_at is not None:
            timings["ttft_ms"] = max(0, round((self.first_token_at - self.started) * 1000))
            timings["stream_gen_ms"] = max(0, round((finished - self.first_token_at) * 1000))
        if self.first_reasoning_at is not None:
            r_end = first_output_at if first_output_at is not None else finished
            timings["reasoning_ms"] = max(0, round((r_end - self.first_reasoning_at) * 1000))
        if first_output_at is not None:
            timings["generation_ms"] = max(0, round((finished - first_output_at) * 1000))
        elif self.first_token_at is None:
            total_ms = max(0, round((finished - self.started) * 1000))
            timings["ttft_ms"] = total_ms
            timings["generation_ms"] = 0

    def populate_meta(self, meta: dict[str, Any]) -> None:
        """提取完成事件中的重试、参数回退与结束原因元数据。"""
        complete = self.complete
        if complete is None:
            return
        meta["finish_reason"] = getattr(complete, "finish_reason", None)
        meta["retry_count"] = int(getattr(complete, "retry_count", 0) or 0)
        meta["retry_backoff_ms"] = int(getattr(complete, "retry_backoff_ms", 0) or 0)
        meta["param_fallback_count"] = int(getattr(complete, "param_fallback_count", 0) or 0)
        raw_reasons = getattr(complete, "retry_reasons", ())
        meta["retry_reasons"] = [str(r) for r in raw_reasons] if raw_reasons else []
