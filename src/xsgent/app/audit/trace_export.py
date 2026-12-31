"""P-TRACE-0 离线 Chrome/Perfetto 执行 Trace 安全白名单投影导出。

设计红线：
- 只接受已选会话的事件列表做严格白名单投影，绝不导出原始 JSONL 或自由文本（消息/工具参数/输出）。
- 所有进程/线程标识（pid/tid）、会话、模型、回合、调用与文件路径均使用导出期局部合成 ID / 匿名别名，
  不复用在线隐私代称，不泄露宿主真实路径或绝对墙钟时间。
- 有合法 duration_ms 的事件输出闭合 span（ph="X"，相对微秒 ts/dur）；缺失结束/耗时信息的事件
  仅输出瞬时标记（ph="i", s="t", args.incomplete=True），绝不编造 dur。
- 严格遵守 include_cost 与协作取消回调。
"""

from __future__ import annotations

import contextlib
import json
import math
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from xsgent.agent.cost import calculate_cost
from xsgent.agent.kernel.contracts import PREFIX_BREAK_REASONS
from xsgent.app.audit.events import event_paths, parse_iso
from xsgent.config import ModelPrice
from xsgent.llm import TokenUsage

_LANE_TURN = 1
_LANE_LLM = 2
_LANE_TOOL = 3
_LANE_HARNESS = 4

_LANE_NAMES: tuple[tuple[int, str], ...] = (
    (_LANE_TURN, "turn"),
    (_LANE_LLM, "llm"),
    (_LANE_TOOL, "tool"),
    (_LANE_HARNESS, "harness"),
)

_HARNESS_EVENT_TYPES = frozenset(
    {
        "compaction",
        "compaction/completed",
        "sandbox/init",
        "mcp/discovery",
        "session/recovered",
        "recovery/attempted",
    }
)


def _event_epoch_us(ev: Mapping[str, Any]) -> int | None:
    dt = parse_iso(ev.get("at"))
    if dt is None or dt.tzinfo is None:
        return None
    return round(dt.timestamp() * 1_000_000)


def _nonneg_ms(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value):
        return None
    iv = round(float(value))
    return iv if iv >= 0 else None


def _optional_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _enum(value: Any, allowed: Sequence[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "unknown"


def _duration(ev: Mapping[str, Any]) -> int | None:
    # active_ms excludes waits and cannot define a wall-time span.
    return _nonneg_ms(ev.get("duration_ms"))


def _llm_cost_usd(
    model: str | None,
    usage_dict: Mapping[str, Any],
    prices: Mapping[str, ModelPrice],
) -> tuple[float | None, bool]:
    if not model:
        return None, True
    rate = prices.get(model)
    if rate is None or rate.currency.upper() != "USD":
        return None, False
    if any(
        _optional_nonneg_int(usage_dict.get(k)) is None
        for k in ("prompt_tokens", "completion_tokens")
    ):
        return None, False
    usage = TokenUsage(
        prompt_tokens=(_optional_nonneg_int(usage_dict.get("prompt_tokens")) or 0),
        completion_tokens=(_optional_nonneg_int(usage_dict.get("completion_tokens")) or 0),
        total_tokens=(_optional_nonneg_int(usage_dict.get("total_tokens")) or 0),
        cached_tokens=(_optional_nonneg_int(usage_dict.get("cached_tokens")) or 0),
        reasoning_tokens=(_optional_nonneg_int(usage_dict.get("reasoning_tokens")) or 0),
        cache_write_tokens=_optional_nonneg_int(usage_dict.get("cache_write_tokens")),
        cache_write_5m_tokens=_optional_nonneg_int(usage_dict.get("cache_write_5m_tokens")),
        cache_write_1h_tokens=_optional_nonneg_int(usage_dict.get("cache_write_1h_tokens")),
    )
    breakdown = calculate_cost(usage, rate)
    if not breakdown.cache_write_cost_known or not math.isfinite(breakdown.total_cost):
        return None, False
    return round(breakdown.total_cost, 8), True


def project_execution_trace(
    sessions: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    *,
    alias_fn: Callable[[str, str], str],
    include_cost: bool = False,
    prices: Mapping[str, ModelPrice] | None = None,
    check_cancelled: Callable[[], None] | None = None,
    pid_offset: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """将已选会话事件白名单投影为 Chrome Trace JSON 与统计摘要。"""
    rate_map = prices or {}
    trace_events: list[dict[str, Any]] = []
    span_count = 0
    incomplete_span_count = 0
    missing_timestamp_count = 0
    llm_spans = 0
    tool_spans = 0
    harness_spans = 0
    turn_spans = 0
    total_llm_ms = 0
    total_tool_ms = 0
    prefix_break_reasons: Counter[str] = Counter()
    cache_write_total: int | None = None
    known_cost_sum = 0.0
    cost_observed_calls = 0

    for pid, (_sess_alias, events) in enumerate(sessions, start=pid_offset + 1):
        if check_cancelled is not None:
            check_cancelled()
        trace_events.append(
            {
                "ph": "M",
                "pid": pid,
                "tid": 0,
                "name": "process_name",
                "args": {"name": f"SESSION_{pid:03d}"},
            }
        )
        for tid, lane_name in _LANE_NAMES:
            trace_events.append(
                {
                    "ph": "M",
                    "pid": pid,
                    "tid": tid,
                    "name": "thread_name",
                    "args": {"name": lane_name},
                }
            )

        # 每个会话独立墙钟域；最早的可导出跨度起点为原点，不截断早期跨度。
        # 相对墙钟 + 真实耗时只能派生时间轴，不能证明跨会话时钟同步或因果。
        starts: list[int] = []
        for ev in events:
            if check_cancelled is not None:
                check_cancelled()
            if ev.get("type") not in (
                *_HARNESS_EVENT_TYPES,
                "llm/call",
                "tool/executed",
                "turn/completed",
                "turn/claim",
            ):
                continue
            ts = _event_epoch_us(ev)
            if ts is not None:
                dur = _duration(ev)
                starts.append(ts - (dur or 0) * 1000)
        origin_us = min(starts, default=0)
        completed_turns: set[str] = set()
        for ev in events:
            if ev.get("type") == "turn/completed":
                tid_raw = ev.get("turn_id")
                if isinstance(tid_raw, str) and tid_raw:
                    completed_turns.add(tid_raw)

        for ev in events:
            if check_cancelled is not None:
                check_cancelled()
            kind = ev.get("type")
            if not isinstance(kind, str):
                continue

            raw_epoch = _event_epoch_us(ev)
            if kind not in (
                *_HARNESS_EVENT_TYPES,
                "llm/call",
                "tool/executed",
                "turn/completed",
                "turn/claim",
            ):
                continue
            if raw_epoch is None:
                missing_timestamp_count += 1
                continue
            rel_us = raw_epoch - origin_us

            if kind == "llm/call":
                purpose = _enum(
                    ev.get("purpose") or "main",
                    (
                        "main",
                        "branch",
                        "router",
                        "compaction",
                        "suggest",
                        "digest",
                        "verify",
                        "title",
                        "goal",
                        "web_digest",
                    ),
                )
                raw_model = ev.get("model")
                model_str = str(raw_model) if isinstance(raw_model, str) and raw_model else None
                model_alias = alias_fn("MODEL", model_str) if model_str else None
                raw_usage = ev.get("usage")
                usage_dict: Mapping[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
                cw_val = _optional_nonneg_int(usage_dict.get("cache_write_tokens"))
                if cw_val is not None:
                    cache_write_total = (
                        cw_val if cache_write_total is None else (cache_write_total + cw_val)
                    )

                reason = (
                    _enum(ev.get("prefix_break_reason"), PREFIX_BREAK_REASONS)
                    if ev.get("prefix_break_reason") is not None
                    else None
                )
                if isinstance(reason, str) and reason and reason != "none":
                    prefix_break_reasons[reason] += 1

                args: dict[str, Any] = {
                    "purpose": purpose,
                    "status": _enum(
                        ev.get("status"),
                        (
                            "ok",
                            "error",
                            "cancelled",
                            "timeout",
                            "failed",
                            "completed",
                            "denied",
                            "blocked",
                            "interrupted",
                        ),
                    ),
                }
                if isinstance(ev.get("step"), int):
                    args["step"] = ev["step"]
                if isinstance(ev.get("turn_id"), str) and ev["turn_id"]:
                    args["turn_id"] = alias_fn("TURN", ev["turn_id"])
                if model_alias:
                    args["model"] = model_alias
                if isinstance(ev.get("protocol"), str) and ev["protocol"]:
                    args["protocol"] = _enum(
                        ev["protocol"],
                        (
                            "anthropic",
                            "openai",
                            "openai_compatible",
                            "responses",
                            "gemini",
                            "chat",
                            "chat_completions",
                        ),
                    )
                if isinstance(ev.get("finish_reason"), str) and ev["finish_reason"]:
                    args["finish_reason"] = _enum(
                        ev["finish_reason"],
                        (
                            "stop",
                            "length",
                            "tool_calls",
                            "end_turn",
                            "max_tokens",
                            "tool_use",
                            "content_filter",
                            "error",
                            "cancelled",
                        ),
                    )
                if isinstance(reason, str) and reason:
                    args["prefix_break_reason"] = reason
                if isinstance(ev.get("retry_count"), int):
                    args["retry_count"] = ev["retry_count"]
                ttft = _nonneg_ms(ev.get("ttft_ms"))
                if ttft is not None:
                    args["ttft_ms"] = ttft
                for ukey in (
                    "prompt_tokens",
                    "completion_tokens",
                    "cached_tokens",
                    "reasoning_tokens",
                ):
                    uval = _optional_nonneg_int(usage_dict.get(ukey))
                    if uval is not None:
                        args[ukey] = uval
                if cw_val is not None:
                    args["cache_write_tokens"] = cw_val
                if include_cost and usage_dict:
                    call_cost, cw_known = _llm_cost_usd(model_str, usage_dict, rate_map)
                    if call_cost is not None:
                        args["known_cost_usd"] = call_cost
                        args["cache_write_cost_known"] = cw_known
                        known_cost_sum += call_cost
                        cost_observed_calls += 1

                dur_ms = _nonneg_ms(ev.get("duration_ms"))
                if dur_ms is not None:
                    dur_us = dur_ms * 1000
                    start_us = rel_us - dur_us
                    trace_events.append(
                        {
                            "ph": "X",
                            "cat": "llm",
                            "name": f"llm:{purpose}",
                            "pid": pid,
                            "tid": _LANE_LLM,
                            "ts": start_us,
                            "dur": dur_us,
                            "args": args,
                        }
                    )
                    span_count += 1
                    llm_spans += 1
                    total_llm_ms += dur_ms
                else:
                    args["incomplete"] = True
                    trace_events.append(
                        {
                            "ph": "i",
                            "s": "t",
                            "cat": "llm",
                            "name": f"llm:{purpose}",
                            "pid": pid,
                            "tid": _LANE_LLM,
                            "ts": rel_us,
                            "args": args,
                        }
                    )
                    incomplete_span_count += 1
                    llm_spans += 1

            elif kind == "tool/executed":
                tool_name = alias_fn("TOOL", str(ev.get("tool") or ev.get("name") or "tool"))
                args = {
                    "tool": tool_name,
                    "status": _enum(
                        ev.get("status"),
                        (
                            "ok",
                            "error",
                            "cancelled",
                            "timeout",
                            "failed",
                            "completed",
                            "denied",
                            "blocked",
                            "interrupted",
                        ),
                    ),
                }
                if isinstance(ev.get("reason_code"), str) and ev["reason_code"]:
                    args["reason_code"] = _enum(
                        ev["reason_code"],
                        (
                            "OK",
                            "NONZERO_EXIT",
                            "TIMEOUT",
                            "CANCELLED",
                            "PATH_OUT_OF_BOUNDS",
                            "FILE_NOT_FOUND",
                            "PERMISSION_DENIED",
                        ),
                    )
                if isinstance(ev.get("call_id"), str) and ev["call_id"]:
                    args["call_id"] = alias_fn("CALL", ev["call_id"])
                if isinstance(ev.get("turn_id"), str) and ev["turn_id"]:
                    args["turn_id"] = alias_fn("TURN", ev["turn_id"])
                paths = list(event_paths(dict(ev), {}))
                for pkey in ("path", "file_path"):
                    pval = ev.get(pkey)
                    if isinstance(pval, str) and pval and pval not in paths:
                        paths.append(pval)
                if paths:
                    args["file_ids"] = [alias_fn("FILE", p) for p in paths]

                dur_ms = _nonneg_ms(ev.get("duration_ms"))
                if dur_ms is not None:
                    dur_us = dur_ms * 1000
                    start_us = rel_us - dur_us
                    trace_events.append(
                        {
                            "ph": "X",
                            "cat": "tool",
                            "name": f"tool:{tool_name}",
                            "pid": pid,
                            "tid": _LANE_TOOL,
                            "ts": start_us,
                            "dur": dur_us,
                            "args": args,
                        }
                    )
                    span_count += 1
                    tool_spans += 1
                    total_tool_ms += dur_ms
                else:
                    args["incomplete"] = True
                    trace_events.append(
                        {
                            "ph": "i",
                            "s": "t",
                            "cat": "tool",
                            "name": f"tool:{tool_name}",
                            "pid": pid,
                            "tid": _LANE_TOOL,
                            "ts": rel_us,
                            "args": args,
                        }
                    )
                    incomplete_span_count += 1
                    tool_spans += 1

            elif kind == "turn/completed":
                args = {}
                if isinstance(ev.get("turn_id"), str) and ev["turn_id"]:
                    args["turn_id"] = alias_fn("TURN", ev["turn_id"])
                if isinstance(ev.get("outcome"), str) and ev["outcome"]:
                    args["outcome"] = _enum(
                        ev["outcome"],
                        (
                            "completed",
                            "failed",
                            "cancelled",
                            "timed_out",
                            "interrupted",
                            "ok",
                            "error",
                        ),
                    )
                dur_ms = _duration(ev)
                if dur_ms is not None:
                    dur_us = dur_ms * 1000
                    start_us = rel_us - dur_us
                    trace_events.append(
                        {
                            "ph": "X",
                            "cat": "turn",
                            "name": "turn",
                            "pid": pid,
                            "tid": _LANE_TURN,
                            "ts": start_us,
                            "dur": dur_us,
                            "args": args,
                        }
                    )
                    span_count += 1
                    turn_spans += 1
                else:
                    args["incomplete"] = True
                    trace_events.append(
                        {
                            "ph": "i",
                            "s": "t",
                            "cat": "turn",
                            "name": "turn",
                            "pid": pid,
                            "tid": _LANE_TURN,
                            "ts": rel_us,
                            "args": args,
                        }
                    )
                    incomplete_span_count += 1
                    turn_spans += 1

            elif kind == "turn/claim":
                tid_raw = ev.get("turn_id")
                if isinstance(tid_raw, str) and tid_raw and tid_raw in completed_turns:
                    continue
                args = {"incomplete": True}
                if isinstance(tid_raw, str) and tid_raw:
                    args["turn_id"] = alias_fn("TURN", tid_raw)
                trace_events.append(
                    {
                        "ph": "i",
                        "s": "t",
                        "cat": "turn",
                        "name": "turn:uncompleted",
                        "pid": pid,
                        "tid": _LANE_TURN,
                        "ts": rel_us,
                        "args": args,
                    }
                )
                incomplete_span_count += 1
                turn_spans += 1

            elif kind in _HARNESS_EVENT_TYPES:
                args = {"event": kind}
                if isinstance(ev.get("trigger"), str) and ev["trigger"]:
                    args["trigger"] = _enum(
                        ev["trigger"], ("manual", "auto", "threshold", "budget", "context_limit")
                    )
                dur_ms = _nonneg_ms(ev.get("duration_ms"))
                if dur_ms is not None:
                    dur_us = dur_ms * 1000
                    start_us = rel_us - dur_us
                    trace_events.append(
                        {
                            "ph": "X",
                            "cat": "harness",
                            "name": kind,
                            "pid": pid,
                            "tid": _LANE_HARNESS,
                            "ts": start_us,
                            "dur": dur_us,
                            "args": args,
                        }
                    )
                    span_count += 1
                    harness_spans += 1
                else:
                    args["incomplete"] = True
                    trace_events.append(
                        {
                            "ph": "i",
                            "s": "t",
                            "cat": "harness",
                            "name": kind,
                            "pid": pid,
                            "tid": _LANE_HARNESS,
                            "ts": rel_us,
                            "args": args,
                        }
                    )
                    incomplete_span_count += 1
                    harness_spans += 1

    chrome_doc: dict[str, Any] = {
        "displayTimeUnit": "ms",
        "traceEvents": trace_events,
        "metadata": {
            "schema_version": "1.0",
            "relative_time_us": True,
            "clock_basis": "per_session_wall_clock_derived",
            "cross_session_clock_aligned": False,
            "session_count": len(sessions),
            "include_cost": include_cost,
        },
    }
    summary_doc: dict[str, Any] = {
        "schema_version": "1.0",
        "session_count": len(sessions),
        "span_count": span_count,
        "incomplete_span_count": incomplete_span_count,
        "missing_timestamp_count": missing_timestamp_count,
        "llm_spans": llm_spans,
        "tool_spans": tool_spans,
        "harness_spans": harness_spans,
        "turn_spans": turn_spans,
        "total_llm_ms": total_llm_ms,
        "total_tool_ms": total_tool_ms,
        "cache_write_tokens": cache_write_total,
        "prefix_break_reasons": dict(sorted(prefix_break_reasons.items())),
        **(
            {
                "known_cost_usd": round(known_cost_sum, 6) if cost_observed_calls else None,
                "cost_observed_calls": cost_observed_calls,
            }
            if include_cost
            else {}
        ),
    }
    return chrome_doc, summary_doc


def merge_trace_projections(
    parts: Sequence[tuple[dict[str, Any], dict[str, Any]]], *, include_cost: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Merge only safe projections, whose independent pids were assigned on input."""
    chrome, summary = project_execution_trace(
        [], alias_fn=lambda _k, _v: "", include_cost=include_cost
    )
    for doc, row in parts:
        chrome["traceEvents"].extend(doc["traceEvents"])
        for key in (
            "session_count",
            "span_count",
            "incomplete_span_count",
            "missing_timestamp_count",
            "llm_spans",
            "tool_spans",
            "harness_spans",
            "turn_spans",
            "total_llm_ms",
            "total_tool_ms",
        ):
            summary[key] += row[key]
        for key in ("cache_write_tokens", "known_cost_usd", "cost_observed_calls"):
            if key in row and row[key] is not None:
                summary[key] = (summary.get(key) or 0) + row[key]
        for reason, count in row["prefix_break_reasons"].items():
            counts = summary["prefix_break_reasons"]
            counts[reason] = counts.get(reason, 0) + count
    chrome["metadata"]["session_count"] = summary["session_count"]
    return chrome, summary


def _empty_trace_summary(*, include_cost: bool) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "session_count": 0,
        "span_count": 0,
        "incomplete_span_count": 0,
        "missing_timestamp_count": 0,
        "llm_spans": 0,
        "tool_spans": 0,
        "harness_spans": 0,
        "turn_spans": 0,
        "total_llm_ms": 0,
        "total_tool_ms": 0,
        "cache_write_tokens": None,
        "prefix_break_reasons": {},
        **(
            {
                "known_cost_usd": None,
                "cost_observed_calls": 0,
            }
            if include_cost
            else {}
        ),
    }


def _accumulate_trace_summary(target: dict[str, Any], row: Mapping[str, Any]) -> None:
    for key in (
        "session_count",
        "span_count",
        "incomplete_span_count",
        "missing_timestamp_count",
        "llm_spans",
        "tool_spans",
        "harness_spans",
        "turn_spans",
        "total_llm_ms",
        "total_tool_ms",
    ):
        target[key] += int(row.get(key) or 0)
    if row.get("cache_write_tokens") is not None:
        prev_cw = target.get("cache_write_tokens")
        target["cache_write_tokens"] = (prev_cw or 0) + int(row["cache_write_tokens"])
    if "known_cost_usd" in target and row.get("known_cost_usd") is not None:
        prev_cost = target.get("known_cost_usd")
        target["known_cost_usd"] = round((prev_cost or 0.0) + float(row["known_cost_usd"]), 6)
    if "cost_observed_calls" in target and row.get("cost_observed_calls") is not None:
        target["cost_observed_calls"] = int(target.get("cost_observed_calls") or 0) + int(
            row["cost_observed_calls"]
        )
    for reason, count in (row.get("prefix_break_reasons") or {}).items():
        counts = target["prefix_break_reasons"]
        counts[reason] = counts.get(reason, 0) + int(count)


class StreamingChromeTraceWriter:
    """Incremental Chrome/Perfetto JSON writer with bounded memory usage.

    逐会话投影并写入临时文件；内存上限取决于单会话投影，不是整条管线 O(1)。
    """

    def __init__(
        self,
        *,
        include_cost: bool = False,
        target_path: Path | None = None,
    ) -> None:
        self._include_cost = include_cost
        self._summary = _empty_trace_summary(include_cost=include_cost)
        self._event_count = 0
        self._finished = False
        if target_path is not None:
            self._fp = target_path.open("x+b")
        else:
            self._fp = tempfile.SpooledTemporaryFile(  # noqa: SIM115
                max_size=2 * 1024 * 1024, mode="w+b"
            )
        self._fp.write(b'{"displayTimeUnit":"ms","traceEvents":[')

    @property
    def event_count(self) -> int:
        return self._event_count

    def write_session(
        self,
        sess_alias: str,
        events: Sequence[Mapping[str, Any]],
        *,
        alias_fn: Callable[[str, str], str],
        prices: Mapping[str, ModelPrice] | None = None,
        check_cancelled: Callable[[], None] | None = None,
        pid_offset: int = 0,
    ) -> dict[str, Any]:
        """Project one session and stream its trace events immediately to disk."""
        if self._finished:
            raise RuntimeError("StreamingChromeTraceWriter is already finished")
        chrome_doc, row_summary = project_execution_trace(
            [(sess_alias, events)],
            alias_fn=alias_fn,
            include_cost=self._include_cost,
            prices=prices,
            check_cancelled=check_cancelled,
            pid_offset=pid_offset,
        )
        for ev in chrome_doc["traceEvents"]:
            if check_cancelled is not None:
                check_cancelled()
            prefix = b"," if self._event_count > 0 else b""
            chunk = json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._fp.write(prefix + chunk)
            self._event_count += 1
        _accumulate_trace_summary(self._summary, row_summary)
        return row_summary

    def finish(self) -> dict[str, Any]:
        """Finalize the Chrome Trace JSON envelope and return the merged summary."""
        if not self._finished:
            metadata = {
                "schema_version": "1.0",
                "relative_time_us": True,
                "clock_basis": "per_session_wall_clock_derived",
                "cross_session_clock_aligned": False,
                "session_count": self._summary["session_count"],
                "include_cost": self._include_cost,
                "streamed": True,
            }
            meta_bytes = json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            self._fp.write(b'],"metadata":' + meta_bytes + b"}")
            self._fp.flush()
            self._finished = True
        return dict(self._summary)

    def iter_bytes(self, chunk_size: int = 65536) -> Iterator[bytes]:
        """Yield raw UTF-8 bytes of the finalized trace file in bounded chunks."""
        if not self._finished:
            self.finish()
        self._fp.seek(0)
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        while True:
            chunk = self._fp.read(chunk_size)
            if not chunk:
                break
            yield chunk

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._fp.close()

    def __enter__(self) -> StreamingChromeTraceWriter:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def validate_chrome_trace_perfetto(
    doc_or_path: Mapping[str, Any] | Path | str,
) -> dict[str, Any]:
    """Validate our emitted M/X/i trace subset locally; not an actual Perfetto import."""
    if isinstance(doc_or_path, (Path, str)):
        try:
            doc: Any = json.loads(Path(doc_or_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"valid": False, "errors": ["invalid_trace_json"], "event_count": 0}
    else:
        doc = doc_or_path

    errors: list[str] = []
    if not isinstance(doc, Mapping):
        return {
            "valid": False,
            "errors": ["top_level_not_object"],
            "event_count": 0,
            "complete_spans": 0,
            "instant_events": 0,
            "metadata_events": 0,
            "pids": [],
        }

    unit = doc.get("displayTimeUnit")
    if unit not in ("ms", "ns"):
        errors.append("invalid_displayTimeUnit")

    events = doc.get("traceEvents")
    if not isinstance(events, list):
        errors.append("traceEvents_not_list")
        return {
            "valid": False,
            "errors": errors,
            "event_count": 0,
            "complete_spans": 0,
            "instant_events": 0,
            "metadata_events": 0,
            "pids": [],
        }

    complete_spans = 0
    instant_events = 0
    metadata_events = 0
    proc_meta_pids: set[int] = set()
    thread_meta_keys: set[tuple[int, int]] = set()
    used_pids: set[int] = set()
    used_threads: set[tuple[int, int]] = set()

    for idx, ev in enumerate(events):
        if not isinstance(ev, Mapping):
            errors.append(f"event_{idx}_not_object")
            continue
        ph = ev.get("ph")
        pid = ev.get("pid")
        tid = ev.get("tid")
        name = ev.get("name")
        if not isinstance(ph, str) or ph not in ("M", "X", "i"):
            errors.append(f"event_{idx}_invalid_ph")
            continue
        if isinstance(pid, bool) or not isinstance(pid, int):
            errors.append(f"event_{idx}_invalid_pid")
            continue
        if isinstance(tid, bool) or not isinstance(tid, int):
            errors.append(f"event_{idx}_invalid_tid")
            continue
        if not isinstance(name, str) or not name:
            errors.append(f"event_{idx}_missing_name")
            continue

        if ph == "M":
            metadata_events += 1
            args = ev.get("args")
            if not isinstance(args, Mapping) or not isinstance(args.get("name"), str):
                errors.append(f"event_{idx}_metadata_missing_args_name")
            if name == "process_name":
                proc_meta_pids.add(pid)
            elif name == "thread_name":
                thread_meta_keys.add((pid, tid))
        elif ph == "X":
            complete_spans += 1
            used_pids.add(pid)
            used_threads.add((pid, tid))
            ts = ev.get("ts")
            dur = ev.get("dur")
            if (
                isinstance(ts, bool)
                or not isinstance(ts, int | float)
                or not math.isfinite(ts)
                or ts < 0
            ):
                errors.append(f"event_{idx}_invalid_ts")
            if (
                isinstance(dur, bool)
                or not isinstance(dur, int | float)
                or not math.isfinite(dur)
                or dur < 0
            ):
                errors.append(f"event_{idx}_invalid_dur")
        elif ph == "i":
            instant_events += 1
            used_pids.add(pid)
            used_threads.add((pid, tid))
            ts = ev.get("ts")
            if (
                isinstance(ts, bool)
                or not isinstance(ts, int | float)
                or not math.isfinite(ts)
                or ts < 0
            ):
                errors.append(f"event_{idx}_invalid_ts")
            if "dur" in ev:
                errors.append(f"event_{idx}_instant_must_not_have_dur")
            scope = ev.get("s")
            if scope not in ("g", "p", "t"):
                errors.append(f"event_{idx}_invalid_instant_scope")

    for pid in sorted(used_pids - proc_meta_pids):
        errors.append(f"missing_process_name_for_pid:{pid}")
    for pid, tid in sorted(used_threads - thread_meta_keys):
        errors.append(f"missing_thread_name_for_pid_tid:{pid}:{tid}")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "event_count": len(events),
        "complete_spans": complete_spans,
        "instant_events": instant_events,
        "metadata_events": metadata_events,
        "pids": sorted(used_pids | proc_meta_pids),
    }
