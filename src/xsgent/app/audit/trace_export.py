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

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from xsgent.agent.cost import calculate_cost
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
    dt = parse_iso(ev.get("at") or ev.get("started_at"))
    if dt is None:
        return None
    return round(dt.timestamp() * 1_000_000)


def _nonneg_ms(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    iv = round(float(value))
    return iv if iv >= 0 else None


def _optional_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _llm_cost_usd(
    model: str | None,
    usage_dict: Mapping[str, Any],
    prices: Mapping[str, ModelPrice],
) -> tuple[float | None, bool]:
    if not model:
        return None, True
    rate = prices.get(model)
    if rate is None:
        return None, True
    usage = TokenUsage(
        prompt_tokens=max(0, int(usage_dict.get("prompt_tokens") or 0)),
        completion_tokens=max(0, int(usage_dict.get("completion_tokens") or 0)),
        total_tokens=max(0, int(usage_dict.get("total_tokens") or 0)),
        cached_tokens=max(0, int(usage_dict.get("cached_tokens") or 0)),
        reasoning_tokens=max(0, int(usage_dict.get("reasoning_tokens") or 0)),
        cache_write_tokens=_optional_nonneg_int(usage_dict.get("cache_write_tokens")),
        cache_write_5m_tokens=_optional_nonneg_int(usage_dict.get("cache_write_5m_tokens")),
        cache_write_1h_tokens=_optional_nonneg_int(usage_dict.get("cache_write_1h_tokens")),
    )
    breakdown = calculate_cost(usage, rate)
    return round(breakdown.total_cost, 8), breakdown.cache_write_cost_known


def project_execution_trace(
    sessions: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    *,
    alias_fn: Callable[[str, str], str],
    include_cost: bool = False,
    prices: Mapping[str, ModelPrice] | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """将已选会话事件白名单投影为 Chrome Trace JSON 与统计摘要。"""
    rate_map = prices or {}
    # 计算整个导出集的最早时间戳作为相对微秒原点（不暴露绝对墙钟）。
    min_epoch_us: int | None = None
    for _sess_alias, events in sessions:
        if check_cancelled is not None:
            check_cancelled()
        for ev in events:
            ts = _event_epoch_us(ev)
            if ts is not None and (min_epoch_us is None or ts < min_epoch_us):
                min_epoch_us = ts
    origin_us = min_epoch_us or 0

    trace_events: list[dict[str, Any]] = []
    span_count = 0
    incomplete_span_count = 0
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

    for pid, (sess_alias, events) in enumerate(sessions, start=1):
        if check_cancelled is not None:
            check_cancelled()
        trace_events.append(
            {
                "ph": "M",
                "pid": pid,
                "tid": 0,
                "name": "process_name",
                "args": {"name": sess_alias},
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

        completed_turns: set[str] = set()
        for ev in events:
            if ev.get("type") == "turn/completed":
                tid_raw = ev.get("turn_id")
                if isinstance(tid_raw, str) and tid_raw:
                    completed_turns.add(tid_raw)

        seq_cursor_us = 0
        for ev in events:
            if check_cancelled is not None:
                check_cancelled()
            kind = ev.get("type")
            if not isinstance(kind, str):
                continue

            raw_epoch = _event_epoch_us(ev)
            rel_us = max(0, raw_epoch - origin_us) if raw_epoch is not None else seq_cursor_us
            seq_cursor_us = max(seq_cursor_us, rel_us)

            if kind == "llm/call":
                purpose = str(ev.get("purpose") or "main")
                raw_model = ev.get("model")
                model_str = str(raw_model) if isinstance(raw_model, str) and raw_model else None
                model_alias = alias_fn("MODEL", model_str) if model_str else None
                raw_usage = ev.get("usage")
                usage_dict: Mapping[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
                cw_val = _optional_nonneg_int(usage_dict.get("cache_write_tokens"))
                if cw_val is not None:
                    cache_write_total = cw_val if cache_write_total is None else (
                        cache_write_total + cw_val
                    )

                reason = ev.get("prefix_break_reason")
                if isinstance(reason, str) and reason and reason != "none":
                    prefix_break_reasons[reason] += 1

                args: dict[str, Any] = {
                    "purpose": purpose,
                    "status": str(ev.get("status") or "unknown"),
                }
                if isinstance(ev.get("step"), int):
                    args["step"] = ev["step"]
                if isinstance(ev.get("turn_id"), str) and ev["turn_id"]:
                    args["turn_id"] = alias_fn("TURN", ev["turn_id"])
                if model_alias:
                    args["model"] = model_alias
                if isinstance(ev.get("protocol"), str) and ev["protocol"]:
                    args["protocol"] = ev["protocol"]
                if isinstance(ev.get("finish_reason"), str) and ev["finish_reason"]:
                    args["finish_reason"] = ev["finish_reason"]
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
                    start_us = max(0, rel_us - dur_us)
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
                tool_name = str(ev.get("tool") or ev.get("name") or "tool")
                args = {
                    "tool": tool_name,
                    "status": str(ev.get("status") or "unknown"),
                }
                if isinstance(ev.get("reason_code"), str) and ev["reason_code"]:
                    args["reason_code"] = ev["reason_code"]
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
                    start_us = max(0, rel_us - dur_us)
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
                    args["outcome"] = ev["outcome"]
                dur_ms = _nonneg_ms(ev.get("duration_ms") or ev.get("active_ms"))
                if dur_ms is not None:
                    dur_us = dur_ms * 1000
                    start_us = max(0, rel_us - dur_us)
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
                    args["trigger"] = ev["trigger"]
                dur_ms = _nonneg_ms(ev.get("duration_ms"))
                if dur_ms is not None:
                    dur_us = dur_ms * 1000
                    start_us = max(0, rel_us - dur_us)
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
            "session_count": len(sessions),
            "include_cost": include_cost,
        },
    }
    summary_doc: dict[str, Any] = {
        "schema_version": "1.0",
        "session_count": len(sessions),
        "span_count": span_count,
        "incomplete_span_count": incomplete_span_count,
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
