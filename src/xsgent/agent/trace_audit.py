"""全链路运行轨迹审计：统一记录并聚合建议曝光/改写、压缩、截断、推理策略、MCP、恢复、定时任务与远端连接。"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import uuid
from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from xsgent.config import xsgent_home

_LOCK = threading.Lock()
REWRITE_SIMILARITY_THRESHOLD = 0.45


def trace_audit_path() -> Path:
    """全局运行轨迹 JSONL 路径（跟随 ``XSGENT_HOME``）。"""
    return xsgent_home() / "trace-audit.jsonl"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_iso(ts: object) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def append_global_trace(event_type: str, **fields: Any) -> dict[str, Any]:
    """向全局 ``~/.xsgent/trace-audit.jsonl`` 追加一条轻量结构化轨迹事件。"""
    payload: dict[str, Any] = {
        "type": event_type,
        "at": str(fields.pop("at", None) or _now_iso()),
    }
    for key, value in fields.items():
        if value is not None:
            payload[key] = value
    path = trace_audit_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False)
        with _LOCK, path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    return payload


def record_trace_event(
    session: Any | None,
    event_type: str,
    **fields: Any,
) -> dict[str, Any]:
    """同时写入会话审计流（若存在）与全局运行轨迹日志。"""
    if session is not None and "session_id" not in fields:
        sid = getattr(session, "id", None)
        if sid:
            fields["session_id"] = sid
    fields.setdefault("event_id", uuid.uuid4().hex)
    payload = append_global_trace(event_type, **fields)
    if session is not None:
        append_audit = getattr(session, "append_audit_event", None)
        if callable(append_audit):
            with contextlib.suppress(Exception):
                append_audit(dict(payload))
    return payload


MAX_TRACE_LINE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class GlobalTraceSnapshot:
    events: list[dict[str, Any]]
    coverage: dict[str, Any]


def read_global_trace_snapshot(
    *,
    since_days: float | None = None,
    limit: int = 2000,
    session_id: str | None = None,
) -> GlobalTraceSnapshot:
    """按打开文件时的字节边界流式读取，先过滤再保留最近 N 条。

    正常追加发生在快照字节边界之外，不影响本次统计；不完整尾行、
    坏记录、读取错误以及数量截断都显式反映在覆盖率字段中。
    """
    path = trace_audit_path()
    as_of = datetime.now(UTC)
    cutoff = (
        as_of - timedelta(days=since_days) if since_days is not None and since_days > 0 else None
    )
    items: deque[dict[str, Any]] = deque(maxlen=limit if limit > 0 else None)
    matched = invalid = unknown_time = 0
    tail_incomplete = read_error = False
    source = "observed"
    try:
        with path.open("rb") as handle:
            remaining = os.fstat(handle.fileno()).st_size
            while remaining:
                raw = handle.readline(min(remaining, MAX_TRACE_LINE_BYTES + 1))
                if not raw:
                    read_error = True
                    break
                remaining -= len(raw)
                if len(raw) > MAX_TRACE_LINE_BYTES:
                    invalid += 1
                    # 跳过过大的单行；不要把行的后半截误当独立 JSON。
                    while remaining and not raw.endswith(b"\n"):
                        raw = handle.readline(min(remaining, MAX_TRACE_LINE_BYTES))
                        if not raw:
                            read_error = True
                            break
                        remaining -= len(raw)
                    if not raw.endswith(b"\n"):
                        tail_incomplete = True
                    continue
                if not raw.endswith(b"\n"):
                    tail_incomplete = True
                    break
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                    invalid += 1
                    continue
                if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
                    invalid += 1
                    continue
                if session_id is not None and str(obj.get("session_id") or "") != session_id:
                    continue
                if cutoff is not None:
                    dt = _parse_iso(obj.get("at"))
                    if dt is None:
                        unknown_time += 1
                        continue
                    if dt < cutoff:
                        continue
                matched += 1
                items.append(obj)
    except FileNotFoundError:
        source = "missing"
    except OSError:
        source = "unavailable"
        read_error = True
    omitted = matched - len(items)
    partial = bool(invalid or unknown_time or tail_incomplete or read_error or omitted)
    return GlobalTraceSnapshot(
        events=list(items),
        coverage={
            "source": source,
            "status": "partial" if partial else ("complete" if source == "observed" else "unknown"),
            "as_of": as_of.isoformat(),
            "matched_events": matched,
            "included_events": len(items),
            "omitted_by_limit": omitted,
            "invalid_lines": invalid,
            "unknown_timestamp_events": unknown_time,
            "incomplete_tail": tail_incomplete,
            "read_error": read_error,
            "limit": limit if limit > 0 else None,
        },
    )


def load_global_trace(
    *, since_days: float | None = None, limit: int = 2000, session_id: str | None = None
) -> list[dict[str, Any]]:
    """兼容已有只需要事件列表的调用方；报告使用带覆盖信息的快照入口。"""
    return read_global_trace_snapshot(
        since_days=since_days, limit=limit, session_id=session_id
    ).events


def suggestion_similarity(text: str, options: list[dict[str, Any]]) -> tuple[int | None, float]:
    """计算用户输入与候选建议列表的最高相似度（0~1），用于区分改写与纯自主输入。"""
    clean = text.strip()
    if not clean or not options:
        return None, 0.0
    best_idx: int | None = None
    best_ratio = 0.0
    for idx, opt in enumerate(options):
        cand = str(opt.get("text") or "").strip()
        if not cand:
            continue
        ratio = SequenceMatcher(None, clean.lower(), cand.lower()).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_idx = idx
    return best_idx, round(best_ratio, 4)


def _avg(values: Sequence[int | float]) -> int | float | None:
    if not values:
        return None
    val = sum(values) / len(values)
    return round(val) if all(isinstance(v, int) for v in values) else round(val, 4)


def _rate(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(num / den, 4)


def build_lifecycle_traces_audit(
    *,
    session_events: list[dict[str, Any]] | None = None,
    choice_events: list[dict[str, Any]] | None = None,
    global_events: list[dict[str, Any]] | None = None,
    global_coverage: dict[str, Any] | None = None,
    since_days: float | None = 30.0,
) -> dict[str, Any]:
    """聚合 8 个全链路运行轨迹维度（兼容已有 telemetry 与新增结构化事件）。"""
    choices = list(choice_events or ())
    if global_events is None:
        snapshot = read_global_trace_snapshot(since_days=since_days)
        traces = snapshot.events
        trace_coverage = snapshot.coverage
    else:
        traces = list(global_events)
        trace_coverage = global_coverage or {
            "source": "provided",
            "status": "unknown",
            "included_events": len(traces),
        }
    sess = list(session_events or ())

    # 1) 建议曝光 / 采纳 / 改写 / 忽略
    sug_shown = 0
    sug_picked = 0
    sug_rewritten = 0
    sug_custom = 0
    sug_ignored = 0
    sim_scores: list[float] = []
    for ev in choices:
        if ev.get("source") != "suggest":
            continue
        sug_shown += 1
        outcome = str(ev.get("outcome") or "")
        if outcome == "picked":
            sug_picked += 1
        elif outcome == "rewritten":
            sug_rewritten += 1
        elif outcome == "ignored":
            sug_ignored += 1
        else:
            sug_custom += 1
        sim = ev.get("similarity")
        if isinstance(sim, int | float) and outcome in ("rewritten", "custom"):
            sim_scores.append(float(sim))

    # 2) 上下文压缩质量
    comp_events: list[dict[str, Any]] = []
    comp_durations: list[int] = []
    comp_summarized = 0
    comp_kept = 0
    comp_chars: list[int] = []

    # 3) 输出过滤与读取预算截断
    # Group measurements by session, call and stage. Keep all valid evidence
    # until aggregation, rather than letting whichever event arrived first win.
    filtered: dict[tuple[str, str, str], set[tuple[int, int]]] = {}
    reread_keys: set[tuple[str, str, str]] = set()

    def add_measurement(key: tuple[str, str, str], value: Any, rank: int) -> None:
        measurements = filtered.setdefault(key, set())
        if type(value) is int and 0 <= value <= 2**63 - 1:
            measurements.add((rank, value))

    # 4) 推理档位自适应策略
    effort_total = 0
    effort_escalations = 0
    effort_applied = 0
    effort_reasons: Counter[str] = Counter()
    effort_by_mode: Counter[str] = Counter()
    effort_recent: list[dict[str, Any]] = []

    # 5) MCP 工具发现
    mcp_searches = 0
    mcp_resolutions = 0
    mcp_failures = 0
    mcp_tools_found = 0
    mcp_by_server: Counter[str] = Counter()
    mcp_recent: list[dict[str, Any]] = []

    # 6) 会话恢复
    rec_attempts = 0
    rec_repaired = 0
    rec_unknown = 0
    rec_by_reason: Counter[str] = Counter()
    rec_recent: list[dict[str, Any]] = []

    # 7) 定时任务
    sch_triggered = 0
    sch_completed = 0
    sch_skipped = 0
    sch_failed = 0
    sch_drifts: list[int] = []
    sch_recent: list[dict[str, Any]] = []

    # 8) 远端连接与沙箱
    rem_connects = 0
    rem_failures = 0
    rem_latencies: list[int] = []
    sb_inits = 0
    sb_degraded = 0
    sb_platforms: Counter[str] = Counter()
    rem_recent: list[dict[str, Any]] = []

    seen_keys: set[tuple[str, str, str]] = set()
    # Legacy trace writers mirrored one event into both logs without IDs. Match
    # only exact cross-source copies, preserving multiplicity within each log.
    legacy_session_mirrors: Counter[str] = Counter()

    def legacy_mirror_key(ev: dict[str, Any]) -> str | None:
        if not ev.get("at") or not ev.get("session_id"):
            return None
        return json.dumps(
            {k: v for k, v in ev.items() if k not in ("turn_id", "event_id")},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )

    for event_index, ev in enumerate([*sess, *traces]):
        et = str(ev.get("type") or "")
        at = str(ev.get("at") or "")
        sid = str(ev.get("session_id") or "")
        if et in (
            "compaction/completed",
            "harness/effort_policy",
            "effort/adjusted",
            "mcp/discovery",
            "session/recovered",
            "recovery/attempted",
            "schedule/triggered",
            "schedule/completed",
            "schedule/skipped",
            "schedule/failed",
            "remote/connect",
            "sandbox/init",
        ):
            dedup_key = (et, at, sid)
            if at and dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

        if et == "compaction/completed":
            comp_events.append(ev)
            comp_summarized += int(ev.get("summarized_messages", 0) or 0)
            comp_kept += int(ev.get("kept_messages", 0) or 0)
            sc = ev.get("summary_chars")
            if isinstance(sc, int | float):
                comp_chars.append(int(sc))
            dm = ev.get("duration_ms")
            if isinstance(dm, int | float) and dm >= 0:
                comp_durations.append(int(dm))
        elif et in ("context/filtered", "read/budget_capped", "tool/executed"):
            cid = str(ev.get("call_id") or "").strip()
            eid = str(ev.get("event_id") or "").strip()
            if not cid and not eid:
                mirror = legacy_mirror_key(ev)
                if mirror is not None:
                    if event_index < len(sess):
                        legacy_session_mirrors[mirror] += 1
                    elif legacy_session_mirrors[mirror] > 0:
                        legacy_session_mirrors[mirror] -= 1
                        continue
            # No stable identity means preserve distinct observations within a
            # source rather than collapsing events by timestamp alone.
            identity = f"call:{cid}" if cid else f"event:{eid}" if eid else f"row:{event_index}"
            stage = "read_cap" if et == "read/budget_capped" else "output_filter"
            key = (sid, identity, stage)
            if et in ("context/filtered", "read/budget_capped"):
                add_measurement(key, ev.get("chars_saved"), 1)
                if et == "read/budget_capped" and ev.get("reread"):
                    reread_keys.add(key)
            else:
                cmd = ev.get("cmd")
                if isinstance(cmd, dict) and cmd.get("output_compacted"):
                    raw_c = cmd.get("output_raw_chars")
                    comp_c = cmd.get("output_compacted_chars")
                    saved = (
                        max(0, raw_c - comp_c)
                        if type(raw_c) is int and type(comp_c) is int and raw_c >= 0 and comp_c >= 0
                        else None
                    )
                    add_measurement(key, saved, 2)
        elif et in ("harness/effort_policy", "effort/adjusted"):
            effort_total += 1
            reason = str(ev.get("reason") or "base")
            raw_mode = str(ev.get("mode") or "").strip().lower()
            mode = raw_mode if raw_mode in ("observe", "enforce", "off") else "unknown"
            effort_reasons[reason] += 1
            effort_by_mode[mode] += 1
            if reason.startswith("escalate"):
                effort_escalations += 1
            if ev.get("applied"):
                effort_applied += 1
            effort_recent.append(
                {
                    "at": at,
                    "phase": ev.get("phase"),
                    "mode": mode,
                    "base": ev.get("base_effort"),
                    "chosen": ev.get("chosen_effort"),
                    "reason": reason,
                    "applied": bool(ev.get("applied")),
                }
            )
        elif et == "mcp/discovery":
            action = str(ev.get("action") or "search")
            if action == "search":
                mcp_searches += 1
                mcp_tools_found += int(ev.get("found_count", 0) or 0)
            elif action == "call":
                mcp_resolutions += 1
            if ev.get("ok") is False:
                mcp_failures += 1
            srv = str(ev.get("server") or ev.get("target_source") or "")
            if srv:
                mcp_by_server[srv] += 1
            mcp_recent.append(
                {
                    "at": at,
                    "action": action,
                    "query": ev.get("query") or ev.get("target_tool") or "",
                    "found": int(ev.get("found_count", 0) or 0),
                    "server": srv,
                }
            )
        elif et in ("session/recovered", "recovery/attempted"):
            rec_attempts += 1
            rep = ev.get("repaired_call_ids")
            unk = ev.get("unknown_call_ids")
            repaired_n = (
                len(rep) if isinstance(rep, list) else int(ev.get("repaired_count", 0) or 0)
            )
            unknown_n = len(unk) if isinstance(unk, list) else int(ev.get("unknown_count", 0) or 0)
            rec_repaired += repaired_n
            rec_unknown += unknown_n
            reason = str(ev.get("reason") or "interrupted")
            rec_by_reason[reason] += 1
            rec_recent.append(
                {
                    "at": at,
                    "session_id": sid,
                    "reason": reason,
                    "repaired": repaired_n,
                }
            )
        elif et == "schedule/triggered":
            sch_triggered += 1
            drift = ev.get("drift_ms")
            if isinstance(drift, int | float):
                sch_drifts.append(int(drift))
            sch_recent.append(
                {"at": at, "task_id": ev.get("task_id"), "event": "triggered", "status": "running"}
            )
        elif et == "schedule/completed":
            sch_completed += 1
            sch_recent.append(
                {
                    "at": at,
                    "task_id": ev.get("task_id"),
                    "event": "completed",
                    "status": "ok",
                    "duration_ms": ev.get("duration_ms"),
                }
            )
        elif et == "schedule/skipped":
            sch_skipped += 1
            sch_recent.append(
                {
                    "at": at,
                    "task_id": ev.get("task_id"),
                    "event": "skipped",
                    "status": str(ev.get("reason") or "skipped"),
                }
            )
        elif et == "schedule/failed":
            sch_failed += 1
            sch_recent.append(
                {
                    "at": at,
                    "task_id": ev.get("task_id"),
                    "event": "failed",
                    "status": str(ev.get("error") or "failed")[:80],
                }
            )
        elif et == "remote/connect":
            rem_connects += 1
            if ev.get("ok") is False:
                rem_failures += 1
            dm = ev.get("duration_ms")
            if isinstance(dm, int | float) and dm >= 0:
                rem_latencies.append(int(dm))
            rem_recent.append(
                {
                    "at": at,
                    "target": ev.get("target") or "",
                    "ok": bool(ev.get("ok", True)),
                    "duration_ms": dm,
                    "error": ev.get("error") or "",
                }
            )
        elif et == "sandbox/init":
            sb_inits += 1
            if ev.get("degraded"):
                sb_degraded += 1
            plat = str(ev.get("platform") or "unknown")
            sb_platforms[plat] += 1

    output_filtered = sum(key[2] == "output_filter" for key in filtered)
    read_capped = sum(key[2] == "read_cap" for key in filtered)
    reread_after_cap = len(reread_keys)
    chars_saved = chars_saved_observed = chars_saved_missing = chars_saved_conflicts = 0
    for measurements in filtered.values():
        if not measurements:
            chars_saved_missing += 1
            continue
        if len({value for _, value in measurements}) > 1:
            chars_saved_conflicts += 1
        top_rank = max(rank for rank, _ in measurements)
        candidates = {value for rank, value in measurements if rank == top_rank}
        if len(candidates) != 1:
            # Conflicting equally authoritative measurements cannot be attributed.
            chars_saved_missing += 1
            continue
        chars_saved += next(iter(candidates))
        chars_saved_observed += 1

    return {
        "global_trace_coverage": trace_coverage,
        "suggestions": {
            "shown": sug_shown,
            "picked": sug_picked,
            "rewritten": sug_rewritten,
            "custom": sug_custom,
            "ignored": sug_ignored,
            "adopt_rate": _rate(sug_picked, sug_shown),
            "rewrite_rate": _rate(sug_rewritten, sug_shown),
            "ignore_rate": _rate(sug_ignored, sug_shown),
            "avg_similarity": _avg(sim_scores),
        },
        "compaction": {
            "count": len(comp_events),
            "summarized_messages": comp_summarized,
            "kept_messages": comp_kept,
            "avg_summary_chars": _avg(comp_chars),
            "avg_duration_ms": _avg(comp_durations),
            "recent": comp_events[-10:][::-1],
        },
        "truncation": {
            "output_filtered_count": output_filtered,
            "read_budget_capped_count": read_capped,
            "chars_saved": chars_saved,
            "chars_saved_observed": chars_saved_observed,
            "chars_saved_missing": chars_saved_missing,
            "chars_saved_conflicts": chars_saved_conflicts,
            "reread_after_cap_count": reread_after_cap,
            "reread_after_cap_rate": _rate(reread_after_cap, read_capped),
        },
        "effort_policy": {
            "total": effort_total,
            "escalations": effort_escalations,
            "applied": effort_applied,
            "by_mode": dict(effort_by_mode),
            "by_reason": dict(effort_reasons),
            "recent": effort_recent[-10:][::-1],
        },
        "mcp_discovery": {
            "searches": mcp_searches,
            "resolutions": mcp_resolutions,
            "failures": mcp_failures,
            "total_tools_found": mcp_tools_found,
            "by_server": dict(mcp_by_server),
            "recent": mcp_recent[-10:][::-1],
        },
        "recovery": {
            "attempts": rec_attempts,
            "dangling_calls_repaired": rec_repaired,
            "unknown_calls": rec_unknown,
            "by_reason": dict(rec_by_reason),
            "recent": rec_recent[-10:][::-1],
        },
        "schedules": {
            "triggered": sch_triggered,
            "completed": sch_completed,
            "skipped": sch_skipped,
            "failed": sch_failed,
            "avg_drift_ms": _avg(sch_drifts),
            "recent": sch_recent[-10:][::-1],
        },
        "remote_and_sandbox": {
            "remote_connects": rem_connects,
            "remote_failures": rem_failures,
            "remote_avg_connect_ms": _avg(rem_latencies),
            "sandbox_inits": sb_inits,
            "sandbox_degraded": sb_degraded,
            "by_platform": dict(sb_platforms),
            "recent": rem_recent[-10:][::-1],
        },
    }
