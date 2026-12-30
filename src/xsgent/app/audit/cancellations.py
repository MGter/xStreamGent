"""回合取消归因（设计 0030 §4 P0-5）。

只采纳结构化原因、同一 run 的父端终止记录或旧日志唯一时间匹配；冲突与无证据保留未知，
不靠时长或自由文本猜测。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from xsgent.app.audit.events import parse_iso

_REASONS = frozenset(
    {"user_stop", "parent_cancelled", "timeout", "branch_stop", "shutdown", "hard_steer"}
)
CANONICAL_CANCEL_REASONS: frozenset[str] = _REASONS | frozenset({"unknown"})


def _extract_turn_usage(ev: dict[str, Any]) -> tuple[int | None, int | None]:
    timing = ev.get("timing_ms")
    wall = timing.get("wall") if isinstance(timing, dict) else None
    wall_ms = int(wall) if isinstance(wall, int | float) else None
    usage = ev.get("usage_delta")
    tokens = None
    if isinstance(usage, dict):
        raw = usage.get("total_tokens")
        if isinstance(raw, int | float):
            tokens = int(raw)
    return wall_ms, tokens


def cancellation_evidence(events: list[dict[str, Any]]) -> dict[str, Any]:
    """仅保留关联所需字段，不将分支自由文本或命令写入归因。"""
    turns = []
    signals = []
    children: dict[str, str] = {}
    for ev in events:
        kind = ev.get("type")
        branch = str(ev.get("branch_id") or "")
        if kind == "turn/completed" and ev.get("status") == "cancelled":
            reason = str(ev.get("cancel_reason") or "").lower()
            wall_ms, tokens = _extract_turn_usage(ev)
            turns.append(
                {
                    "at": ev.get("at"),
                    "trigger": ev.get("trigger") or "unknown",
                    "reason": reason if reason in _REASONS else "unknown",
                    "explicit": reason in _REASONS,
                    "source": str(ev.get("cancel_source") or "unknown"),
                    "run_id": str(ev.get("run_id") or "") or None,
                    "wall_ms": wall_ms,
                    "tokens": tokens,
                }
            )
        elif kind == "branch/spawned" and branch:
            children[branch] = str(ev.get("child_id") or "")
        elif kind in ("branch/completed", "branch/stopped", "subagent/completed"):
            child = ev.get("child_id") or children.get(branch)
            if not child:
                continue
            if kind == "branch/stopped":
                reason = "branch_stop"
            elif ev.get("status") == "timeout":
                reason = "timeout"
            elif ev.get("status") == "cancelled":
                raw_reason = str(ev.get("cancel_reason") or "").lower()
                reason = raw_reason if raw_reason in _REASONS else "parent_cancelled"
            else:
                continue
            signals.append(
                {
                    "child": child,
                    "at": ev.get("at"),
                    "reason": reason,
                    "run_id": str(ev.get("run_id") or "") or None,
                }
            )
    return {"turns": turns, "signals": signals}


def _iter_evidence(
    audits: list[dict[str, Any]],
) -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, list[tuple[float, str]]],
    dict[str, list[str]],
]:
    time_signals: dict[str, list[tuple[float, str]]] = defaultdict(list)
    run_signals: dict[str, list[str]] = defaultdict(list)
    turns: dict[str, list[dict[str, Any]]] = {}
    for doc in audits:
        friction = (doc.get("outcome_and_rework") or {}).get("user_friction") or {}
        evidence = friction.get("cancellation_evidence") or {}
        turns[doc["session"]["id"]] = evidence.get("turns", [])
        for signal in evidence.get("signals", []):
            run_id = signal.get("run_id")
            if run_id:
                run_signals[str(run_id)].append(str(signal["reason"]))
            if at := parse_iso(signal.get("at")):
                time_signals[signal["child"]].append((at.timestamp(), str(signal["reason"])))
    return turns, time_signals, run_signals


def _resolve_all(audits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把取消回合解析为带 basis 的确定性结论：explicit/parent_evidence/legacy/conflict/unknown。"""
    turns, time_signals, run_signals = _iter_evidence(audits)
    resolved: list[dict[str, Any]] = []
    for sid, rows in turns.items():
        # 旧日志兜底：同一子会话前后 5 秒唯一匹配，避免驻留分支跨轮误归因
        legacy_matches: dict[int, set[str]] = defaultdict(set)
        for ts, reason in time_signals.get(sid, []):
            candidates = [
                i
                for i, row in enumerate(rows)
                if row.get("trigger") == "subagent"
                and (at := parse_iso(row.get("at")))
                and abs(ts - at.timestamp()) <= 5
            ]
            if len(candidates) == 1:
                legacy_matches[candidates[0]].add(reason)
        for i, row in enumerate(rows):
            run_id = row.get("run_id")
            run_reasons = set(run_signals.get(str(run_id), [])) if run_id else set()
            explicit = bool(row.get("explicit"))
            reason = str(row.get("reason") or "unknown")
            basis = "explicit" if explicit else "unknown"
            if explicit:
                # 同 run 父端证据与显式原因不一致时计冲突并归未知
                concrete = {r for r in run_reasons if r != reason}
                if concrete:
                    reason, basis = "unknown", "conflict"
            else:
                reason_candidates: set[str] = set(run_reasons)
                candidate_basis = "parent_evidence" if run_reasons else ""
                if not run_id:
                    legacy = legacy_matches.get(i, set())
                    if legacy:
                        reason_candidates = set(legacy)
                        candidate_basis = "legacy_inferred"
                concrete = {r for r in reason_candidates if r != "unknown"}
                if len(concrete) == 1:
                    reason, basis = next(iter(concrete)), candidate_basis
                elif len(concrete) > 1:
                    reason, basis = "unknown", "conflict"
                else:
                    reason, basis = "unknown", "unknown"
            resolved.append(
                {
                    "session_id": sid,
                    "trigger": str(row.get("trigger") or "unknown"),
                    "reason": reason,
                    "basis": basis,
                    "source": str(row.get("source") or "unknown"),
                    "run_id": run_id,
                    "wall_ms": row.get("wall_ms"),
                    "tokens": row.get("tokens"),
                }
            )
    return resolved


def summarize_cancellations(audits: list[dict[str, Any]]) -> dict[str, Any]:
    """保持兼容的取消汇总（保持既有结构：total/by_reason/by_trigger）。"""
    reasons: Counter[str] = Counter()
    triggers: Counter[str] = Counter()
    for row in _resolve_all(audits):
        triggers[row["trigger"]] += 1
        reasons[row["reason"]] += 1
    return {"total": reasons.total(), "by_reason": dict(reasons), "by_trigger": dict(triggers)}


def attribute_cancellations(audits: list[dict[str, Any]]) -> dict[str, Any]:
    """设计 0030：按 trigger × reason × basis 的计数与分组用量（耗时/Token）。"""
    rows = _resolve_all(audits)
    reasons: Counter[str] = Counter()
    triggers: Counter[str] = Counter()
    bases: Counter[str] = Counter()
    matrix: dict[str, Counter[str]] = defaultdict(Counter)
    usage: dict[str, dict[str, int]] = defaultdict(
        lambda: {"turns": 0, "wall_ms": 0, "total_tokens": 0, "usage_turns": 0}
    )
    for row in rows:
        reason = row["reason"]
        reasons[reason] += 1
        triggers[row["trigger"]] += 1
        bases[row["basis"]] += 1
        matrix[row["trigger"]][reason] += 1
        bucket = usage[reason]
        bucket["turns"] += 1
        if isinstance(row.get("wall_ms"), int):
            bucket["wall_ms"] += row["wall_ms"]
        if isinstance(row.get("tokens"), int):
            bucket["total_tokens"] += row["tokens"]
            bucket["usage_turns"] += 1
    return {
        "total": len(rows),
        "by_reason": dict(reasons),
        "by_trigger": dict(triggers),
        "by_basis": dict(bases),
        "by_trigger_reason": {k: dict(v) for k, v in matrix.items()},
        "usage_by_reason": {k: dict(v) for k, v in usage.items()},
        "conflicts": bases.get("conflict", 0),
        "unknown": reasons.get("unknown", 0),
    }
