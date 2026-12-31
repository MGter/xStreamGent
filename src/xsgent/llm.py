"""模型接口的流式客户端。

对外只有 LLM 类：按模型名找到它所属的来源（``config.resolve_model``），请求流式回复，并把
两类东西交给上层：
- 模型边生成边到达的文本片段（TextDelta）；
- 一轮结束时拼装好的完整回复（TurnComplete），其中可能包含工具调用请求。

消息与工具始终是 OpenAI Chat Completions 的格式：来源的接口形式是 ``openai-chat`` 时直接用
OpenAI SDK；其余形式（OpenAI Responses、Anthropic Messages、Gemini）交给 ``xsgent.protocols``
在线上转换。
"""

# 让类型注解延迟求值，不必担心类名还没定义。
from __future__ import annotations

import asyncio  # 断流重试前的退避等待
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import re
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Iterator,
    Sequence,  # 异步迭代器类型，表示可用 async for 遍历, Sequence
)
from dataclasses import dataclass, field, replace  # 定义数据结构的小工具
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from xsgent.config import (
    DEFAULT_API_KIND,
    ConfigError,
    ModelPrice,
    ModelRoute,
    Settings,
    find_model_price,
    provider_api_key,
    resolve_model,
)
from xsgent.errors import ErrorKind, classify_error
from xsgent.privacy_identity import PrivacyIdentityError, load_or_create_local_user_identity
from xsgent.privacy_proxy import (
    ACTIVE_PRIVACY_CONTEXT,
    CallPrivacyBinding,
    PrivacyPolicySnapshot,
    PrivacyProxyError,
    PrivacyScope,
    RequestView,
    StreamRehydrator,
    aliases_in_wire,
    guard_protocol_body,
    transform_outbound_request,
)
from xsgent.request_budget import (
    DEFAULT_MAX_ATTEMPTS,
    AttemptTrace,
    ErrorInfo,
    RequestGuard,
    tool_arguments_complete,
)
from xsgent.request_budget import classify_error as classify_request_error
from xsgent.wire_observation import RequestObservation
from xsgent.wire_observation import compute_wire_prefix_proof as compute_wire_prefix_proof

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
    """模型请求失败（已经转换成面向用户的错误信息）。

    设计 0030：携带状态码/是否可重试/Retry-After/分类与可恢复标记，供单层重试与降级。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool | None = None,
        retry_after: float | None = None,
        kind: str | None = None,
        recoverable: bool = False,
        partial_text: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after
        self.kind = kind
        self.recoverable = recoverable
        self.partial_text = partial_text


def _require_provider_key(provider: Any) -> str:
    """校验来源已启用且已配置 API key；否则立即抛不可重试的 config_error。"""
    if not provider.enabled:
        raise LLMError(
            f"模型来源 {provider.label} 已停用：请在设置里启用它，或换一个模型",
            kind="config_error",
            retryable=False,
        )
    try:
        return provider_api_key(provider)
    except ConfigError as exc:
        raise LLMError(str(exc), kind="config_error", retryable=False) from exc


def validate_model_ready(settings: Settings, model: str | None = None) -> None:
    """回合启动前快速校验当前模型的来源与 API key，避免进入耗时的准备与「思考中」状态。"""
    route = resolve_model(settings, model or settings.model)
    _require_provider_key(route.provider)


def is_model_configured(settings: Settings, model: str | None = None) -> bool:
    """当前模型的来源是否已启用且具备可用 API key（用于界面引导，不抛异常）。"""
    try:
        validate_model_ready(settings, model)
        return True
    except LLMError:
        return False


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """一次模型调用的 Token 用量。"""

    prompt_tokens: int = 0  # 输入（提示词 + 历史）消耗
    completion_tokens: int = 0  # 输出（模型生成）消耗
    total_tokens: int = 0  # 两者之和
    cached_tokens: int = 0  # 输入里命中服务端前缀缓存的部分（prompt_tokens_details）
    reasoning_tokens: int = 0  # 输出里推理/思考的部分（completion_tokens_details）
    cache_reported: bool = False  # 区分服务端明确上报（含 0 命中）与未上报缓存字段
    # None 表示单次调用，按 cache_reported 推导；汇总时记录实际覆盖的输入 token。
    cache_observed_prompt_tokens: int | None = field(default=None, compare=False)
    # None 表示未观测到缓存写入字段；0 表示明确观测为零写入；>0 表示写入前缀缓存的 token 数。
    cache_write_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    cache_write_observed_prompt_tokens: int | None = field(default=None, compare=False)

    @property
    def observed_cache_prompt_tokens(self) -> int:
        if self.cache_observed_prompt_tokens is not None:
            return min(max(self.cache_observed_prompt_tokens, 0), max(self.prompt_tokens, 0))
        return max(self.prompt_tokens, 0) if self.cache_reported or self.cached_tokens > 0 else 0

    @property
    def observed_cache_write_prompt_tokens(self) -> int:
        if self.cache_write_observed_prompt_tokens is not None:
            return min(max(self.cache_write_observed_prompt_tokens, 0), max(self.prompt_tokens, 0))
        return max(self.prompt_tokens, 0) if self.cache_write_tokens is not None else 0

    @property
    def cache_coverage(self) -> float | None:
        return (
            self.observed_cache_prompt_tokens / self.prompt_tokens
            if self.prompt_tokens > 0
            else None
        )

    @property
    def cache_write_coverage(self) -> float | None:
        return (
            self.observed_cache_write_prompt_tokens / self.prompt_tokens
            if self.prompt_tokens > 0
            else None
        )

    @property
    def observed_cache_hit_rate(self) -> float | None:
        covered = self.observed_cache_prompt_tokens
        return min(1.0, max(0.0, self.cached_tokens / covered)) if covered else None

    @staticmethod
    def _add_optional_int(a: int | None, b: int | None) -> int | None:
        if a is None and b is None:
            return None
        return (a or 0) + (b or 0)

    def __add__(self, other: TokenUsage) -> TokenUsage:
        """两个用量相加，用来累计会话总量。"""
        total_cached = self.cached_tokens + other.cached_tokens
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cached_tokens=total_cached,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cache_reported=self.cache_reported or other.cache_reported or total_cached > 0,
            cache_observed_prompt_tokens=(
                self.observed_cache_prompt_tokens + other.observed_cache_prompt_tokens
            ),
            cache_write_tokens=self._add_optional_int(
                self.cache_write_tokens, other.cache_write_tokens
            ),
            cache_write_5m_tokens=self._add_optional_int(
                self.cache_write_5m_tokens, other.cache_write_5m_tokens
            ),
            cache_write_1h_tokens=self._add_optional_int(
                self.cache_write_1h_tokens, other.cache_write_1h_tokens
            ),
            cache_write_observed_prompt_tokens=(
                self.observed_cache_write_prompt_tokens + other.observed_cache_write_prompt_tokens
            ),
        )

    @property
    def cache_hit_rate(self) -> float | None:
        """输入 token 的缓存命中率；无输入或服务端未上报缓存字段时为 None。"""
        if self.prompt_tokens <= 0:
            return None
        if self.observed_cache_prompt_tokens != self.prompt_tokens:
            return None
        return self.observed_cache_hit_rate

    @property
    def uncached_tokens(self) -> int:
        """未命中输入（含缓存写入），保留原有观测口径。"""
        return max(0, self.prompt_tokens - max(0, self.cached_tokens))

    @property
    def ordinary_input_tokens(self) -> int:
        """互斥计价的普通输入，不含缓存读取和已观测写入。"""
        return max(0, self.uncached_tokens - max(0, self.cache_write_tokens or 0))

    def cache_write_price_known(self, price: ModelPrice) -> bool:
        """未知/矛盾的写入计量或价格不能用于预算授权。"""
        total = self.cache_write_tokens
        w5 = self.cache_write_5m_tokens or 0
        w1 = self.cache_write_1h_tokens or 0
        if (
            self.cache_write_observed_prompt_tokens is not None
            and total is not None
            and self.observed_cache_write_prompt_tokens != max(self.prompt_tokens, 0)
        ):
            return False
        if total is None:
            return not (
                w5
                or w1
                or any(
                    v is not None
                    for v in (
                        price.cache_write_per_million,
                        price.cache_write_5m_per_million,
                        price.cache_write_1h_per_million,
                    )
                )
            )
        if not (0 <= total <= self.uncached_tokens and w5 >= 0 and w1 >= 0 and w5 + w1 <= total):
            return False
        generic = price.cache_write_per_million
        rates = (
            (
                w5,
                price.cache_write_5m_per_million
                if price.cache_write_5m_per_million is not None
                else generic,
            ),
            (
                w1,
                price.cache_write_1h_per_million
                if price.cache_write_1h_per_million is not None
                else generic,
            ),
            (total - w5 - w1, generic),
        )
        return all(n == 0 or (r is not None and math.isfinite(r) and r >= 0) for n, r in rates)


@dataclass(frozen=True, slots=True)
class UsageSample:
    """单次模型调用的用量、缓存与速率采样（持久化在会话 JSONL 中）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    duration_ms: int | None = None
    ttft_ms: int | None = None
    generation_ms: int | None = None
    model: str | None = None
    purpose: str = "main"
    at: str | None = None
    cache_reported: bool = False

    cache_observed_prompt_tokens: int | None = field(default=None, compare=False)
    cache_write_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    cache_write_observed_prompt_tokens: int | None = field(default=None, compare=False)

    @property
    def observed_cache_prompt_tokens(self) -> int:
        if self.cache_observed_prompt_tokens is not None:
            return min(max(self.cache_observed_prompt_tokens, 0), max(self.prompt_tokens, 0))
        return max(self.prompt_tokens, 0) if self.cache_reported or self.cached_tokens > 0 else 0

    @property
    def uncached_tokens(self) -> int:
        prompt = max(self.prompt_tokens, 0)
        cached = min(max(self.cached_tokens, 0), prompt)
        return prompt - cached

    @property
    def cache_hit_rate(self) -> float | None:
        if self.prompt_tokens <= 0:
            return None
        if self.observed_cache_prompt_tokens != self.prompt_tokens:
            return None
        return min(1.0, max(0.0, self.cached_tokens / self.prompt_tokens))

    @property
    def tok_per_s(self) -> float | None:
        """生成吞吐（tok/s）：优先按流式生成窗口计算，无流式窗口时退回总耗时。"""
        if self.completion_tokens <= 0:
            return None
        window_ms = self.generation_ms
        if window_ms is None or window_ms < 50:
            window_ms = self.duration_ms
        if window_ms is None or window_ms < 50:
            return None
        return self.completion_tokens / (window_ms / 1000.0)

    @property
    def e2e_tok_per_s(self) -> float | None:
        """端到端输出吞吐（含首字等待）。"""
        if self.completion_tokens <= 0 or self.duration_ms is None or self.duration_ms < 50:
            return None
        return self.completion_tokens / (self.duration_ms / 1000.0)


def _parse_usage(raw: Any) -> TokenUsage:
    """解析 OpenAI 兼容的 usage；缓存/推理明细不同服务商位置不一，取得到就记。"""
    return _merge_stream_usage(None, raw)


def _merge_stream_usage(prev: TokenUsage | None, raw: Any) -> TokenUsage:
    """合并同一次流式调用中的多个 usage 分块：区分 None/缺省与真实 0，不覆盖已知字段。"""
    prompt_details = getattr(raw, "prompt_tokens_details", None)
    completion_details = getattr(raw, "completion_tokens_details", None)
    raw_prompt = getattr(raw, "prompt_tokens", None)
    raw_completion = getattr(raw, "completion_tokens", None)
    raw_total = getattr(raw, "total_tokens", None)
    raw_cached = getattr(prompt_details, "cached_tokens", None)
    if raw_cached is None:  # DeepSeek 等：prompt_cache_hit_tokens
        raw_cached = getattr(raw, "prompt_cache_hit_tokens", None)
    raw_reasoning = getattr(completion_details, "reasoning_tokens", None)
    raw_cache_write = getattr(raw, "cache_creation_input_tokens", None)
    if raw_cache_write is None:
        raw_cache_write = getattr(prompt_details, "cache_write_tokens", None)

    if prev is None:
        return TokenUsage(
            prompt_tokens=int(raw_prompt) if raw_prompt is not None else 0,
            completion_tokens=int(raw_completion) if raw_completion is not None else 0,
            total_tokens=int(raw_total) if raw_total is not None else 0,
            cached_tokens=int(raw_cached) if raw_cached is not None else 0,
            reasoning_tokens=int(raw_reasoning) if raw_reasoning is not None else 0,
            cache_reported=raw_cached is not None,
            cache_write_tokens=int(raw_cache_write) if raw_cache_write is not None else None,
        )

    prompt = int(raw_prompt) if raw_prompt is not None else prev.prompt_tokens
    completion = int(raw_completion) if raw_completion is not None else prev.completion_tokens
    total = int(raw_total) if raw_total is not None else prev.total_tokens
    if raw_cached is not None:
        cached = int(raw_cached)
        cache_reported = True
    else:
        cached = prev.cached_tokens
        cache_reported = prev.cache_reported
    reasoning = int(raw_reasoning) if raw_reasoning is not None else prev.reasoning_tokens
    cache_write = int(raw_cache_write) if raw_cache_write is not None else prev.cache_write_tokens
    return TokenUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        cached_tokens=cached,
        reasoning_tokens=reasoning,
        cache_reported=cache_reported,
        cache_write_tokens=cache_write,
    )


class _ToolCallStreamAssembler:
    """OpenAI 兼容流式 tool_calls 严格组装器（0034 F7-B）。"""

    _MAX_ARGS_CHARS = 4 * 1024 * 1024

    def __init__(self, tools: Sequence[Any] | None = None) -> None:
        self._slots: dict[int, _PendingToolCall] = {}
        self._id_to_index: dict[str, int] = {}
        self._known_names: set[str] = set()
        for tool in tools or ():
            fn = tool.get("function") if isinstance(tool, dict) else None
            name = (fn or {}).get("name") if isinstance(fn, dict) else None
            if isinstance(name, str) and name:
                self._known_names.add(name)

    def _next_free_index(self) -> int:
        idx = 0
        while idx in self._slots:
            idx += 1
        return idx

    def feed(self, delta_call: Any) -> int:
        raw_index = getattr(delta_call, "index", None)
        call_id = getattr(delta_call, "id", None) or None

        if raw_index is not None:
            try:
                idx = int(raw_index)
            except (TypeError, ValueError) as exc:
                raise LLMError(
                    f"工具调用分片 index 非法：{raw_index!r}",
                    kind="stream_protocol",
                    retryable=False,
                ) from exc
        elif call_id is not None and call_id in self._id_to_index:
            idx = self._id_to_index[call_id]
        elif call_id is not None:
            idx = self._next_free_index()
        elif len(self._slots) == 1:
            idx = next(iter(self._slots))
        else:
            raise LLMError(
                "工具调用分片缺少 index 且无法唯一匹配已有槽位",
                kind="stream_protocol",
                retryable=False,
            )

        slot = self._slots.setdefault(idx, _PendingToolCall())
        if call_id is not None:
            if slot.id and slot.id != call_id:
                raise LLMError(
                    f"工具调用槽位 {idx} 出现冲突的 call_id（{slot.id} vs {call_id}）",
                    kind="stream_protocol",
                    retryable=False,
                )
            slot.id = call_id
            self._id_to_index[call_id] = idx

        function = getattr(delta_call, "function", None)
        if function is not None:
            fname = getattr(function, "name", None)
            if fname:
                if not slot.name:
                    slot.name = fname
                elif fname == slot.name:
                    # 兼容部分网关在每个分片重复发送完整工具名；仅在拼接结果不是合法工具名前缀时去重
                    combined = slot.name + fname
                    is_legit_prefix = bool(self._known_names) and any(
                        n.startswith(combined) for n in self._known_names
                    )
                    if not is_legit_prefix:
                        pass
                    else:
                        slot.name = combined
                else:
                    slot.name += fname
            fargs = getattr(function, "arguments", None)
            if fargs:
                current_len = sum(len(part) for part in slot.arguments)
                if current_len + len(fargs) > self._MAX_ARGS_CHARS:
                    raise LLMError(
                        f"工具调用 {slot.name or idx} 参数体积超过上限",
                        kind="stream_protocol",
                        retryable=False,
                    )
                slot.arguments.append(fargs)
        return idx

    def finalize(self) -> list[ToolCall]:
        tool_calls: list[ToolCall] = []
        seen_ids: set[str] = set()
        for index in sorted(self._slots):
            part = self._slots[index]
            call_id = part.id or f"call_{index}"
            if call_id in seen_ids:
                raise LLMError(
                    f"工具调用列表存在重复 call_id：{call_id}",
                    kind="stream_protocol",
                    retryable=False,
                )
            seen_ids.add(call_id)
            arguments = "".join(part.arguments)
            try:
                parsed = json.loads(arguments)
            except (json.JSONDecodeError, TypeError) as exc:
                raise LLMError(
                    "工具调用参数 JSON 不完整或无效，未交付工具执行",
                    kind="stream_drop",
                    retryable=True,
                    recoverable=True,
                ) from exc
            if not part.name or not isinstance(parsed, dict):
                raise LLMError(
                    "工具调用缺少名称或参数不是 JSON 对象",
                    kind="stream_protocol",
                    retryable=False,
                )
            tool_calls.append(ToolCall(id=call_id, name=part.name, arguments=arguments))
        return tool_calls


@dataclass(frozen=True, slots=True)
class ToolCall:
    """模型请求执行一次工具调用；arguments 是原始 JSON 字符串。"""

    id: str  # 唯一标识，工具结果要用它对应回这次调用
    name: str  # 工具名，例如 read_file
    arguments: str  # 参数 JSON 字符串，例如 {"path": "a.txt"}


@dataclass(slots=True)
class AssistantTurn:
    """一轮完整的模型回复：可能只有文本，也可能包含工具调用请求。"""

    content: str  # 这一轮模型输出的文本（没有时为空串）
    tool_calls: list[ToolCall] = field(default_factory=list)  # 要调用的工具列表
    # 推理模型（DeepSeek-R1、Qwen 等）的思考过程；只用于展示/日志，不回传给模型
    reasoning: str = ""
    # 服务端实际返回的模型标识。只用于展示，不回传到上下文。
    response_model: str = field(default="", compare=False)
    # Ephemeral model text and capability for consumers of a formatted response.
    # Kept off repr/equality, never serialized into canonical session messages.
    _privacy_model_content: str | None = field(default=None, repr=False, compare=False)
    _privacy_restore_text: Callable[[str], str] | None = field(
        default=None, repr=False, compare=False
    )

    @property
    def parser_content(self) -> str:
        """Model-authored syntax for consumers which interpret control fields."""
        return self.content if self._privacy_model_content is None else self._privacy_model_content

    def restore_text_value(self, text: str) -> str:
        """Restore a caller-validated local display value, not parser syntax or tool arguments."""
        restore = self._privacy_restore_text
        return text if restore is None else restore(text)


@dataclass(frozen=True, slots=True)
class TextDelta:
    """流式文本的一小段：模型每生成一段，就产生一个这个事件。"""

    text: str


@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    """推理模型思考过程（``reasoning_content``）的一小段；不进入会话历史。"""

    text: str


@dataclass(frozen=True, slots=True)
class ToolCallDelta:
    """流式工具调用参数开始到达的时机标记（用于精确切分思考与生成耗时）。"""

    index: int = 0


@dataclass(frozen=True, slots=True)
class TurnComplete:
    """一轮回复结束的事件，turn 是拼装完整的回复，usage 是本次用量（可能为空）。"""

    turn: AssistantTurn
    usage: TokenUsage | None = None
    finish_reason: str | None = None
    retry_count: int = 0
    retry_backoff_ms: int = 0
    param_fallback_count: int = 0
    retry_reasons: tuple[str, ...] = ()


_FINISH_REASON_MAP: dict[str, str] = {
    "stop": "stop",
    "end_turn": "stop",
    "stop_sequence": "stop",
    "completed": "stop",
    "tool_calls": "tool_calls",
    "tool_use": "tool_calls",
    "function_call": "tool_calls",
    "length": "length",
    "max_tokens": "length",
    "max_output_tokens": "length",
    "content_filter": "content_filter",
    "safety": "content_filter",
    "recitation": "content_filter",
    "blocklist": "content_filter",
    "prohibited_content": "content_filter",
    "refusal": "refusal",
}


def normalize_finish_reason(raw: str | None) -> str | None:
    """将各协议结束原因规范化到封闭值集合；空串或 None 返回 None。"""
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower()
    if not key:
        return None
    return _FINISH_REASON_MAP.get(key, key)


@dataclass
class _HttpRetryTracker:
    """单次逻辑 HTTP 请求内，通过 httpx event_hooks 统计 SDK 内部重试次数与退避时长。"""

    requests: int = 0
    last_response_mono: float | None = None
    backoff_ms: int = 0
    on_request: Callable[[Any], None] | None = None
    on_response: Callable[[bool], None] | None = None
    responses: int = 0


_HTTP_RETRY_TRACKER: contextvars.ContextVar[_HttpRetryTracker | None] = contextvars.ContextVar(
    "xsgent_llm_http_retry_tracker",
    default=None,
)


async def _on_http_request(_request: Any) -> None:
    tracker = _HTTP_RETRY_TRACKER.get()
    if tracker is None:
        return
    now = time.monotonic()
    if tracker.requests > 0 and tracker.last_response_mono is not None:
        tracker.backoff_ms += max(0, round((now - tracker.last_response_mono) * 1000))
    tracker.requests += 1
    if tracker.on_request is not None:
        tracker.on_request(_request)


async def _on_http_response(_response: Any) -> None:
    tracker = _HTTP_RETRY_TRACKER.get()
    if tracker is None:
        return
    tracker.last_response_mono = time.monotonic()
    tracker.responses += 1
    if tracker.on_response is not None:
        tracker.on_response(200 <= _response.status_code < 300)


# 一轮流式回复可能产出的事件类型
StreamEvent = TextDelta | ReasoningDelta | ToolCallDelta | TurnComplete


_OUTPUT_LIMIT_HINT = re.compile(
    r"max[_\s-](?:output[_\s-])?(?:completion[_\s-])?tokens",
    re.IGNORECASE,
)
_OUTPUT_LIMIT_NUMBER = re.compile(
    r"(?:<=|at most|maximum(?: of)?|limit(?: of| is)?|exceeds?|up to|"
    r"less than or equal to)\s*(\d{3,6})",
    re.IGNORECASE,
)


def _suggest_lower_output_tokens(message: str, current: int | None) -> int | None:
    """当服务端报错提示 max_tokens/max_output_tokens 超出模型上限时，计算可重试的更小上限。"""
    if not _OUTPUT_LIMIT_HINT.search(message):
        return None
    match = _OUTPUT_LIMIT_NUMBER.search(message)
    if match:
        limit = int(match.group(1))
        if limit >= 256 and (current is None or limit < current):
            return limit
    if current is not None and current > 1024:
        return max(1024, current // 2)
    return None


def _preprocess_message_images(
    messages: list[ChatCompletionMessageParam],
) -> list[ChatCompletionMessageParam]:
    """仅在消息含 data URI 图片时做长截图/超大图片预处理；纯文本对话零拷贝。"""
    has_image = any(
        isinstance(msg.get("content"), list)
        and any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for part in msg["content"]  # type: ignore[union-attr]
        )
        for msg in messages
    )
    if not has_image:
        return messages
    from xsgent.protocols._convert import normalize_image_data_uri

    result: list[ChatCompletionMessageParam] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            continue
        new_parts: list[Any] = []
        changed = False
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                image = part.get("image_url")
                url = image.get("url") if isinstance(image, dict) else None
                if isinstance(url, str) and url.startswith("data:"):
                    fixed = normalize_image_data_uri(url)
                    if fixed != url:
                        changed = True
                        new_image = {**image, "url": fixed} if isinstance(image, dict) else fixed
                        new_parts.append({**part, "image_url": new_image})
                        continue
            new_parts.append(part)
        if changed:
            copied = cast(dict[str, Any], dict(msg))
            copied["content"] = new_parts
            result.append(cast("ChatCompletionMessageParam", copied))
        else:
            result.append(msg)
    return result


_FALLBACK_TOOL_RESULT_MESSAGE = (
    "中断恢复：未记录到工具结果。若该操作可能已产生实际效果，请先检查目标状态，避免重复执行。"
)


def _ensure_tool_calls_paired(
    messages: list[ChatCompletionMessageParam],
) -> list[ChatCompletionMessageParam]:
    """发送前兜底配对（L0 纯函数）：确保每条 assistant(tool_calls) 紧随完整 tool 结果。"""
    n = len(messages)
    idx = 0
    out: list[ChatCompletionMessageParam] | None = None
    while idx < n:
        msg = messages[idx]
        raw_msg = cast(dict[str, Any], msg)
        raw_calls = raw_msg.get("tool_calls") if raw_msg.get("role") == "assistant" else None
        if not isinstance(raw_calls, list) or not raw_calls:
            if out is not None:
                out.append(msg)
            idx += 1
            continue
        call_ids = [
            cid
            for item in raw_calls
            if isinstance(item, dict) and isinstance((cid := item.get("id")), str) and cid
        ]
        end = idx + 1
        seen_ids: set[str] = set()
        while end < n and cast(dict[str, Any], messages[end]).get("role") == "tool":
            tid = cast(dict[str, Any], messages[end]).get("tool_call_id")
            if isinstance(tid, str) and tid:
                seen_ids.add(tid)
            end += 1
        missing = [cid for cid in call_ids if cid not in seen_ids]
        if missing:
            if out is None:
                out = list(messages[:idx])
            out.extend(messages[idx:end])
            for cid in missing:
                out.append(
                    cast(
                        "ChatCompletionMessageParam",
                        {
                            "role": "tool",
                            "tool_call_id": cid,
                            "content": _FALLBACK_TOOL_RESULT_MESSAGE,
                        },
                    )
                )
        elif out is not None:
            out.extend(messages[idx:end])
        idx = end
    return messages if out is None else out


class _StreamInterrupted(Exception):
    """流读到一半出错：带上转换好的 LLMError 和原始 SDK 异常，供重试判断。"""

    def __init__(self, error: LLMError, cause: Exception) -> None:
        super().__init__(str(error))
        self.error = error
        self.cause = cause


def _retry_reason_for_error(exc: BaseException, *, stream_drop: bool = False) -> str:
    """将重试原因规范化为封闭短标签（429 / 5xx / timeout / stream_drop / network）。"""
    status = getattr(exc, "status_code", None)
    if status is None and exc.__cause__ is not None:
        status = getattr(exc.__cause__, "status_code", None)
    if status == 429:
        return "429"
    if isinstance(status, int) and status >= 500:
        return "5xx"
    if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
        return "timeout"
    if exc.__cause__ is not None and (
        isinstance(exc.__cause__, TimeoutError) or "timeout" in type(exc.__cause__).__name__.lower()
    ):
        return "timeout"
    return "stream_drop" if stream_drop else "network"


def _is_retryable(exc: Exception) -> bool:
    """连接中断、超时、限流与 5xx 可以重试；4xx（参数/鉴权错误）不重试。"""
    if classify_error(exc) is ErrorKind.RETRYABLE:
        return True
    # 协议适配器读流时连接断开：原始异常是 HTTP 库的传输错误（类名里不一定带 connection）
    cause = exc.__cause__
    return (
        getattr(exc, "status_code", None) is None
        and cause is not None
        and type(cause).__module__.split(".")[0] == "httpx2"
        and not hasattr(cause, "response")
    )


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


def _retry_after_seconds(source: Any) -> float | None:
    """从响应/异常里读数值型 Retry-After（秒）；缺省或非法返回 None。"""
    headers = getattr(source, "headers", None)
    if headers is None:
        response = getattr(source, "response", None)
        headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _error_info_from_cause(cause: BaseException, *, stream_drop: bool = False) -> ErrorInfo:
    status = getattr(cause, "status_code", None)
    if status is None:
        response = getattr(cause, "response", None)
        if response is not None:
            status = getattr(response, "status_code", None)
    retryable = getattr(cause, "retryable", None)
    if retryable is None and isinstance(cause, Exception):
        with contextlib.suppress(Exception):
            retryable = _is_retryable(cause)
    retry_after = _retry_after_seconds(cause)
    if stream_drop:
        return ErrorInfo("stream_drop", True, status, retry_after)
    return classify_request_error(
        status if isinstance(status, int) else None,
        retryable=retryable,
        retry_after=retry_after,
    )


def _error_info_from_llm_error(exc: LLMError) -> ErrorInfo:
    if exc.kind == "user_cancel":
        return ErrorInfo("user_cancel", False, exc.status_code, exc.retry_after)
    if exc.status_code is not None or exc.retryable is not None or exc.kind is not None:
        return classify_request_error(
            exc.status_code,
            retryable=exc.retryable,
            kind=exc.kind,
            retry_after=exc.retry_after,
        )
    cause = exc.__cause__
    if isinstance(cause, BaseException):
        return _error_info_from_cause(cause)
    return ErrorInfo("non_retryable", False)


class _GuardTerminated(Exception):
    """请求守卫到期/无进展终止（可恢复状态，保留已收片段）。"""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def _guard_message(kind: str) -> str:
    if kind == "branch_deadline":
        return "模型请求超过分支剩余期限，已返回可恢复状态（已保留已收片段）"
    if kind == "absolute_cap":
        return "模型请求达到单步绝对上限，已返回可恢复状态（已保留已收片段）"
    if kind == "no_progress":
        return "模型请求长时间无有效进展，已返回可恢复状态（已保留已收片段）"
    return f"模型请求被终止：{kind}"


_EFFORT_UNSET = object()
_CALL_REASONING_EFFORT: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "xsgent_llm_call_reasoning_effort", default=_EFFORT_UNSET
)


@dataclass(frozen=True)
class _RequestOptions:
    """一次模型请求的不可变配置快照，不跨流共享可变路由或重试开关。"""

    settings: Settings
    route: ModelRoute
    effort: str | None
    sdk_retries_disabled: bool = False
    request_id: str = field(default_factory=lambda: "req_" + uuid.uuid4().hex)
    preserve_model_text: bool = False  # local schema validation; not a wire parameter
    observation: RequestObservation = field(default_factory=RequestObservation, compare=False)


class BudgetLimitError(LLMError):
    """本次任务预算已耗尽或账目无法确认。"""

    error_code = "BUDGET_EXCEEDED"


@dataclass(frozen=True)
class SpendReservation:
    """An opaque, single-use quote for a verified worst-case request cost."""

    reservation_id: str
    upper_cost_usd: float
    price: ModelPrice


@dataclass
class SpendBudget:
    """单账本：默认串行事后熔断；可信上界的预留/对账原语仅供受控调用方接入。

    这里不把字符估算或默认输出 token 数当作硬上界。所有预留、发送标志及结算
    属于同一事件循环；未证明路线/逐次价格/输出上限前，正常 LLM 请求保持串行。
    """

    limit: float
    cost_of: Callable[[TokenUsage, ModelPrice], float]
    fallback_price: ModelPrice | None = None
    spent: float = 0.0
    unknown: bool = False
    unknown_reason: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _outstanding: dict[str, tuple[SpendReservation, bool]] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    on_admission_event: Callable[[dict[str, Any]], None] | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    admission_events: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)

    @property
    def reserved(self) -> float:
        return sum(quote.upper_cost_usd for quote, _sent in self._outstanding.values())

    def _emit_admission_event(self, payload: dict[str, Any]) -> None:
        # 生产事件进入已有会话日志，不保留第二份无限增长的内存账本。
        if self.on_admission_event is None:
            self.admission_events.append(payload)
        else:
            with contextlib.suppress(Exception):
                self.on_admission_event(payload)

    def _wake_waiters(self) -> None:
        # Rotate the event synchronously: no notification tasks or lost wake-up
        # when a reconcile/finalizer runs while another task is waiting.
        wake, self._changed = self._changed, asyncio.Event()
        wake.set()

    @contextlib.asynccontextmanager
    async def serial_admission(
        self,
        *,
        unit_id: str | None = None,
        call_id: str | None = None,
        parent_span_id: str | None = None,
        wait_reason: str = "spend_budget_serial_admission",
        model: str | None = None,
    ) -> AsyncIterator[None]:
        """Unknown upper bound: preserve serialization even with future reserved calls."""
        ctx_unit = ACTIVE_EXECUTION_UNIT.get() or {}
        eff_unit = unit_id or ctx_unit.get("unit_id") or "root"
        eff_parent = parent_span_id or ctx_unit.get("parent_span_id")
        wait_start_mono = time.monotonic()
        recorded = False
        try:
            while True:
                async with self.lock:
                    self.ensure_available()
                    if not self._outstanding:
                        acquired_mono = time.monotonic()
                        wait_ms = round((acquired_mono - wait_start_mono) * 1000.0, 3)
                        outcome = "settled"
                        try:
                            yield
                        except (asyncio.CancelledError, GeneratorExit):
                            outcome = "cancelled"
                            raise
                        except TimeoutError:
                            outcome = "timeout"
                            raise
                        except Exception:
                            outcome = "error"
                            raise
                        finally:
                            released_mono = time.monotonic()
                            held_ms = round((released_mono - acquired_mono) * 1000.0, 3)
                            if outcome == "settled" and self.unknown:
                                outcome = "unknown"
                            recorded = True
                            self._emit_admission_event(
                                {
                                    "kind": "budget_wait",
                                    "unit_id": eff_unit,
                                    "call_id": call_id,
                                    "parent_span_id": eff_parent,
                                    "wait_reason": wait_reason,
                                    "wait_start_mono": wait_start_mono,
                                    "acquired_mono": acquired_mono,
                                    "released_mono": released_mono,
                                    "wait_ms": wait_ms,
                                    "held_ms": held_ms,
                                    "outcome": outcome,
                                    "budget_spent_usd": round(self.spent, 6),
                                    "budget_limit_usd": round(self.limit, 6),
                                    "budget_unknown": self.unknown,
                                    "budget_unknown_reason": self.unknown_reason,
                                    "model": model,
                                }
                            )
                        return
                    changed = self._changed
                await changed.wait()
        except asyncio.CancelledError:
            if not recorded:
                cancel_mono = time.monotonic()
                self._emit_admission_event(
                    {
                        "kind": "budget_wait",
                        "unit_id": eff_unit,
                        "call_id": call_id,
                        "parent_span_id": eff_parent,
                        "wait_reason": wait_reason,
                        "wait_start_mono": wait_start_mono,
                        "acquired_mono": None,
                        "released_mono": cancel_mono,
                        "wait_ms": round((cancel_mono - wait_start_mono) * 1000.0, 3),
                        "held_ms": 0.0,
                        "outcome": "cancelled",
                        "budget_spent_usd": round(self.spent, 6),
                        "budget_limit_usd": round(self.limit, 6),
                        "budget_unknown": self.unknown,
                        "budget_unknown_reason": self.unknown_reason,
                        "model": model,
                    }
                )
            raise
        except BudgetLimitError:
            if not recorded:
                err_mono = time.monotonic()
                self._emit_admission_event(
                    {
                        "kind": "budget_wait",
                        "unit_id": eff_unit,
                        "call_id": call_id,
                        "parent_span_id": eff_parent,
                        "wait_reason": wait_reason,
                        "wait_start_mono": wait_start_mono,
                        "acquired_mono": None,
                        "released_mono": err_mono,
                        "wait_ms": round((err_mono - wait_start_mono) * 1000.0, 3),
                        "held_ms": 0.0,
                        "outcome": "unknown" if self.unknown else "error",
                        "budget_spent_usd": round(self.spent, 6),
                        "budget_limit_usd": round(self.limit, 6),
                        "budget_unknown": self.unknown,
                        "budget_unknown_reason": self.unknown_reason,
                        "model": model,
                    }
                )
            raise

    @contextlib.asynccontextmanager
    async def verified_reservation(
        self, *, upper_cost_usd: float, price: ModelPrice
    ) -> AsyncIterator[SpendReservation]:
        """Only for an internally verified bound covering all physical attempts.

        Call mark_sent() immediately at the actual send boundary; settle() with
        complete usage after the request. Leaving without settlement releases
        the reservation, and a possibly sent request marks usage unknown.
        A caller cannot infer such a bound from an estimated tokenizer count.
        """
        if not math.isfinite(upper_cost_usd) or upper_cost_usd < 0:
            raise ValueError("费用预留必须为有限非负的已验证上限")
        self.price_for(price.model, price)
        while True:
            async with self.lock:
                self.ensure_available()
                if self.spent + upper_cost_usd > self.limit:
                    raise BudgetLimitError(self.message())
                if self.spent + self.reserved + upper_cost_usd <= self.limit:
                    quote = SpendReservation(uuid.uuid4().hex, upper_cost_usd, price)
                    self._outstanding[quote.reservation_id] = (quote, False)
                    break
                changed = self._changed
            await changed.wait()
        try:
            yield quote
        finally:
            self.settle(quote, usage=None)

    def mark_sent(self, quote: SpendReservation) -> None:
        """Recheck before a physical send; unknown/overcommitted budgets fail closed."""
        current = self._outstanding.get(quote.reservation_id)
        if current is None or current[0] is not quote or current[1]:
            raise ValueError("费用预留不存在、已发出或已结算")
        self.ensure_available()
        if self.spent + self.reserved > self.limit:
            raise BudgetLimitError(self.message())
        self._outstanding[quote.reservation_id] = (quote, True)

    def settle(self, quote: SpendReservation, *, usage: TokenUsage | None) -> bool:
        """Idempotent settlement; a missing pre-send usage is not a billable unknown."""
        current = self._outstanding.get(quote.reservation_id)
        if current is None or current[0] is not quote:
            return False
        _, sent = current
        if not sent and usage is not None:
            raise ValueError("未发送请求不得提交真实计量")
        del self._outstanding[quote.reservation_id]
        try:
            if sent:
                pre = self.spent
                if usage is not None and (
                    min(
                        usage.prompt_tokens,
                        usage.completion_tokens,
                        usage.total_tokens,
                        usage.cached_tokens,
                        usage.reasoning_tokens,
                    )
                    < 0
                    or usage.cached_tokens > usage.prompt_tokens
                ):
                    usage = None
                self.charge(usage, quote.price)
                # Still account the actual bill when a supposed bound fails.
                # Block new sends rather than claiming the reservation was sufficient.
                if self.spent - pre > quote.upper_cost_usd + 1e-12:
                    self.unknown = True
                    self.unknown_reason = self.unknown_reason or "reservation_bound_exceeded"
        finally:
            self._wake_waiters()
        return True

    def price_for(self, model: str | None, candidate: ModelPrice | None) -> ModelPrice:
        price = candidate
        if (
            price is None
            and self.fallback_price is not None
            and (model is None or model == self.fallback_price.model)
        ):
            price = self.fallback_price
        if (
            price is None
            or price.currency.upper() != "USD"
            or not all(
                math.isfinite(rate) and rate >= 0
                for rate in (
                    price.input_per_million,
                    price.output_per_million,
                    price.cached_input_per_million
                    if price.cached_input_per_million is not None
                    else 0.0,
                    price.cache_write_per_million
                    if price.cache_write_per_million is not None
                    else 0.0,
                    price.cache_write_5m_per_million
                    if price.cache_write_5m_per_million is not None
                    else 0.0,
                    price.cache_write_1h_per_million
                    if price.cache_write_1h_per_million is not None
                    else 0.0,
                )
            )
        ):
            self.unknown = True
            self.unknown_reason = self.unknown_reason or "price_unavailable"
            self._wake_waiters()
            raise BudgetLimitError(f"模型 {model or '未知'} 缺少有效 USD 价格，停止预算受控请求")
        return price

    def ensure_available(self) -> None:
        if self.unknown or self.spent >= self.limit:
            raise BudgetLimitError(self.message())

    def charge(self, usage: TokenUsage | None, price: ModelPrice) -> None:
        if usage is None or not usage.cache_write_price_known(price):
            self.unknown = True
            self.unknown_reason = self.unknown_reason or "usage_or_cache_price_unavailable"
            self._wake_waiters()
            return
        try:
            cost = self.cost_of(usage, price)
            if not math.isfinite(cost) or cost < 0:
                raise BudgetLimitError("模型费用无法可信结算")
            self.spent += cost
        except Exception:
            self.unknown = True
            self.unknown_reason = self.unknown_reason or "charge_error"
            self._wake_waiters()
            raise

    def message(self) -> str:
        return f"本次运行费用熔断阈值 ${self.limit:.4f}（已知费用 ${self.spent:.4f}）" + (
            "；存在无法计价的请求，停止继续调用。" if self.unknown else "，停止继续调用。"
        )


ACTIVE_SPEND_BUDGET: contextvars.ContextVar[SpendBudget | None] = contextvars.ContextVar(
    "xsgent_active_spend_budget",
    default=None,
)

ACTIVE_EXECUTION_UNIT: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "xsgent_active_execution_unit",
    default=None,
)



def _observed_usage(u: TokenUsage | None) -> dict[str, int] | None:
    if u is None:
        return None
    usage_payload: dict[str, int] = {
        "prompt_tokens": u.prompt_tokens,
        "completion_tokens": u.completion_tokens,
        "total_tokens": u.total_tokens,
        "cached_tokens": u.cached_tokens,
        "reasoning_tokens": u.reasoning_tokens,
        "cache_observed_prompt_tokens": u.observed_cache_prompt_tokens,
    }
    if u.cache_write_tokens is not None:
        usage_payload["cache_write_tokens"] = u.cache_write_tokens
        usage_payload["cache_write_observed_prompt_tokens"] = (
            u.observed_cache_write_prompt_tokens
        )
    if u.cache_write_5m_tokens is not None:
        usage_payload["cache_write_5m_tokens"] = u.cache_write_5m_tokens
    if u.cache_write_1h_tokens is not None:
        usage_payload["cache_write_1h_tokens"] = u.cache_write_1h_tokens
    return usage_payload


class LLM:
    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        """保存配置并创建 SDK 客户端；client 参数用于测试时注入假客户端。"""
        self._settings = settings  # 记住配置，后面每次请求都要用模型名
        # 模型名 → 来源与模型 id：默认来源是顶层 base_url / api_key，其余写作 “来源 id/模型 id”
        self._route: ModelRoute = resolve_model(settings, settings.model)
        # 协议适配器在这一回合的工具循环里要记住的东西（如 Gemini 的 thought signature）
        self._protocol_states: dict[tuple[str, str], dict[str, Any]] = {}
        # openai-chat（如 DeepSeek 思考模式）同回合工具循环内回传 reasoning_content：
        # 仅保存在内存中（按该轮首个 tool_call id 索引），不写入会话历史 .jsonl
        self._chat_reasoning: dict[str, str] = {}
        self._chat_reasoning_rejected = False
        # 部分 OpenAI 兼容网关不认识 parallel_tool_calls：首次 400 后本客户端不再发送
        self._parallel_tool_calls_rejected = False
        self._rejected_reasoning_efforts: set[str] = set()
        self._rejected_stream_options: set[tuple[str, str, str]] = set()
        # 自己创建的客户端要由自己关闭；测试注入的假客户端不归我们管
        self._owns_client = client is None
        # 测试注入的客户端直接用；真正的客户端等第一次请求时再创建（见 _api）
        self._client: AsyncOpenAI | None = client
        # 最近一次 stream_turn() 的真实传输/限流重试次数与退避毫秒数（成功与抛错前均更新）
        self._last_retry_stats: tuple[int, int] = (0, 0)
        # 最近一次 stream_turn() 的参数回退次数（与传输重试区分）
        self._last_param_fallback_count: int = 0
        # 最近一次 stream_turn() 的传输重试原因列表
        self._last_retry_reasons: tuple[str, ...] = ()
        # 设计 0030：最近一次逻辑请求的尝试明细、请求 ID 与可注入时钟
        self._last_attempts: list[dict[str, Any]] = []
        self._last_request_id: str = ""
        self._last_wire_prefix_proof: dict[str, Any] | None = None
        self._last_physical_attempts: list[dict[str, Any]] = []
        self._provider_clients: dict[tuple[Any, ...], AsyncOpenAI] = {}
        self._clock: Callable[[], float] = time.monotonic
        # 设计 0047：运行时 LLM 隐私代理作用域与最近一次请求脱敏视图（默认关闭，零开销）
        self._privacy_scope: PrivacyScope | None = None
        self._privacy_policy_override: PrivacyPolicySnapshot | None = None
        self._privacy_event_sink: Callable[[dict[str, Any]], None] | None = None
        self._last_privacy_view: RequestView | None = None

    @property
    def last_attempts(self) -> list[dict[str, Any]]:
        """最近一次逻辑调用的尝试明细（llm/attempt 事件来源）。"""
        return [dict(row) for row in self._last_attempts]

    @property
    def last_privacy_view(self) -> RequestView | None:
        """最近一次开启隐私代理时的出站脱敏视图（零原文）。"""
        return self._last_privacy_view

    def configure_privacy(
        self,
        *,
        policy: PrivacyPolicySnapshot | None = None,
        scope: PrivacyScope | None = None,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """为当前 LLM 实例绑定显式隐私代理策略、作用域或安全统计回调。"""
        if policy is not None:
            self._privacy_policy_override = policy
        if scope is not None:
            self._privacy_scope = scope
        if event_sink is not None:
            self._privacy_event_sink = event_sink

    async def _resolve_privacy_runtime(
        self,
        options: _RequestOptions,
    ) -> (
        tuple[
            PrivacyPolicySnapshot,
            PrivacyScope,
            str,
            Callable[[dict[str, Any]], None] | None,
        ]
        | None
    ):
        active = ACTIVE_PRIVACY_CONTEXT.get()
        if active is not None:
            policy = active.policy
            scope = active.scope
            call_site = active.call_site
            sink = active.event_sink or self._privacy_event_sink
        elif self._privacy_policy_override is not None:
            policy = self._privacy_policy_override
            if self._privacy_scope is None:
                try:
                    self._privacy_scope = PrivacyScope(
                        identity=load_or_create_local_user_identity()
                    )
                except PrivacyIdentityError as exc:
                    raise PrivacyProxyError(str(exc), code=exc.code) from None
            scope = self._privacy_scope
            call_site = "main_turn"
            sink = self._privacy_event_sink
        else:
            cfg = options.settings.privacy_proxy
            if not cfg.enabled:
                return None
            policy = PrivacyPolicySnapshot(
                enabled=True,
                profile=cfg.profile,
                mask_secrets=True,
                mask_project_titles=cfg.mask_project_titles,
                mask_workspaces=cfg.mask_workspaces,
                mask_paths=cfg.mask_paths,
                mask_emails=cfg.mask_emails,
                mask_urls=cfg.mask_urls,
                mask_hosts=cfg.mask_hosts,
                mask_ips=cfg.mask_ips,
                mask_private_ipv4=cfg.mask_private_ipv4,
                mask_private_ipv6=cfg.mask_private_ipv6,
                mask_link_local=cfg.mask_link_local,
                mask_cgnat=cfg.mask_cgnat,
                mask_macs=cfg.mask_macs,
                mask_ssh_identities=cfg.mask_ssh_identities,
                mask_labeled_pii=cfg.mask_labeled_pii,
                preserve_url_structure=cfg.preserve_url_structure,
                mask_custom_terms=cfg.mask_custom_terms,
                providers=tuple(cfg.providers),
                keep_safe_stats=cfg.keep_safe_stats,
                rehydrate_display_stream=cfg.rehydrate_display_stream,
            )
            # Without an explicitly bound session, never reuse a previous implicit scope,
            # while still deriving deterministic aliases from the local OS user identity.
            try:
                identity = await asyncio.to_thread(load_or_create_local_user_identity)
            except PrivacyIdentityError as exc:
                raise PrivacyProxyError(str(exc), code=exc.code) from None
            scope = PrivacyScope(identity=identity)
            call_site = "main_turn"
            sink = self._privacy_event_sink

        if not policy.enabled:
            if options.settings.privacy_proxy.enabled:
                raise PrivacyProxyError("Privacy settings and active request policy disagree")
            return None
        provider = options.route.provider
        if not policy.applies_to_provider(provider.id):
            raise PrivacyProxyError("Privacy-enabled request selected an unprotected provider")
        credential = _require_provider_key(provider)
        receiver = scope.partition(
            provider.id,
            provider.base_url,
            credential,
            provider.api,
            session_id=active.session_id if active is not None else "",
        )
        return policy, receiver, call_site, sink

    @property
    def last_request_id(self) -> str:
        """最近一次逻辑请求 ID（与 llm/attempt 一一对应）。"""
        return self._last_request_id

    @property
    def last_physical_attempts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._last_physical_attempts]

    @property
    def last_wire_prefix_proof(self) -> dict[str, Any] | None:
        """最近一次真实 outbound wire 请求的有效前缀指纹（不含明文与秘密）。"""
        return dict(self._last_wire_prefix_proof) if self._last_wire_prefix_proof else None

    @property
    def model_name(self) -> str:
        """请求使用的完整模型名，保留来源前缀。"""
        return self._settings.model

    @property
    def context_window(self) -> int | None:
        """目录已知的真实模型上下文窗口；未上报时不猜测。"""
        from xsgent.model_catalog import model_context_window

        return model_context_window(self._settings, self.model_name)

    def reasoning_effort_support(self, effort: str | None) -> bool | None:
        """True/False from catalog or explicit rejection; missing metadata is unknown."""
        from xsgent.model_catalog import has_model_reasoning_efforts, model_reasoning_efforts

        if effort is None:
            return True
        if effort in self._rejected_reasoning_efforts:
            return False
        if not has_model_reasoning_efforts(self._settings, self.model_name):
            return None
        if effort not in model_reasoning_efforts(self._settings, self.model_name):
            return False
        # Anthropic/Gemini adapters may collapse nominal levels or omit thinking
        # fields for a tool continuation. Until their distinct wire levels are
        # validated, automatic effort tuning is not safe there.
        if self.api_kind != "openai-chat":
            return None
        if effort == "off":
            override = self._route.provider.reasoning_off_value
            if override is None:
                override = self._settings.reasoning_off_value
            if override is not None and override.strip().lower() in ("", "omit"):
                return None
        return True

    @property
    def output_token_reserve(self) -> int:
        """来源显式配置的输出额度；未配置时留少量保守余量。"""
        return self.output_token_reserve_for(self._effective_reasoning_effort())

    def output_token_reserve_for(self, effort: str | None) -> int:
        configured = self._route.provider.max_output_tokens
        if self._route.provider.api == "anthropic":
            from xsgent.protocols.anthropic import output_token_reserve

            return output_token_reserve(configured, effort)
        return configured or 1024

    @property
    def api_kind(self) -> str:
        """当前模型路由使用的协议类型（如 openai-chat / anthropic / gemini / openai-responses）。"""
        return self._route.provider.api

    @property
    def provider_id(self) -> str:
        """当前模型路由所属来源 id。"""
        return self._route.provider.id

    @property
    def last_retry_stats(self) -> tuple[int, int]:
        """最近一次逻辑调用的重试次数与退避毫秒数 ``(retry_count, retry_backoff_ms)``。"""
        return self._last_retry_stats

    @property
    def last_param_fallback_count(self) -> int:
        """最近一次逻辑调用的参数回退次数（如剥离 parallel_tool_calls / reasoning_content）。"""
        return self._last_param_fallback_count

    @property
    def last_retry_reasons(self) -> tuple[str, ...]:
        """最近一次逻辑调用的传输/限流重试原因列表。"""
        return self._last_retry_reasons

    def _api(
        self, options: _RequestOptions | None = None, *, privacy_enabled: bool = False
    ) -> AsyncOpenAI:
        """按请求路由及 SDK 重试模式复用正确的连接池。"""
        if not self._owns_client and self._client is not None:
            return self._client
        from openai import AsyncOpenAI, DefaultAsyncHttpxClient

        from xsgent.config import resolve_provider_proxy

        opts = options or self._request_options()
        settings, provider = opts.settings, opts.route.provider
        retries = 0 if opts.sdk_retries_disabled else settings.llm_max_retries
        api_key = _require_provider_key(provider)
        proxy_url, trust_env = resolve_provider_proxy(settings, provider)
        key = (
            provider.id,
            retries,
            provider.base_url,
            hashlib.sha256(api_key.encode()).digest(),
            proxy_url,
            trust_env,
            settings.llm_timeout_seconds,
            privacy_enabled,
        )
        client = self._provider_clients.get(key)
        if client is None:
            hooks = {"request": [_on_http_request], "response": [_on_http_response]}
            transport_options: dict[str, Any] = {"trust_env": trust_env, "event_hooks": hooks}
            if privacy_enabled:
                # Receiver scope is bound to the configured endpoint; do not follow redirects.
                transport_options["follow_redirects"] = False
            if proxy_url:
                transport_options["proxy"] = proxy_url
            http_client = DefaultAsyncHttpxClient(**transport_options)
            client = AsyncOpenAI(
                api_key=api_key,
                base_url=provider.base_url,
                http_client=http_client,
                max_retries=retries,
                timeout=float(settings.llm_timeout_seconds),
            )
            self._provider_clients[key] = client
        return client

    def _request_options(
        self, effort: Any = _EFFORT_UNSET, *, sdk_retries_disabled: bool = False
    ) -> _RequestOptions:
        selected = self._effective_reasoning_effort() if effort is _EFFORT_UNSET else effort
        return _RequestOptions(self._settings, self._route, selected, sdk_retries_disabled)

    def _effective_reasoning_effort(self) -> str | None:
        """返回本次调用的思考强度：优先无状态入参，未传时回退客户端默认配置。"""
        override = _CALL_REASONING_EFFORT.get()
        if override is _EFFORT_UNSET:
            return self._settings.reasoning_effort
        return cast("str | None", override)

    def set_reasoning_effort(self, effort: str | None) -> None:
        """即时更新后续请求使用的思考强度，复用同一 HTTP 连接。"""
        if self._settings.reasoning_effort != effort:
            self._settings = self._settings.model_copy(update={"reasoning_effort": effort})

    @contextlib.contextmanager
    def override_reasoning_effort(self, effort: str | None) -> Iterator[None]:
        """临时覆盖本次调用的思考强度（如标题生成关闭思考），复用同一 HTTP 连接。"""
        token = _CALL_REASONING_EFFORT.set(effort)
        try:
            yield
        finally:
            _CALL_REASONING_EFFORT.reset(token)

    def _publish_retry_stats(self, retry_stats: dict[str, int], retry_reasons: list[str]) -> None:
        self._last_retry_stats = (
            retry_stats.get("retry_count", 0),
            retry_stats.get("retry_backoff_ms", 0),
        )
        self._last_param_fallback_count = retry_stats.get("param_fallback_count", 0)
        self._last_retry_reasons = tuple(retry_reasons)

    async def _sleep_with_cancel(self, delay: float, cancel_event: asyncio.Event | None) -> None:
        if delay <= 0:
            return
        if cancel_event is None:
            await asyncio.sleep(delay)
            return
        if cancel_event.is_set():
            raise LLMError("请求已取消", kind="user_cancel", retryable=False)
        wait_task = asyncio.create_task(cancel_event.wait())
        try:
            await asyncio.wait({wait_task}, timeout=delay)
        finally:
            if not wait_task.done():
                wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await wait_task
        if cancel_event.is_set():
            raise LLMError("请求已取消", kind="user_cancel", retryable=False)

    async def _iterate_guarded(
        self,
        gen: AsyncIterator[StreamEvent],
        guard: RequestGuard,
        attempt: AttemptTrace,
        cancel_event: asyncio.Event | None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """守卫心跳不取消在途读取；所有退出路径都先回收任务，再关闭流。"""
        iterator = gen.__aiter__()
        next_task: asyncio.Task[Any] | None = None
        cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None

        async def next_event() -> StreamEvent:
            return await iterator.__anext__()

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise LLMError("请求已取消", kind="user_cancel", retryable=False)
                actions = guard.check(attempt, now=self._clock())
                if "warn_300" in actions:
                    _log.warning(
                        "模型请求持续超过 %.0fs（已收 %d 字，最长无进展 %dms）",
                        guard.observe_warn_seconds,
                        attempt.partial_chars,
                        attempt.max_gap_ms,
                    )
                if guard.mode == "enforce":
                    for action in actions:
                        if action in ("branch_deadline", "absolute_cap", "no_progress"):
                            raise _GuardTerminated(action)
                if next_task is None:
                    next_task = asyncio.create_task(next_event())
                waiters: set[asyncio.Task[Any]] = {next_task}
                if cancel_task is not None:
                    waiters.add(cancel_task)
                timeout = guard.next_check_seconds(attempt, now=self._clock())
                if guard.mode != "enforce":
                    timeout = min(timeout, 1.0)
                done, _ = await asyncio.wait(
                    waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                if cancel_task is not None and cancel_task in done:
                    raise LLMError("请求已取消", kind="user_cancel", retryable=False)
                if next_task in done:
                    task, next_task = next_task, None
                    try:
                        event = task.result()
                    except StopAsyncIteration:
                        return
                    now = self._clock()
                    if isinstance(event, TextDelta | ReasoningDelta):
                        guard.note_progress(attempt, visible=True, chars=len(event.text), now=now)
                    elif isinstance(event, ToolCallDelta | TurnComplete):
                        guard.note_progress(attempt, visible=False, now=now)
                        if isinstance(event, TurnComplete) and event.usage is not None:
                            attempt.note_usage(_observed_usage(event.usage))
                    yield event
                else:
                    guard.note_heartbeat(attempt, now=self._clock())
        finally:
            for task in (next_task, cancel_task):
                if task is not None:
                    if not task.done():
                        task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()

    async def _guarded_stream(
        self,
        guard: RequestGuard,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None,
        response_format: dict[str, Any] | None,
        *,
        cancel_event: asyncio.Event | None,
        alternate_route: str | None,
        max_attempts: int,
        options: _RequestOptions,
    ) -> AsyncGenerator[StreamEvent, None]:
        """单层重试的受控流：enforce 下总尝试≤2；已发出内容/不可重试错误直接退出。"""
        retry_stats: dict[str, int] = {
            "retry_count": 0,
            "retry_backoff_ms": 0,
            "param_fallback_count": 0,
        }
        retry_reasons: list[str] = []
        emitted_total = False
        pending_backoff_ms = 0
        attempt_no = 0
        self._last_retry_stats = (0, 0)
        self._last_param_fallback_count = 0
        self._last_retry_reasons = ()
        while attempt_no < max_attempts:
            attempt_no += 1
            use_alt = bool(alternate_route) and attempt_no == max_attempts and attempt_no > 1
            attempt_options = options
            if use_alt and alternate_route:
                attempt_options = replace(
                    options, route=resolve_model(options.settings, alternate_route)
                )
            route_label = alternate_route if use_alt and alternate_route else options.settings.model
            layer = "l1" if guard.mode == "enforce" else "sdk"
            attempt = guard.begin_attempt(
                route=route_label,
                retry_layer=layer,
                backoff_ms=pending_backoff_ms,
                now=self._clock(),
                alternative=use_alt,
            )
            tracker = _HttpRetryTracker()
            gen = self._stream_once(
                messages,
                tools,
                response_format,
                retry_stats=retry_stats,
                retry_reasons=retry_reasons,
                strict_tool_json=guard.mode == "enforce",
                options=attempt_options,
                attempt_tracker=tracker,
            )
            partial_text_parts: list[str] = []
            err: LLMError
            info: ErrorInfo
            cause: BaseException | None = None
            try:
                async with contextlib.aclosing(
                    self._iterate_guarded(gen, guard, attempt, cancel_event)
                ) as guarded:
                    async for event in guarded:
                        if isinstance(event, TextDelta | ReasoningDelta):
                            emitted_total = True
                            partial_text_parts.append(event.text)
                            yield event
                        elif isinstance(event, TurnComplete):
                            attempt.finish(self._clock(), status="ok", terminate_reason="completed")
                            self._publish_retry_stats(retry_stats, retry_reasons)
                            count = retry_stats.get("retry_count", 0)
                            backoff_ms = retry_stats.get("retry_backoff_ms", 0)
                            fb_count = retry_stats.get("param_fallback_count", 0)
                            reasons = tuple(retry_reasons)
                            yield TurnComplete(
                                event.turn,
                                usage=event.usage,
                                finish_reason=normalize_finish_reason(event.finish_reason),
                                retry_count=count,
                                retry_backoff_ms=backoff_ms,
                                param_fallback_count=fb_count,
                                retry_reasons=reasons,
                            )
                            return
                        else:
                            yield event
                    raise _StreamInterrupted(
                        LLMError(
                            "模型响应意外结束：没有收到完整结果",
                            kind="stream_drop",
                            retryable=True,
                        ),
                        RuntimeError("empty stream"),
                    )
            except _GuardTerminated as term:
                attempt.finish(
                    self._clock(),
                    status="timeout",
                    terminate_reason=term.kind,
                    error_kind=term.kind,
                )
                self._publish_retry_stats(retry_stats, retry_reasons)
                raise LLMError(
                    _guard_message(term.kind),
                    kind=term.kind,
                    retryable=False,
                    recoverable=True,
                    partial_text="".join(partial_text_parts),
                ) from None
            except asyncio.CancelledError:
                attempt.finish(self._clock(), status="cancelled", terminate_reason="cancelled")
                self._publish_retry_stats(retry_stats, retry_reasons)
                raise
            except _StreamInterrupted as exc:
                info = _error_info_from_cause(exc.cause, stream_drop=True)
                err = LLMError(
                    str(exc.error),
                    status_code=info.status_code,
                    retryable=True,
                    kind="stream_drop",
                    recoverable=True,
                    partial_text="".join(partial_text_parts),
                )
                attempt.finish(
                    self._clock(),
                    status="error",
                    terminate_reason="stream_drop",
                    error_kind="stream_drop",
                    http_status=info.status_code,
                )
                cause = exc.cause
            except LLMError as exc:
                info = _error_info_from_llm_error(exc)
                err = exc
                if not err.recoverable and partial_text_parts:
                    err.partial_text = "".join(partial_text_parts)
                attempt.finish(
                    self._clock(),
                    status="error",
                    terminate_reason=info.kind,
                    error_kind=info.kind,
                    http_status=exc.status_code or info.status_code,
                )
                cause = exc.__cause__
                if info.kind == "user_cancel":
                    self._publish_retry_stats(retry_stats, retry_reasons)
                    raise err from cause
            except Exception as exc:
                attempt.finish(
                    self._clock(),
                    status="error",
                    terminate_reason=type(exc).__name__,
                    error_kind=type(exc).__name__,
                )
                self._publish_retry_stats(retry_stats, retry_reasons)
                raise
            finally:
                attempt.bottom_level_attempts = tracker.requests if tracker.requests > 0 else None
            delay: float = 0.0
            if guard.mode == "observe":
                # observe 不改变旧语义：只在未发出内容时对流中断重试，最多 STREAM_RETRIES 次
                if err.kind == "stream_drop" and not emitted_total and attempt_no <= STREAM_RETRIES:
                    delay = STREAM_RETRY_BASE_DELAY * (2 ** (attempt_no - 1))
                else:
                    attempt.terminate_reason = attempt.terminate_reason or "non_retryable"
                    self._publish_retry_stats(retry_stats, retry_reasons)
                    raise err from cause
            else:
                allowed, reason = guard.can_retry(
                    error=info,
                    emitted=emitted_total or attempt.visible,
                    now=self._clock(),
                )
                if allowed:
                    retry_after = info.retry_after or _retry_after_seconds(cause)
                    delay = guard.retry_delay(retry_after, attempt_no - 1)
                    if not guard.budget_allows(delay, now=self._clock()):
                        allowed, reason = False, "budget_insufficient"
                if not allowed:
                    attempt.terminate_reason = reason
                    self._publish_retry_stats(retry_stats, retry_reasons)
                    raise err from cause
            retry_stats["retry_count"] = retry_stats.get("retry_count", 0) + 1
            retry_stats["retry_backoff_ms"] = retry_stats.get("retry_backoff_ms", 0) + round(
                delay * 1000
            )
            retry_reasons.append(info.kind)
            pending_backoff_ms = round(delay * 1000)
            self._publish_retry_stats(retry_stats, retry_reasons)
            _log.warning(
                "模型请求失败（%s），%.2fs 后重试（第 %d 次）",
                info.kind,
                delay,
                attempt_no,
            )
            await self._sleep_with_cancel(delay, cancel_event)
        raise LLMError(
            "模型请求重试预算已耗尽",
            kind="attempt_budget_exhausted",
            retryable=False,
            recoverable=True,
        )

    async def stream_turn(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: Any = _EFFORT_UNSET,
        request_mode: str = "off",
        remaining_seconds: float | None = None,
        attempt_budget: int | None = None,
        cancel_event: asyncio.Event | None = None,
        no_progress_seconds: float | None = None,
        absolute_cap_seconds: float | None = None,
        alternate_route: str | None = None,
        preserve_model_text: bool = False,
    ) -> AsyncIterator[StreamEvent]:
        """请求一轮回复；支持无状态单次 ``reasoning_effort`` 入参，不篡改客户端默认配置。

        设计 0030 P0-4：observe 只采集尝试与 300s 告警；enforce 启用单层重试（总尝试≤2）、
        分支剩余期限/无进展/主动绝对上限保护，并按策略决定是否允许替代路由。
        """
        options = self._request_options(
            reasoning_effort, sdk_retries_disabled=request_mode == "enforce"
        )
        if preserve_model_text:
            options = replace(options, preserve_model_text=True)
        self._last_wire_prefix_proof = None
        self._last_physical_attempts = []
        self._last_attempts = []
        self._last_request_id = options.request_id
        budget = ACTIVE_SPEND_BUDGET.get()
        if budget is not None:
            async with budget.serial_admission(call_id=options.request_id, model=self.model_name):
                price = budget.price_for(
                    self.model_name, find_model_price(options.settings, self.model_name)
                )
                # 逻辑 stream 边界，不伪装为 SDK 实际出站或服务商物理 TTFT。
                stream_start = time.monotonic()
                first_output: float | None = None
                measured_usage: dict[str, int] | None = None
                completed = False
                try:
                    async with contextlib.aclosing(
                        self._stream_turn_with_guard(
                            messages,
                            tools,
                            response_format=response_format,
                            request_mode=request_mode,
                            remaining_seconds=remaining_seconds,
                            attempt_budget=attempt_budget,
                            cancel_event=cancel_event,
                            no_progress_seconds=no_progress_seconds,
                            absolute_cap_seconds=absolute_cap_seconds,
                            # 替代路由的实际价格需单独核算；预算模式先禁止自动换路由。
                            alternate_route=None,
                            options=options,
                        )
                    ) as stream:
                        async for event in stream:
                            if first_output is None and isinstance(
                                event, (TextDelta, ReasoningDelta, ToolCallDelta)
                            ):
                                first_output = time.monotonic()
                            if isinstance(event, TurnComplete):
                                measured_usage = _observed_usage(event.usage)
                                options.observation.usage(measured_usage)
                                budget.charge(event.usage, price)
                                if (options.observation.uncertain_extra_cost()
                                    or event.retry_count or event.param_fallback_count):
                                    budget.charge(None, price)
                                completed = True
                            yield event
                finally:
                    if not completed:
                        # 失败或取消可能已产生服务端费用但没有 usage，不继续假装余额精确。
                        budget.charge(None, price)
                    settle_mono = time.monotonic()
                    unit = ACTIVE_EXECUTION_UNIT.get() or {}
                    budget._emit_admission_event({
                        "kind": "logical_stream",
                        "unit_id": unit.get("unit_id", "trunk"),
                        "parent_span_id": unit.get("parent_span_id"),
                        "call_id": options.request_id,
                        "model": self.model_name,
                        "reasoning_effort": getattr(options.settings, "reasoning_effort", None),
                        "start_mono": stream_start,
                        "end_mono": settle_mono,
                        "first_output_mono": first_output,
                        "outcome": "unknown" if budget.unknown else (
                            "settled" if completed else "error"
                        ),
                        "price_known": bool(completed and not budget.unknown and measured_usage),
                        "budget_unknown": budget.unknown,
                        "budget_unknown_reason": budget.unknown_reason,
                        "usage": measured_usage if completed else None,
                        "context_window_tokens": (
                            measured_usage.get("prompt_tokens")
                            if measured_usage and not budget.unknown else None
                        ),
                    })
                    self._publish_observation(options)
            return
        try:
            async with contextlib.aclosing(
                self._stream_turn_with_guard(
                    messages,
                    tools,
                    response_format=response_format,
                    request_mode=request_mode,
                    remaining_seconds=remaining_seconds,
                    attempt_budget=attempt_budget,
                    cancel_event=cancel_event,
                    no_progress_seconds=no_progress_seconds,
                    absolute_cap_seconds=absolute_cap_seconds,
                    alternate_route=alternate_route,
                    options=options,
                )
            ) as stream:
                async for event in stream:
                    if isinstance(event, TurnComplete):
                        options.observation.usage(_observed_usage(event.usage))
                    yield event

        finally:
            self._publish_observation(options)

    def _publish_observation(self, options: _RequestOptions) -> None:
        request_id = options.observation.logical_request_id or options.request_id
        self._last_physical_attempts = options.observation.payloads(
            request_id, options.route.name
        )
        self._last_request_id = request_id
        self._last_wire_prefix_proof = (
            options.observation.proof
            if options.observation.attempts and options.observation.attempts[-1]["sent"] is True
            else None
        )

    async def _stream_turn_with_guard(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
        request_mode: str = "off",
        remaining_seconds: float | None = None,
        attempt_budget: int | None = None,
        cancel_event: asyncio.Event | None = None,
        no_progress_seconds: float | None = None,
        absolute_cap_seconds: float | None = None,
        alternate_route: str | None = None,
        options: _RequestOptions,
    ) -> AsyncGenerator[StreamEvent, None]:
        if request_mode not in ("observe", "enforce"):
            options.observation.logical_request_id = options.request_id
            self._last_attempts = []
            self._last_request_id = options.request_id
            try:
                async with contextlib.aclosing(
                    self._stream_turn_legacy(
                        messages, tools, response_format=response_format, options=options
                    )
                ) as stream:
                    async for event in stream:
                        yield event
            finally:
                self._last_request_id = options.request_id
            return
        guard = RequestGuard(
            mode=request_mode,
            remaining_seconds=remaining_seconds,
            attempt_budget=(attempt_budget if attempt_budget is not None else DEFAULT_MAX_ATTEMPTS),
            no_progress_seconds=no_progress_seconds,
            absolute_cap_seconds=absolute_cap_seconds,
            clock=self._clock,
        )
        max_attempts = guard.attempt_budget if request_mode == "enforce" else STREAM_RETRIES + 1
        self._last_request_id = guard.request_id
        options.observation.logical_request_id = guard.request_id
        try:
            async with contextlib.aclosing(
                self._guarded_stream(
                    guard,
                    messages,
                    tools,
                    response_format,
                    cancel_event=cancel_event,
                    alternate_route=alternate_route,
                    max_attempts=max_attempts,
                    options=replace(options, request_id=guard.request_id),
                )
            ) as stream:
                async for event in stream:
                    yield event
        finally:
            self._last_attempts = [attempt.to_payload() for attempt in guard.attempts]
            self._last_request_id = guard.request_id

    async def _stream_turn_legacy(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
        options: _RequestOptions,
    ) -> AsyncGenerator[StreamEvent, None]:
        """请求一轮回复：文本增量边到边产出，最后产出拼装好的 TurnComplete。

        建连阶段的 429/5xx/连接错误由 SDK 自己退避重试；流读到一半断开时，如果还没有
        向上层产出任何可见内容（文本或思考过程），这里再重新请求最多 STREAM_RETRIES 次。
        已经产出内容的流断开就直接报错，避免重复展示。
        """
        attempt = 0
        retry_stats: dict[str, int] = {
            "retry_count": 0,
            "retry_backoff_ms": 0,
            "param_fallback_count": 0,
        }
        retry_reasons: list[str] = []
        self._last_retry_stats = (0, 0)
        self._last_param_fallback_count = 0
        self._last_retry_reasons = ()
        while True:
            emitted = False
            try:
                async with contextlib.aclosing(
                    self._stream_once(
                        messages,
                        tools,
                        response_format,
                        retry_stats=retry_stats,
                        retry_reasons=retry_reasons,
                        options=options,
                    )
                ) as stream:
                    async for event in stream:
                        if isinstance(event, TextDelta | ReasoningDelta):
                            emitted = True
                        elif isinstance(event, TurnComplete):
                            count = retry_stats.get("retry_count", 0)
                            backoff_ms = retry_stats.get("retry_backoff_ms", 0)
                            fb_count = retry_stats.get("param_fallback_count", 0)
                            reasons = tuple(retry_reasons)
                            self._last_retry_stats = (count, backoff_ms)
                            self._last_param_fallback_count = fb_count
                            self._last_retry_reasons = reasons
                            yield TurnComplete(
                                event.turn,
                                usage=event.usage,
                                finish_reason=normalize_finish_reason(event.finish_reason),
                                retry_count=count,
                                retry_backoff_ms=backoff_ms,
                                param_fallback_count=fb_count,
                                retry_reasons=reasons,
                            )
                            continue
                        yield event
                self._last_retry_stats = (
                    retry_stats.get("retry_count", 0),
                    retry_stats.get("retry_backoff_ms", 0),
                )
                self._last_param_fallback_count = retry_stats.get("param_fallback_count", 0)
                self._last_retry_reasons = tuple(retry_reasons)
                return
            except _StreamInterrupted as exc:
                if emitted or attempt >= STREAM_RETRIES or not _is_retryable(exc.cause):
                    self._last_retry_stats = (
                        retry_stats.get("retry_count", 0),
                        retry_stats.get("retry_backoff_ms", 0),
                    )
                    self._last_param_fallback_count = retry_stats.get("param_fallback_count", 0)
                    self._last_retry_reasons = tuple(retry_reasons)
                    raise exc.error from exc.cause
                delay = STREAM_RETRY_BASE_DELAY * (2**attempt)
                attempt += 1
                retry_stats["retry_count"] = retry_stats.get("retry_count", 0) + 1
                retry_stats["retry_backoff_ms"] = retry_stats.get("retry_backoff_ms", 0) + round(
                    delay * 1000
                )
                retry_reasons.append(_retry_reason_for_error(exc.cause, stream_drop=True))
                self._last_retry_stats = (
                    retry_stats["retry_count"],
                    retry_stats["retry_backoff_ms"],
                )
                self._last_param_fallback_count = retry_stats.get("param_fallback_count", 0)
                self._last_retry_reasons = tuple(retry_reasons)
                _log.warning("模型流中断，%.1fs 后重试（第 %d 次）：%s", delay, attempt, exc.error)
                await asyncio.sleep(delay)
            except LLMError:
                self._last_retry_stats = (
                    retry_stats.get("retry_count", 0),
                    retry_stats.get("retry_backoff_ms", 0),
                )
                self._last_param_fallback_count = retry_stats.get("param_fallback_count", 0)
                self._last_retry_reasons = tuple(retry_reasons)
                raise

    def _attach_chat_reasoning(
        self,
        messages: list[ChatCompletionMessageParam],
        *,
        store: dict[str, str] | None = None,
    ) -> tuple[list[ChatCompletionMessageParam], bool]:
        """在当前未结束的工具循环内，为带 tool_calls 的助手消息回填 reasoning_content。

        仅作用于最后一条普通 user 消息之后的消息（符合 DeepSeek 官方 thinking+tools
        规范：跨新用户回合不需要旧思考链）；若网关曾以 HTTP 400 拒绝则不再注入。
        """
        store = self._chat_reasoning if store is None else store
        if self._chat_reasoning_rejected or not store:
            return messages, False
        last_user_idx = -1
        for idx, msg in enumerate(messages):
            if msg.get("role") == "user":
                last_user_idx = idx
        if last_user_idx < 0:
            return messages, False
        out: list[ChatCompletionMessageParam] = list(messages)
        injected = False
        for idx in range(last_user_idx + 1, len(messages)):
            msg = messages[idx]
            if msg.get("role") != "assistant":
                continue
            raw_msg = cast(dict[str, Any], msg)
            if raw_msg.get("reasoning_content"):
                continue
            tcs = raw_msg.get("tool_calls")
            if not isinstance(tcs, list) or not tcs:
                continue
            first_id = tcs[0].get("id") if isinstance(tcs[0], dict) else None
            if not isinstance(first_id, str):
                continue
            saved = store.get(first_id)
            if not saved:
                continue
            copied = dict(raw_msg)
            copied["reasoning_content"] = saved
            out[idx] = cast("ChatCompletionMessageParam", copied)
            injected = True
        return (out, True) if injected else (messages, False)

    def _remember_chat_reasoning(
        self,
        tool_calls: list[ToolCall],
        reasoning: str,
        *,
        store: dict[str, str] | None = None,
    ) -> None:
        """记住带工具调用轮次的思考内容（上限 128 条，仅内存）。"""
        if self._chat_reasoning_rejected or not tool_calls or not reasoning:
            return
        store = self._chat_reasoning if store is None else store
        store[tool_calls[0].id] = reasoning
        while len(store) > 128:
            oldest = next(iter(store))
            del store[oldest]

    async def _stream_once(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None,
        response_format: dict[str, Any] | None = None,
        *,
        retry_stats: dict[str, int] | None = None,
        retry_reasons: list[str] | None = None,
        strict_tool_json: bool = False,
        options: _RequestOptions,
        attempt_tracker: _HttpRetryTracker | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """发一次流式请求并产出事件；读流时出错抛 _StreamInterrupted。"""
        self._last_privacy_view = None
        active = ACTIVE_PRIVACY_CONTEXT.get()
        session_id = active.session_id if active is not None else ""
        request_id = options.request_id or "req_" + uuid.uuid4().hex
        configured_policy = (
            active.policy
            if active is not None
            else self._privacy_policy_override or options.settings.privacy_proxy
        )
        blocked_sink = (
            (active.event_sink or self._privacy_event_sink)
            if active is not None
            else self._privacy_event_sink
        )

        def emit_blocked(code: str, attempt_id: str | None = None) -> None:
            options.observation.blocked(request_id, options.route.name)
            if blocked_sink is not None and configured_policy.keep_safe_stats:
                blocked_sink(
                    {
                        "type": "privacy/request_blocked",
                        "session_id": session_id,
                        "request_id": request_id,
                        "attempt_id": attempt_id or uuid.uuid4().hex,
                        "outcome": "blocked",
                        "reason_code": code,
                    }
                )

        try:
            privacy_runtime = await self._resolve_privacy_runtime(options)
        except PrivacyProxyError as exc:
            emit_blocked(exc.code)
            raise LLMError(str(exc), kind=exc.code, retryable=False, recoverable=False) from None
        options.observation.proof = None

        if privacy_runtime is None:
            async with contextlib.aclosing(
                self._stream_once_wire(
                    messages,
                    tools,
                    response_format,
                    retry_stats=retry_stats,
                    retry_reasons=retry_reasons,
                    strict_tool_json=strict_tool_json,
                    options=options,
                    attempt_tracker=attempt_tracker,
                )
            ) as stream:
                async for event in stream:
                    yield event
            return

        policy, scope, call_site, sink = privacy_runtime
        provider_name = options.route.provider.id
        sdk_path = options.route.provider.api == DEFAULT_API_KIND or not self._owns_client
        injected_reasoning = False
        if sdk_path:
            # The privacy transform must see vendor-bound remembered reasoning as well.
            messages, injected_reasoning = self._attach_chat_reasoning(
                messages, store=scope.chat_reasoning
            )
        try:
            view = await asyncio.to_thread(
                transform_outbound_request,
                messages,
                tools,
                policy=policy,
                scope=scope,
                request_id=request_id,
                call_site=call_site,
                provider=provider_name,
                protocol=options.route.provider.api,
                response_format=response_format,
                session_id=session_id,
            )
        except (PrivacyProxyError, RecursionError, UnicodeError, TypeError, ValueError) as exc:
            code = getattr(exc, "code", "PRIVACY_OUTBOUND_BLOCKED")
            emit_blocked(code)
            raise LLMError(
                "Privacy request blocked", kind=code, retryable=False, recoverable=False
            ) from None

        self._last_privacy_view = view
        if sink is not None and policy.keep_safe_stats:
            for ev in view.safe_events:
                sink(ev)

        sent_attempts = 0

        accepted_aliases: set[str] = set()

        def on_sent(body: dict[str, Any], accepted: bool) -> None:
            nonlocal sent_attempts
            if accepted:
                accepted_aliases.clear()
                accepted_aliases.update(aliases_in_wire(body, view.issued_aliases))
                scope.confirm_issued(accepted_aliases, view.scope_generation)
            checked = view.safe_events[0]
            if sent_attempts:
                checked = {**checked, "attempt_id": uuid.uuid4().hex}
                if sink is not None and policy.keep_safe_stats:
                    sink(checked)
            sent_attempts += 1
            if sink is not None and policy.keep_safe_stats:
                sink(
                    {
                        **checked,
                        "type": "privacy/request_sent",
                        "outcome": "masked",
                        "timestamp": time.time(),
                    }
                )

        # Structured outputs can contain verdicts, IDs or enum controls. Their
        # syntax stays as supplied by the model, even if a value resembles an alias.
        structured = options.preserve_model_text or bool(
            response_format and response_format.get("type") in {"json_object", "json_schema"}
        )
        text_rehydrator = (
            StreamRehydrator(
                scope,
                expected_generation=view.scope_generation,
                issued_aliases=accepted_aliases,
                protect_structured=True,
            )
            if policy.rehydrate_display_stream and not structured
            else None
        )
        reason_rehydrator = (
            StreamRehydrator(
                scope, expected_generation=view.scope_generation, issued_aliases=accepted_aliases
            )
            if policy.rehydrate_display_stream
            else None
        )
        local_text: list[str] = []
        local_reasoning: list[str] = []
        raw_text: list[str] = []
        raw_reasoning: list[str] = []

        def restore_final(text: str, *, protect_structured: bool = False) -> str:
            rehydrator = StreamRehydrator(
                scope,
                expected_generation=view.scope_generation,
                issued_aliases=frozenset(accepted_aliases),
                protect_structured=protect_structured,
            )
            return rehydrator.feed(text) + rehydrator.flush()

        try:
            async with contextlib.aclosing(
                self._stream_once_wire(
                    view.redacted_messages,  # type: ignore[arg-type]
                    view.redacted_tools,  # type: ignore[arg-type]
                    view.redacted_response_format,
                    retry_stats=retry_stats,
                    retry_reasons=retry_reasons,
                    strict_tool_json=strict_tool_json,
                    options=options,
                    attempt_tracker=attempt_tracker,
                    privacy_scope=scope,
                    privacy_reasoning_injected=injected_reasoning,
                    on_sent=on_sent,
                    privacy_policy=policy,
                )
            ) as stream:
                async for event in stream:
                    if isinstance(event, TextDelta):
                        raw_text.append(event.text)
                        out_txt = (
                            text_rehydrator.feed(event.text) if text_rehydrator else event.text
                        )
                        if out_txt:
                            local_text.append(out_txt)
                            yield TextDelta(out_txt)
                        continue
                    if isinstance(event, ReasoningDelta):
                        raw_reasoning.append(event.text)
                        out_rsn = (
                            reason_rehydrator.feed(event.text) if reason_rehydrator else event.text
                        )
                        if out_rsn:
                            local_reasoning.append(out_rsn)
                            yield ReasoningDelta(out_rsn)
                        continue
                    if isinstance(event, TurnComplete):
                        binding = CallPrivacyBinding(
                            scope, view.scope_generation, frozenset(accepted_aliases)
                        )
                        if active is not None and sent_attempts:
                            active.bind_calls([call.id for call in event.turn.tool_calls], binding)
                        if reason_rehydrator is not None:
                            rem_r = reason_rehydrator.flush()
                            if rem_r:
                                local_reasoning.append(rem_r)
                                yield ReasoningDelta(rem_r)
                        if text_rehydrator is not None:
                            rem_t = text_rehydrator.flush()
                            if rem_t:
                                local_text.append(rem_t)
                                yield TextDelta(rem_t)
                        # Do not modify vendor state/cache, IDs, or tool-call arguments.
                        # TurnComplete is the canonical local text consumers persist.
                        if policy.rehydrate_display_stream:
                            visible_text, visible_reasoning = (
                                "".join(local_text),
                                "".join(local_reasoning),
                            )
                            full_text = (
                                event.turn.content or visible_text
                                if structured
                                else visible_text
                                if "".join(raw_text).startswith(event.turn.content)
                                else restore_final(event.turn.content, protect_structured=True)
                            )
                            full_reasoning = (
                                visible_reasoning
                                if "".join(raw_reasoning).startswith(event.turn.reasoning)
                                else restore_final(event.turn.reasoning)
                            )
                            # Some adapters deliver a final-only or extended result. Never
                            # truncate canonical history to the emitted delta subset.
                            if full_text.startswith(visible_text) and full_text != visible_text:
                                yield TextDelta(full_text[len(visible_text) :])
                            if (
                                full_reasoning.startswith(visible_reasoning)
                                and full_reasoning != visible_reasoning
                            ):
                                yield ReasoningDelta(full_reasoning[len(visible_reasoning) :])

                            def restore_local_value(
                                text: str, binding: CallPrivacyBinding = binding
                            ) -> str:
                                # Store only a private callable on AssistantTurn, not the scope
                                # / lock itself (e.g. deepcopy of a turn stays safe).
                                rehydrator = StreamRehydrator(
                                    binding.scope,
                                    expected_generation=binding.generation,
                                    issued_aliases=binding.issued_aliases,
                                )
                                return rehydrator.feed(text) + rehydrator.flush()

                            event = replace(
                                event,
                                turn=replace(
                                    event.turn,
                                    content=full_text,
                                    reasoning=full_reasoning,
                                    _privacy_model_content=event.turn.content,
                                    _privacy_restore_text=restore_local_value,
                                ),
                            )
                        yield event
                        continue
                    yield event
        except LLMError as exc:
            if isinstance(exc.kind, str) and exc.kind.startswith("PRIVACY_"):
                emit_blocked(exc.kind, view.attempt_id if not sent_attempts else None)
            raise

    async def _stream_once_wire(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None,
        response_format: dict[str, Any] | None = None,
        *,
        retry_stats: dict[str, int] | None = None,
        retry_reasons: list[str] | None = None,
        strict_tool_json: bool = False,
        options: _RequestOptions,
        attempt_tracker: _HttpRetryTracker | None = None,
        privacy_scope: PrivacyScope | None = None,
        privacy_reasoning_injected: bool = False,
        on_sent: Callable[[dict[str, Any], bool], None] | None = None,
        privacy_policy: PrivacyPolicySnapshot | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """实际协议传输层：已通过隐私代理（或代理关闭）后执行真实发送。"""
        # 注入了假客户端的测试一律走 SDK 路径；真实请求按来源的接口形式分发
        if options.route.provider.api != DEFAULT_API_KIND and self._owns_client:
            async with contextlib.aclosing(
                self._stream_protocol(
                    messages,
                    tools,
                    response_format,
                    retry_stats=retry_stats,
                    retry_reasons=retry_reasons,
                    strict_tool_json=strict_tool_json,
                    options=options,
                    privacy_scope=privacy_scope,
                    on_sent=on_sent,
                    privacy_policy=privacy_policy,
                )
            ) as stream:
                async for event in stream:
                    yield event
            return
        from openai import APIStatusError, OpenAIError

        client = self._api(options, privacy_enabled=True) if privacy_scope else self._api(options)
        base_messages = _ensure_tool_calls_paired(_preprocess_message_images(messages))
        if privacy_scope is None:
            wire_messages, injected_reasoning = self._attach_chat_reasoning(base_messages)
        else:
            # Already transformed: no raw reasoning can be appended now or on fallback.
            wire_messages, injected_reasoning = base_messages, privacy_reasoning_injected
            if injected_reasoning:
                base_messages = [
                    cast(
                        "ChatCompletionMessageParam",
                        {k: v for k, v in m.items() if k != "reasoning_content"},
                    )
                    for m in wire_messages
                ]
        route_key = (
            options.route.provider.base_url or "",
            options.route.model,
            options.route.provider.api,
        )
        create_kwargs: dict[str, Any] = {
            "model": options.route.model,
            "messages": wire_messages,
            "stream": True,  # 流式模式：结果分多次返回
        }
        sent_stream_options = False
        if route_key not in self._rejected_stream_options:
            create_kwargs["stream_options"] = {"include_usage": True}  # 最后一块带上 Token 用量
            sent_stream_options = True
        effort = options.effort
        if effort is not None:  # 只在用户选了档位时才发：不认识这个参数的网关会报错
            if effort == "off":
                off_override = (
                    options.route.provider.reasoning_off_value
                    if options.route.provider.reasoning_off_value is not None
                    else options.settings.reasoning_off_value
                )
                if off_override is not None:
                    cleaned = off_override.strip()
                    if cleaned and cleaned.lower() != "omit":
                        create_kwargs["reasoning_effort"] = cleaned
                else:
                    create_kwargs["reasoning_effort"] = "none"
            else:
                create_kwargs["reasoning_effort"] = {"max": "xhigh"}.get(effort, effort)
        sent_parallel = False
        if tools:  # 有工具时把工具描述一起发给模型（不传空列表，有些接口不接受）
            create_kwargs["tools"] = tools
            if not self._parallel_tool_calls_rejected:
                create_kwargs["parallel_tool_calls"] = True
                sent_parallel = True
        if response_format is not None:
            create_kwargs["response_format"] = response_format
        stream = None
        # 首次 + 最多分别剥离 stream_options / parallel_tool_calls / reasoning_content 各重试一次
        for _ in range(4):
            tracker = _HttpRetryTracker()
            tracker.on_request = lambda request: options.observation.start_request(
                request, request_id=options.request_id, model=options.route.name,
                protocol=options.route.provider.api, provider=options.route.provider.id,
                wire_model=options.route.model, privacy_enabled=privacy_scope is not None,
                privacy_generation=privacy_scope.generation if privacy_scope is not None else None,
            )

            def observe_response(accepted: bool) -> None:
                options.observation.response(accepted)
                if on_sent is not None:
                    on_sent(create_kwargs, accepted)

            tracker.on_response = observe_response
            token = _HTTP_RETRY_TRACKER.set(tracker)
            try:
                stream = await client.chat.completions.create(**create_kwargs)
                if on_sent is not None and not tracker.responses:
                    on_sent(create_kwargs, True)
                break
            except APIStatusError as exc:
                if on_sent is not None and not tracker.responses:
                    on_sent(create_kwargs, False)  # HTTP response proves transmission.
                err_text = f"{exc.message} {exc.body}".lower()
                if (
                    exc.status_code == 400
                    and effort is not None
                    and "reasoning_effort" in create_kwargs
                    and "reasoning_effort" in err_text
                ):
                    # Do not drop an explicit reasoning parameter silently. Future adaptive
                    # steps may avoid this rejected level; explicit baseline still errors.
                    self._rejected_reasoning_efforts.add(effort)
                    raise LLMError(
                        (
                            "Privacy-enabled API request failed"
                            if privacy_scope is not None
                            else _format_error(exc)
                        ),
                        status_code=400,
                        retryable=False,
                        kind="bad_request",
                    ) from None if privacy_scope is not None else exc
                if (
                    exc.status_code == 400
                    and sent_stream_options
                    and ("stream_options" in err_text or "include_usage" in err_text)
                ):
                    _log.warning("网关拒绝 stream_options（HTTP 400），本路由后续不再发送")
                    self._rejected_stream_options.add(route_key)
                    create_kwargs.pop("stream_options", None)
                    sent_stream_options = False
                    if retry_stats is not None:
                        retry_stats["param_fallback_count"] = (
                            retry_stats.get("param_fallback_count", 0) + 1
                        )
                    continue
                if exc.status_code == 400 and sent_parallel and "parallel_tool_calls" in err_text:
                    _log.warning("网关拒绝 parallel_tool_calls（HTTP 400），本会话后续不再发送")
                    self._parallel_tool_calls_rejected = True
                    create_kwargs.pop("parallel_tool_calls", None)
                    sent_parallel = False
                    if retry_stats is not None:
                        retry_stats["param_fallback_count"] = (
                            retry_stats.get("param_fallback_count", 0) + 1
                        )
                    continue
                if exc.status_code == 400 and injected_reasoning:
                    _log.warning("网关拒绝回传 reasoning_content（HTTP 400），本会话后续不再回传")
                    self._chat_reasoning_rejected = True
                    (
                        privacy_scope.chat_reasoning
                        if privacy_scope is not None
                        else self._chat_reasoning
                    ).clear()
                    create_kwargs["messages"] = base_messages
                    injected_reasoning = False
                    if retry_stats is not None:
                        retry_stats["param_fallback_count"] = (
                            retry_stats.get("param_fallback_count", 0) + 1
                        )
                    continue
                if exc.status_code == 400 and sent_parallel:
                    _log.warning("网关拒绝 parallel_tool_calls（HTTP 400），本会话后续不再发送")
                    self._parallel_tool_calls_rejected = True
                    create_kwargs.pop("parallel_tool_calls", None)
                    sent_parallel = False
                    if retry_stats is not None:
                        retry_stats["param_fallback_count"] = (
                            retry_stats.get("param_fallback_count", 0) + 1
                        )
                    continue
                raise LLMError(
                    (
                        "Privacy-enabled API request failed"
                        if privacy_scope is not None
                        else _format_error(exc)
                    ),
                    status_code=exc.status_code,
                    retryable=_is_retryable(exc),
                    retry_after=_retry_after_seconds(exc),
                    kind=classify_request_error(exc.status_code, retryable=_is_retryable(exc)).kind,
                ) from None if privacy_scope is not None else exc
            except OpenAIError as exc:  # 建立连接、发请求阶段失败（SDK 已按 max_retries 重试过）
                # 转成自己的异常类型，CLI 只认 LLMError，不依赖 SDK 细节
                retryable = _is_retryable(exc)
                info = classify_request_error(
                    getattr(exc, "status_code", None),
                    retryable=retryable,
                    kind="connection" if retryable else None,
                )
                raise LLMError(
                    (
                        "Privacy-enabled API request failed"
                        if privacy_scope is not None
                        else _format_error(exc)
                    ),
                    status_code=getattr(exc, "status_code", None),
                    retryable=info.retryable,
                    kind=info.kind,
                ) from None if privacy_scope is not None else exc
            finally:
                _HTTP_RETRY_TRACKER.reset(token)
                if attempt_tracker is not None:
                    attempt_tracker.requests += tracker.requests
                    attempt_tracker.backoff_ms += tracker.backoff_ms
                if retry_stats is not None and tracker.requests > 1:
                    extra_retries = tracker.requests - 1
                    retry_stats["retry_count"] = retry_stats.get("retry_count", 0) + extra_retries
                    retry_stats["retry_backoff_ms"] = (
                        retry_stats.get("retry_backoff_ms", 0) + tracker.backoff_ms
                    )
                    if retry_reasons is not None:
                        retry_reasons.extend(["http_retry"] * extra_retries)
        assert stream is not None

        text_parts: list[str] = []  # 收集这一轮的所有文本片段
        reasoning_parts: list[str] = []  # 推理模型的思考过程
        assembler = _ToolCallStreamAssembler(tools)
        tool_call_started = False  # 只在首个工具调用分片到达时发出一次时机标记
        usage: TokenUsage | None = None  # 这一轮的 Token 用量（服务端返回才有）
        finish_reason_raw: str | None = None
        response_model = ""
        try:
            async for chunk in stream:  # 服务器每送来一块数据，就进入一次循环
                if isinstance(name := getattr(chunk, "model", None), str) and name.strip():
                    response_model = name.strip()
                # 用量可能在多个块里增量/终值到达，按非破坏语义合并
                if chunk.usage is not None:
                    usage = _merge_stream_usage(usage, chunk.usage)
                if not chunk.choices:  # 有些块只有元信息、没有候选回答，跳过
                    continue
                choice = chunk.choices[0]
                fr = getattr(choice, "finish_reason", None)
                if isinstance(fr, str) and fr:
                    finish_reason_raw = fr
                delta = choice.delta  # 这一块里的增量内容

                # DeepSeek / Qwen 等 OpenAI 兼容接口把思考过程放在非标准字段里
                reasoning = getattr(delta, "reasoning_content", None)
                if isinstance(reasoning, str) and reasoning:
                    reasoning_parts.append(reasoning)
                    yield ReasoningDelta(reasoning)

                if delta.content:  # 有文本内容
                    text_parts.append(delta.content)  # 记下来
                    yield TextDelta(delta.content)  # 同时立刻交给上层打印

                # 工具调用也可能分块到达：经严格组装器校验 index/id/name/arguments
                for delta_call in delta.tool_calls or []:  # 没有工具调用时是 None
                    resolved_idx = assembler.feed(delta_call)
                    if not tool_call_started:
                        tool_call_started = True
                        yield ToolCallDelta(resolved_idx)
        except OpenAIError as exc:  # 读取流的过程中出错：交给 stream_turn 决定是否重试
            raise _StreamInterrupted(
                LLMError(
                    "Privacy-enabled API request failed"
                    if privacy_scope is not None
                    else _format_error(exc)
                ),
                exc,
            ) from None if privacy_scope is not None else exc
        finally:  # 无论正常结束、抛出异常还是被取消，都会执行
            await stream.close()  # 关闭 HTTP 流，释放连接

        try:
            tool_calls = assembler.finalize()
        except LLMError as exc:
            exc.partial_text = "".join(text_parts)
            raise
        # 产出“本轮完成”事件，带上完整文本和工具调用
        reasoning_text = "".join(reasoning_parts)
        if strict_tool_json and not tool_arguments_complete(
            [(call.name, call.arguments) for call in tool_calls]
        ):
            # 禁止把不完整工具参数送执行器；按流提前结束交给外层决定是否重试
            raise LLMError(
                "模型流在工具参数完整之前结束",
                kind="stream_drop",
                retryable=True,
                recoverable=True,
                partial_text="".join(text_parts),
            )
        self._remember_chat_reasoning(
            tool_calls,
            reasoning_text,
            store=privacy_scope.chat_reasoning if privacy_scope else None,
        )
        yield TurnComplete(
            AssistantTurn(
                content="".join(text_parts),
                tool_calls=tool_calls,
                reasoning=reasoning_text,
                response_model=response_model,
            ),
            usage=usage,
            finish_reason=normalize_finish_reason(finish_reason_raw),
        )

    async def _stream_protocol(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam] | None,
        response_format: dict[str, Any] | None,
        *,
        retry_stats: dict[str, int] | None = None,
        retry_reasons: list[str] | None = None,
        strict_tool_json: bool = False,
        options: _RequestOptions,
        privacy_scope: PrivacyScope | None = None,
        on_sent: Callable[[dict[str, Any], bool], None] | None = None,
        privacy_policy: PrivacyPolicySnapshot | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """OpenAI Chat Completions 之外的接口形式：交给协议适配器转换并请求。"""
        from xsgent import protocols

        provider, settings = options.route.provider, options.settings
        off_value = (
            provider.reasoning_off_value
            if provider.reasoning_off_value is not None
            else settings.reasoning_off_value
        )
        max_output_tokens = provider.max_output_tokens
        from xsgent.config import resolve_provider_proxy

        proxy_url, trust_env = resolve_provider_proxy(settings, provider)

        def observe_response(body: dict[str, Any], accepted: bool) -> None:
            options.observation.response(accepted)
            if on_sent is not None:
                on_sent(body, accepted)

        for attempt in range(2):
            endpoint = protocols.Endpoint(
                api=provider.api,
                base_url=provider.base_url,
                api_key=_require_provider_key(provider),
                model=options.route.model,
                proxy=proxy_url,
                trust_env=trust_env,
                timeout=float(settings.llm_timeout_seconds),
                max_retries=0 if options.sdk_retries_disabled else settings.llm_max_retries,
                max_output_tokens=max_output_tokens,
                reasoning_effort=options.effort,
                reasoning_off_value=off_value,
            )
            before_count = retry_stats.get("retry_count", 0) if retry_stats is not None else 0
            tool_events: list[StreamEvent] = []
            try:
                async for event in protocols.stream_turn(
                    endpoint,
                    cast("list[dict[str, Any]]", messages),
                    cast("list[dict[str, Any]] | None", tools),
                    response_format=response_format,
                    state=(
                        privacy_scope.protocol_states.setdefault(options.route.model, {})
                        if privacy_scope is not None
                        else self._protocol_states.setdefault(
                            (provider.id, options.route.model), {}
                        )
                    ),
                    retry_stats=retry_stats,
                    on_started=lambda request: options.observation.start_request(
                        request, request_id=options.request_id, model=options.route.name,
                        protocol=provider.api, provider=provider.id,
                        wire_model=options.route.model, privacy_enabled=privacy_scope is not None,
                        privacy_generation=privacy_scope.generation if privacy_scope else None,
                    ),
                    on_sent=observe_response,
                    guard_body=(
                        partial(guard_protocol_body, policy=privacy_policy, scope=privacy_scope)
                        if privacy_policy is not None and privacy_scope is not None
                        else None
                    ),
                ):
                    if strict_tool_json and isinstance(event, TurnComplete):
                        calls = [(c.name, c.arguments) for c in event.turn.tool_calls]
                        if not tool_arguments_complete(calls):
                            raise LLMError(
                                "模型流在工具参数完整之前结束",
                                kind="stream_drop",
                                retryable=True,
                                recoverable=True,
                            )
                    tool_events.append(event)
                    yield event
                if retry_stats is not None and retry_reasons is not None:
                    added = retry_stats.get("retry_count", 0) - before_count
                    if added > 0:
                        retry_reasons.extend(["http_retry"] * added)
                return
            except PrivacyProxyError as exc:
                raise LLMError("Privacy request blocked", kind=exc.code, retryable=False) from None
            except LLMError:
                raise
            except protocols.ProtocolStreamError as exc:  # 读流途中出错：交给外层决定是否重试
                raise _StreamInterrupted(
                    LLMError(
                        "Privacy-enabled API stream interrupted" if privacy_scope else str(exc),
                        status_code=exc.status_code,
                        retryable=True,
                        kind="stream_drop",
                    ),
                    exc,
                ) from None if privacy_scope is not None else exc
            except protocols.ProtocolError as exc:  # 请求阶段失败（适配器已按次数重试过）
                if retry_stats is not None and retry_reasons is not None:
                    added = retry_stats.get("retry_count", 0) - before_count
                    if added > 0:
                        retry_reasons.extend(["http_retry"] * added)
                if attempt == 0:
                    lower = _suggest_lower_output_tokens(str(exc), max_output_tokens)
                    if lower is not None:
                        _log.warning(
                            "输出上限被拒，调低 max_output_tokens (%s -> %d) 后重试：%s",
                            max_output_tokens,
                            lower,
                            "<redacted>" if privacy_scope else exc,
                        )
                        max_output_tokens = lower
                        if retry_stats is not None:
                            retry_stats["param_fallback_count"] = (
                                retry_stats.get("param_fallback_count", 0) + 1
                            )
                        continue
                info = classify_request_error(
                    exc.status_code,
                    retryable=exc.retryable,
                    retry_after=_retry_after_seconds(exc),
                )
                raise LLMError(
                    "Privacy-enabled API request failed" if privacy_scope else str(exc),
                    status_code=exc.status_code,
                    retryable=info.retryable,
                    kind=info.kind,
                ) from None if privacy_scope is not None else exc

    async def aclose(self) -> None:
        """关闭自己创建的 HTTP 客户端，释放连接。"""
        if self._owns_client:
            for client in self._provider_clients.values():
                await client.close()
            self._provider_clients.clear()
