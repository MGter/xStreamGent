"""设计 0030 §4 P0-4：单步请求保护与重试预算（L0，llm.py 与协议适配器共享）。

提供可注入时钟的请求守卫：分别记录首包、最后有效片段（文本/推理/工具分片）、心跳与整次耗时；
心跳不算有效进展。observe 只在 300 秒记一次告警；enforce 支持分支剩余期限、无进展超时与
主动启用的绝对上限，并给出单层重试与退避决策。流式 Token 未实时上报，因此不做按推理 Token 熔断。
"""

from __future__ import annotations

import hashlib
import json
import random
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

REQUEST_MODES = ("off", "observe", "enforce")
DEFAULT_OBSERVE_WARN_SECONDS = 300.0
DEFAULT_ABSOLUTE_CAP_SECONDS = 600.0
DEFAULT_MAX_ATTEMPTS = 2
MAX_RETRY_AFTER_SECONDS = 30.0
RETRYABLE_KINDS = frozenset(
    {"rate_limit", "overload", "server_error", "stream_drop", "connection", "timeout"}
)


@dataclass(frozen=True)
class ErrorInfo:
    """一次请求错误的可控分类（供重试决策使用）。"""

    kind: str
    retryable: bool
    status_code: int | None = None
    retry_after: float | None = None


def classify_error(
    status_code: int | None = None,
    *,
    retryable: bool | None = None,
    stream_drop: bool = False,
    kind: str | None = None,
    retry_after: float | None = None,
) -> ErrorInfo:
    """把 HTTP 状态/流中断/显式标记归类；鉴权、参数与用户取消永不重试。"""
    if kind == "user_cancel":
        return ErrorInfo("user_cancel", False, status_code, retry_after)
    if stream_drop:
        return ErrorInfo("stream_drop", True, status_code, retry_after)
    if status_code is not None:
        if status_code in (401, 403):
            return ErrorInfo("auth", False, status_code, retry_after)
        if status_code == 429:
            return ErrorInfo("rate_limit", True, status_code, retry_after)
        if status_code == 408:
            return ErrorInfo("timeout", True, status_code, retry_after)
        if 500 <= status_code <= 599:
            return ErrorInfo("server_error", True, status_code, retry_after)
        if 400 <= status_code < 500:
            return ErrorInfo("bad_request", False, status_code, retry_after)
    if retryable is False:
        return ErrorInfo(kind or "non_retryable", False, status_code, retry_after)
    if kind is not None:
        return ErrorInfo(kind, True, status_code, retry_after)
    if retryable is True:
        # 无状态码的过载/连接失败
        return ErrorInfo("overload", True, status_code, retry_after)
    return ErrorInfo("unknown", False, status_code, retry_after)


def tool_arguments_complete(tool_calls: list[tuple[str, str]]) -> bool:
    """工具调用参数必须都是完整 JSON，才允许送执行器。"""
    for name, arguments in tool_calls:
        if not name.strip():
            return False
        try:
            parsed = json.loads(arguments or "")
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(parsed, dict):
            return False
    return True


@dataclass
class AttemptTrace:
    """一次 HTTP 尝试的计时与结果。"""

    request_id: str
    attempt: int
    route: str
    retry_layer: str = "sdk"  # sdk / l1 / none
    status: str = "running"
    started_mono: float = 0.0
    ended_mono: float | None = None
    first_progress_mono: float | None = None
    last_progress_mono: float | None = None
    last_heartbeat_mono: float | None = None
    max_gap_ms: int = 0
    visible: bool = False
    backoff_ms: int = 0
    terminate_reason: str | None = None
    http_status: int | None = None
    error_kind: str | None = None
    bottom_level_attempts: int | None = None
    warned_300: bool = False
    partial_chars: int = 0
    stream_visible: bool = False
    sent: bool | None = None
    attempt_id: str = ""
    usage: dict[str, int] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def note_usage(self, usage: dict[str, int] | None) -> None:
        """记录该守卫层 attempt 最终观测到的用量（未观测保持 None，绝不填 0）。"""
        if isinstance(usage, dict) and usage:
            self.usage = dict(usage)

    def _gap_ms(self, now: float) -> int:
        base = self.last_progress_mono if self.last_progress_mono is not None else self.started_mono
        return max(0, round((now - base) * 1000))

    def note_progress(self, now: float, *, visible: bool = False, chars: int = 0) -> None:
        """文本/推理/工具分片到达：刷新最后有效片段，心跳不算进展。"""
        if self.first_progress_mono is None:
            self.first_progress_mono = now
        if self.last_progress_mono is not None:
            self.max_gap_ms = max(self.max_gap_ms, self._gap_ms(now))
        self.last_progress_mono = now
        if chars:
            self.partial_chars += chars
        if visible:
            self.visible = True
            self.stream_visible = True

    def note_heartbeat(self, now: float) -> None:
        """心跳/空块只记录，不刷新进展时间。"""
        self.last_heartbeat_mono = now
        self.max_gap_ms = max(self.max_gap_ms, self._gap_ms(now))

    def finish(
        self,
        now: float,
        *,
        status: str,
        terminate_reason: str | None = None,
        error_kind: str | None = None,
        http_status: int | None = None,
    ) -> None:
        self.ended_mono = now
        self.status = status
        self.terminate_reason = terminate_reason
        if error_kind is not None:
            self.error_kind = error_kind
        if http_status is not None:
            self.http_status = http_status
        self.max_gap_ms = max(self.max_gap_ms, self._gap_ms(now))

    def to_payload(self, now: float | None = None) -> dict[str, Any]:
        """``llm/attempt`` 事件字段（守卫层尝试记录，不能等同物理账单）。"""
        end = self.ended_mono if self.ended_mono is not None else (now or self.started_mono)
        ttft_ms = (
            max(0, round((self.first_progress_mono - self.started_mono) * 1000))
            if self.first_progress_mono is not None
            else None
        )
        aid = self.attempt_id or f"{self.request_id}:a{self.attempt}"
        payload: dict[str, Any] = {
            "attempt_id": aid,
            "request_id": self.request_id,
            "attempt": self.attempt,
            "route": self.route,
            "retry_layer": self.retry_layer,
            "status": self.status,
            "sent": self.sent,
            "ttft_ms": ttft_ms,
            "max_gap_ms": self.max_gap_ms,
            "stream_visible": self.stream_visible,
            "backoff_ms": self.backoff_ms,
            "terminate_reason": self.terminate_reason,
            "http_status": self.http_status,
            "error_kind": self.error_kind,
            "bottom_level_attempts": self.bottom_level_attempts,
            "duration_ms": max(0, round((end - self.started_mono) * 1000)),
            "partial_chars": self.partial_chars,
            "warned_300": self.warned_300,
            "usage_known": self.usage is not None,
        }
        if self.usage is not None:
            payload["usage"] = dict(self.usage)
        return payload


@dataclass
class RequestGuard:
    """单步请求保护：支持假时钟；状态机本身不发 IO。"""

    mode: str = "enforce"
    remaining_seconds: float | None = None
    attempt_budget: int = DEFAULT_MAX_ATTEMPTS
    observe_warn_seconds: float = DEFAULT_OBSERVE_WARN_SECONDS
    no_progress_seconds: float | None = None
    absolute_cap_seconds: float | None = None
    clock: Callable[[], float] = time.monotonic
    jitter: Callable[[], float] = random.random
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 8.0
    request_id: str = field(default_factory=lambda: f"req-{secrets.token_hex(6)}")
    started_mono: float = field(init=False)
    attempts: list[AttemptTrace] = field(default_factory=list)
    _warned_300: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        self.mode = self.mode if self.mode in REQUEST_MODES else "off"
        self.attempt_budget = max(1, min(int(self.attempt_budget), DEFAULT_MAX_ATTEMPTS))
        self.started_mono = float(self.clock())

    def _now(self, now: float | None) -> float:
        return float(self.clock()) if now is None else float(now)

    def begin_attempt(
        self,
        *,
        route: str,
        retry_layer: str = "l1",
        backoff_ms: int = 0,
        now: float | None = None,
        alternative: bool = False,
    ) -> AttemptTrace:
        current = self._now(now)
        attempt = AttemptTrace(
            request_id=self.request_id,
            attempt=len(self.attempts) + 1,
            route=route,
            retry_layer=retry_layer,
            started_mono=current,
            backoff_ms=backoff_ms,
            extra={"alternative_route": alternative},
        )
        self.attempts.append(attempt)
        return attempt

    def note_progress(
        self,
        attempt: AttemptTrace,
        *,
        visible: bool = False,
        chars: int = 0,
        now: float | None = None,
    ) -> None:
        attempt.note_progress(self._now(now), visible=visible, chars=chars)

    def note_heartbeat(self, attempt: AttemptTrace, now: float | None = None) -> None:
        attempt.note_heartbeat(self._now(now))

    def check(self, attempt: AttemptTrace, now: float | None = None) -> list[str]:
        """返回本次需要处理的动作：warn_300 / no_progress / branch_deadline / absolute_cap。"""
        current = self._now(now)
        actions: list[str] = []
        elapsed = current - self.started_mono
        if (
            not self._warned_300
            and self.observe_warn_seconds > 0
            and elapsed >= self.observe_warn_seconds
        ):
            self._warned_300 = True
            attempt.warned_300 = True
            actions.append("warn_300")
        if self.mode == "enforce":
            if (
                self.remaining_seconds is not None
                and elapsed >= max(0.0, float(self.remaining_seconds))
            ):
                actions.append("branch_deadline")
            if (
                self.absolute_cap_seconds is not None
                and self.absolute_cap_seconds > 0
                and elapsed >= self.absolute_cap_seconds
            ):
                actions.append("absolute_cap")
            if self.no_progress_seconds is not None and self.no_progress_seconds > 0:
                last = attempt.last_progress_mono
                if last is None:
                    last = attempt.started_mono
                if current - last >= self.no_progress_seconds:
                    actions.append("no_progress")
        return actions

    def next_check_seconds(self, attempt: AttemptTrace, now: float | None = None) -> float:
        """距离下一次有意义检查的秒数（供流式循环等待使用）。"""
        current = self._now(now)
        deadlines: list[float] = []
        if self.observe_warn_seconds > 0 and not self._warned_300:
            deadlines.append(self.started_mono + self.observe_warn_seconds)
        if self.mode == "enforce":
            if self.remaining_seconds is not None:
                deadlines.append(self.started_mono + float(self.remaining_seconds))
            if self.absolute_cap_seconds is not None and self.absolute_cap_seconds > 0:
                deadlines.append(self.started_mono + self.absolute_cap_seconds)
            if self.no_progress_seconds is not None and self.no_progress_seconds > 0:
                anchor = (
                    attempt.last_progress_mono
                    if attempt.last_progress_mono is not None
                    else attempt.started_mono
                )
                deadlines.append(anchor + self.no_progress_seconds)
        if not deadlines:
            return 1.0
        return max(0.005, min(deadlines) - current)

    def retry_delay(self, retry_after: float | None, retry_index: int) -> float:
        """遵循 Retry-After，否则指数退避加抖动。"""
        if retry_after is not None and retry_after > 0:
            return min(float(retry_after), MAX_RETRY_AFTER_SECONDS)
        delay = self.base_delay_seconds * (2**retry_index)
        jitter = max(0.0, min(1.0, float(self.jitter())))
        return min(self.max_delay_seconds, delay + jitter * self.base_delay_seconds)

    def budget_allows(self, delay: float, now: float | None = None) -> bool:
        """剩余分支预算是否足够覆盖本次退避等待。"""
        if self.mode != "enforce" or self.remaining_seconds is None:
            return True
        current = self._now(now)
        elapsed = current - self.started_mono
        return elapsed + max(0.0, delay) < max(0.0, float(self.remaining_seconds))

    def can_retry(
        self,
        *,
        error: ErrorInfo | None = None,
        retryable: bool | None = None,
        attempts_used: int | None = None,
        emitted: bool = False,
        unsettled_tools: bool = False,
        external_risk: bool = False,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """判断是否允许下一次尝试；返回 (允许?, 原因)。"""
        info = error or ErrorInfo(
            "retryable" if retryable else "non_retryable", bool(retryable)
        )
        if info.kind == "user_cancel":
            return False, "user_cancel"
        if not info.retryable:
            return False, "non_retryable"
        if emitted:
            return False, "emitted_content"
        if unsettled_tools or external_risk:
            return False, "unsettled_effects"
        used = len(self.attempts) if attempts_used is None else attempts_used
        if used >= self.attempt_budget:
            return False, "attempt_budget_exhausted"
        if self.mode == "enforce" and self.remaining_seconds is not None:
            current = self._now(now)
            if current - self.started_mono >= max(0.0, float(self.remaining_seconds)):
                return False, "budget_exhausted"
        return True, "retry"


def request_fingerprint(messages: list[dict[str, Any]]) -> str:
    """逻辑请求指纹（脱敏：只对规范化内容做摘要，不保存原文）。"""
    raw = json.dumps(messages, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
