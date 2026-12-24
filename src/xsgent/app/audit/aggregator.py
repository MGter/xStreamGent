"""会话审计归约引擎（设计 0010 §5–§6）。

从会话 JSONL（含子代理树与蜂群任务板）归约生成统一 ``audit`` 字典：
- 新会话（含 ``turn/completed`` / ``tool/executed`` 等事件）：``data_completeness = "full"``；
- 升级前老会话：自动降级为 ``legacy_mode``（``data_completeness = "partial (legacy)"``），
  只统计真实存在的信息，绝不伪造耗时；
- 仅在显式 ``correlate_runtime_log=True`` 时扫描 ``~/.xsgent/logs/xsgent.log*`` 回补耗时。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from xsgent import __version__
from xsgent.agent.cost import calculate_cost, cost_to_dict
from xsgent.agent.magpie_prices import magpie_prices
from xsgent.agent.session import SessionError, SessionStore
from xsgent.agent.telemetry import (
    ACTIVITY_BUCKETS,
    HARNESS_BUCKETS,
    classify_tool_error_text,
    extract_command_prefix,
    extract_exit_code,
    latency_histogram,
    normalize_command_prefix,
    summarize_percentiles,
)
from xsgent.app.audit.behavior import (
    collect_behavior,
    compute_behavior_metrics,
    merge_behavior,
)
from xsgent.app.audit.review import load_review
from xsgent.app.audit.rsi import compute_rsi_from_audits
from xsgent.app.audit.sensors import evaluate_findings, skill_window_progress
from xsgent.config import ModelPrice, xsgent_home
from xsgent.llm import TokenUsage
from xsgent.status import is_verify_command

_RE_RUNTIME_TURN = re.compile(r"回合(?:结束|失败|取消)\s+session=(\S+)\s+耗时([\d.]+)s")
_RE_RUNTIME_LLM = re.compile(r"模型回复\s+session=(\S+).*?耗时([\d.]+)s")
_RE_RUNTIME_TOOL = re.compile(r"工具结束\s+session=(\S+)\s+(\S+)\s+耗时([\d.]+)s")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and "type" in obj:
                events.append(obj)
    except OSError:
        return []
    return events


def _parse_iso(ts: object) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _correlate_runtime_log(session_id: str, log_dir: Path | None = None) -> dict[str, Any]:
    """按 session=<id> 扫描 ``~/.xsgent/logs/xsgent.log*``，回补尚未轮转掉的耗时。"""
    base = log_dir if log_dir is not None else xsgent_home() / "logs"
    result: dict[str, Any] = {"source": "xsgent.log", "turns_ms": [], "llm_ms": [], "tools_ms": {}}
    if not base.is_dir():
        return result
    files = sorted(base.glob("xsgent.log*"))
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if f"session={session_id}" not in line:
                continue
            m_turn = _RE_RUNTIME_TURN.search(line)
            if m_turn and m_turn.group(1) == session_id:
                result["turns_ms"].append(round(float(m_turn.group(2)) * 1000))
                continue
            m_llm = _RE_RUNTIME_LLM.search(line)
            if m_llm and m_llm.group(1) == session_id:
                result["llm_ms"].append(round(float(m_llm.group(2)) * 1000))
                continue
            m_tool = _RE_RUNTIME_TOOL.search(line)
            if m_tool and m_tool.group(1) == session_id:
                tool_name = m_tool.group(2)
                result["tools_ms"].setdefault(tool_name, []).append(
                    round(float(m_tool.group(3)) * 1000)
                )
    return result


def _usage_add(target: dict[str, int], raw: dict[str, Any] | None) -> None:
    if not isinstance(raw, dict):
        return
    for key in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cached_tokens",
        "reasoning_tokens",
    ):
        try:
            target[key] += int(raw.get(key, 0) or 0)
        except (TypeError, ValueError):
            continue


def _empty_usage() -> dict[str, int]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
    }


def _mcp_server_from_tool(tool_name: str) -> str | None:
    if tool_name.startswith("mcp__"):
        parts = tool_name[5:].split("__", 1)
        if parts[0]:
            return parts[0]
    return None


def _build_legacy_tool_records(
    events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """从旧会话的 assistant/tool 消息对反推工具调用与技能使用（不伪造耗时）。"""
    calls_by_id: dict[str, dict[str, Any]] = {}
    tool_events: list[dict[str, Any]] = []
    skill_events: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("type") != "message":
            continue
        msg = ev.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant":
            for call in msg.get("tool_calls") or ():
                if not isinstance(call, dict):
                    continue
                raw_fn = call.get("function")
                fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
                cid = str(call.get("id") or "")
                if cid:
                    calls_by_id[cid] = {
                        "name": str(fn.get("name") or ""),
                        "arguments": str(fn.get("arguments") or "{}"),
                    }
        elif role == "tool":
            cid = str(msg.get("tool_call_id") or "")
            info = calls_by_id.pop(cid, None)
            if info is None:
                continue
            name = info["name"]
            args_raw = info["arguments"]
            content = str(msg.get("content") or "")
            try:
                args = json.loads(args_raw) if args_raw else {}
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}

            status = "ok"
            reason = "OK"
            if content.startswith("（未重复读取）"):
                status, reason = "dedup_hit", "READ_DEDUP_HIT"
            elif content.startswith("错误"):
                st_enum, rc_enum = classify_tool_error_text(name, content)
                status, reason = st_enum.value, rc_enum.value

            rec: dict[str, Any] = {
                "type": "tool/executed",
                "at": ev.get("at"),
                "call_id": cid,
                "tool": name,
                "source": f"mcp:{s}" if (s := _mcp_server_from_tool(name)) else "builtin",
                "activity": "mcp" if _mcp_server_from_tool(name) else "other",
                "status": status,
                "reason_code": reason,
                "duration_ms": None,
                "exec_ms": None,
                "approval_wait_ms": 0,
                "args_bytes": len(args_raw),
                "output_chars": len(content),
                "dedup_hit": status == "dedup_hit",
                "syntax_error_detected": False,
                "legacy": True,
            }
            if name == "run_command":
                cmd_text = str(args.get("command") or "")
                exit_code = extract_exit_code(content)
                timed_out = "命令执行超时" in content
                if timed_out:
                    status, reason = "timeout", "COMMAND_TIMEOUT"
                elif exit_code is not None and exit_code != 0 and status == "ok":
                    status, reason = "failed", "NONZERO_EXIT"
                rec["status"] = status
                rec["reason_code"] = reason
                m_ref = re.search(r"ref=(out-\d+)", content)
                rec["cmd"] = {
                    "command_preview": " ".join(cmd_text.split())[:160],
                    "command_prefix": extract_command_prefix(cmd_text),
                    "is_verify": is_verify_command(cmd_text),
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "timeout_seconds": args.get("timeout_seconds"),
                    "background": bool(args.get("background")),
                    "output_compacted": bool(m_ref),
                    "filter_pack": None,
                    "spill_ref": m_ref.group(1) if m_ref else None,
                }
            tool_events.append(rec)
            if name == "skill" and isinstance(args.get("name"), str):
                skill_events.append(
                    {
                        "skill_name": args["name"],
                        "source": "unknown",
                        "channel": "tool_call",
                        "ok": status == "ok",
                    }
                )
    return tool_events, skill_events


def _load_swarm_board_stats(store: SessionStore, session_id: str) -> dict[str, Any] | None:
    swarm_dir = store.path_for(session_id).with_suffix("") / "swarm"
    if not swarm_dir.is_dir():
        return None
    files = sorted(swarm_dir.glob("*.jsonl"))
    if not files:
        return None
    tasks: dict[str, dict[str, Any]] = {}
    posts = 0
    approvals = 0
    rejections = 0
    for f in files:
        for ev in _read_jsonl(f):
            if ev.get("type") == "post":
                posts += 1
            elif ev.get("type") == "task" and isinstance(ev.get("task"), dict):
                t = ev["task"]
                if isinstance(t.get("id"), str):
                    tasks[t["id"]] = t
                if ev.get("action") == "approve":
                    approvals += 1
                elif ev.get("action") == "reject":
                    rejections += 1
    by_status = Counter(str(t.get("status") or "unknown") for t in tasks.values())
    return {
        "files": [f.name for f in files],
        "tasks_total": len(tasks),
        "by_status": dict(by_status),
        "total_attempts": sum(int(t.get("attempt", 0) or 0) for t in tasks.values()),
        "review_approvals": approvals,
        "review_rejections": rejections,
        "posts": posts,
    }


def _collect_children(
    store: SessionStore, events: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    started: dict[str, dict[str, Any]] = {}
    completed: dict[str, dict[str, Any]] = {}
    for ev in events:
        cid = ev.get("child_id")
        if not isinstance(cid, str):
            continue
        if ev.get("type") == "subagent/started":
            started[cid] = ev
        elif ev.get("type") == "subagent/completed":
            completed[cid] = ev

    tree: list[dict[str, Any]] = []
    summary = {
        "count": 0,
        "completed": 0,
        "failed": 0,
        "timeout": 0,
        "cancelled": 0,
        "unknown": 0,
        "worktree_used": 0,
        "worktree_merged": 0,
    }
    by_role: dict[str, dict[str, Any]] = {}

    for cid in dict.fromkeys([*started, *completed]):
        st = started.get(cid, {})
        dn = completed.get(cid, {})
        status = str(dn.get("status") or "unknown")
        role = str(dn.get("role") or st.get("role") or "general")
        isolation = str(dn.get("isolation") or st.get("isolation") or "none")
        raw_usage = dn.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        node = {
            "child_id": cid,
            "label": dn.get("label") or st.get("label") or cid,
            "description": dn.get("description") or st.get("description") or "",
            "kind": dn.get("kind") or st.get("kind") or "subagent",
            "role": role,
            "model": dn.get("model") or st.get("model"),
            "reasoning_effort": dn.get("reasoning_effort") or st.get("reasoning_effort"),
            "isolation": isolation,
            "status": status,
            "failure_code": dn.get("failure_code"),
            "wall_ms": dn.get("wall_ms"),
            "active_ms": dn.get("active_ms"),
            "approval_wait_ms": dn.get("approval_wait_ms"),
            "llm_ms": dn.get("llm_ms"),
            "tool_wall_ms": dn.get("tool_wall_ms"),
            "usage": {
                "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
                "total_tokens": int(usage.get("total_tokens", 0) or 0),
                "cached_tokens": int(usage.get("cached_tokens", 0) or 0),
                "reasoning_tokens": int(usage.get("reasoning_tokens", 0) or 0),
            },
            "counts": dn.get("counts"),
            "worktree": dn.get("worktree"),
            "started_at": st.get("at"),
            "completed_at": dn.get("at"),
        }
        tree.append(node)
        summary["count"] += 1
        bucket = status if status in summary else "unknown"
        summary[bucket] += 1
        if isolation == "worktree":
            summary["worktree_used"] += 1
        if isinstance(node["worktree"], dict) and node["worktree"].get("merged"):
            summary["worktree_merged"] += 1

        r = by_role.setdefault(
            role,
            {"role": role, "count": 0, "failed": 0, "total_tokens": 0, "wall_ms_total": 0},
        )
        r["count"] += 1
        if status in ("failed", "timeout"):
            r["failed"] += 1
        r["total_tokens"] += node["usage"]["total_tokens"]
        if isinstance(node["wall_ms"], int | float):
            r["wall_ms_total"] += int(node["wall_ms"])

    del store
    return tree, {
        "summary": summary,
        "by_role": sorted(by_role.values(), key=lambda x: -x["count"]),
    }


def build_session_audit(
    store: SessionStore,
    session_id: str,
    *,
    price: ModelPrice | None = None,
    include_messages: bool = False,
    correlate_runtime_log: bool = False,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """构建单会话完整审计文档（v1.0）。"""
    path = store.path_for(session_id)
    if not path.is_file():
        raise SessionError(f"会话不存在：{session_id}")
    events = _read_jsonl(path)
    meta = next((ev for ev in events if ev.get("type") == "meta"), {})
    if not meta:
        raise SessionError(f"会话文件缺少 meta 记录：{path}")

    turn_events = [ev for ev in events if ev.get("type") == "turn/completed"]
    llm_events = [ev for ev in events if ev.get("type") == "llm/call"]
    tool_events = [ev for ev in events if ev.get("type") == "tool/executed"]
    bg_events = [ev for ev in events if ev.get("type") == "bg_job/completed"]
    ctx_events = [ev for ev in events if ev.get("type") == "context/snapshot"]
    skill_events = [ev for ev in events if ev.get("type") == "skill/used"]
    hook_events = [ev for ev in events if ev.get("type") == "hook/executed"]
    swarm_events = [ev for ev in events if ev.get("type") == "swarm/completed"]

    is_legacy = not turn_events and not tool_events and not llm_events
    if is_legacy:
        tool_events, legacy_skills = _build_legacy_tool_records(events)
        skill_events = skill_events or legacy_skills

    # 基础会话信息
    title = None
    model = None
    effort = None
    perm_mode = "workspace-write"
    approval_policy = "ask"
    for ev in events:
        t = ev.get("type")
        if t == "session/title" and isinstance(ev.get("title"), str):
            title = ev["title"]
        elif t == "session/model":
            model = ev.get("model")
        elif t == "llm/call" and not ev.get("model"):
            ev["model"] = model or "unknown"
        elif t == "session/effort":
            effort = ev.get("effort")
        elif t == "sandbox/mode" and isinstance(ev.get("mode"), str):
            perm_mode = ev["mode"]
        elif t == "approval/policy" and isinstance(ev.get("policy"), str):
            approval_policy = ev["policy"]

    mtime = path.stat().st_mtime
    updated_at = datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="milliseconds")
    created_at = str(meta.get("created_at") or "")
    dt_start = _parse_iso(created_at)
    dt_end = _parse_iso(updated_at)
    session_span_ms = (
        max(0, round((dt_end - dt_start).total_seconds() * 1000)) if dt_start and dt_end else None
    )

    # 审批配对与安全审计
    asked_map: dict[str, dict[str, Any]] = {}
    approvals: list[dict[str, Any]] = []
    perm_changes: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    rewinds: list[dict[str, Any]] = []
    approx_approval_wait_ms = 0
    for ev in events:
        t = ev.get("type")
        if t == "approval/asked":
            rid = str(ev.get("request_id") or "")
            if rid:
                asked_map[rid] = ev
        elif t == "approval/decided":
            rid = str(ev.get("request_id") or "")
            ask = asked_map.pop(rid, {})
            t0 = _parse_iso(ask.get("at"))
            t1 = _parse_iso(ev.get("at"))
            wait_ms = max(0, round((t1 - t0).total_seconds() * 1000)) if t0 and t1 else None
            if wait_ms is not None:
                approx_approval_wait_ms += wait_ms
            entry = {
                "request_id": rid,
                "tool": ask.get("tool"),
                "agent": ask.get("agent"),
                "requested_mode": ask.get("requested_mode"),
                "reason": ask.get("reason"),
                "outcome": ev.get("outcome"),
                "wait_ms": wait_ms,
                "at": ev.get("at"),
            }
            approvals.append(entry)
            if ask.get("requested_mode"):
                escalations.append(entry)
        elif t in ("sandbox/mode", "approval/policy", "permission/preset"):
            perm_changes.append(
                {
                    "type": t,
                    "value": ev.get("mode") or ev.get("policy") or ev.get("preset"),
                    "at": ev.get("at"),
                }
            )
        elif t == "rewind":
            rewinds.append(
                {"checkpoint": ev.get("checkpoint"), "backup": ev.get("backup"), "at": ev.get("at")}
            )

    # 时间汇总
    turn_wall_ms: int | None = None
    active_ms: int | None = None
    approval_wait_ms: int | None = approx_approval_wait_ms if approvals else None
    llm_total_ms = 0
    llm_ttft_ms = 0
    llm_reasoning_ms = 0
    llm_gen_ms = 0
    llm_retry_ms = 0
    tool_wall_ms = 0
    tool_cumulative_ms = 0
    tool_activity = dict.fromkeys(ACTIVITY_BUCKETS, 0)
    harness_breakdown = dict.fromkeys(HARNESS_BUCKETS, 0)

    if turn_events:
        turn_wall_ms = 0
        active_ms = 0
        approval_wait_ms = 0
        for ev in turn_events:
            raw_tm = ev.get("timing_ms")
            tm: dict[str, Any] = raw_tm if isinstance(raw_tm, dict) else {}
            turn_wall_ms += int(tm.get("wall", 0) or 0)
            active_ms += int(tm.get("active", 0) or 0)
            approval_wait_ms += int(tm.get("approval_wait", 0) or 0)
            llm_total_ms += int(tm.get("llm_total", 0) or 0)
            llm_ttft_ms += int(tm.get("llm_ttft", 0) or 0)
            llm_reasoning_ms += int(tm.get("llm_reasoning", 0) or 0)
            llm_gen_ms += int(tm.get("llm_generation", 0) or 0)
            llm_retry_ms += int(tm.get("llm_retry", 0) or 0)
            tool_wall_ms += int(tm.get("tool_wall", 0) or 0)
            tool_cumulative_ms += int(tm.get("tool_cumulative", 0) or 0)
            raw_tba = tm.get("tool_by_activity")
            tba: dict[str, Any] = raw_tba if isinstance(raw_tba, dict) else {}
            for k in ACTIVITY_BUCKETS:
                tool_activity[k] += int(tba.get(k, 0) or 0)
            raw_hb = tm.get("harness_breakdown")
            hb: dict[str, Any] = raw_hb if isinstance(raw_hb, dict) else {}
            for k in HARNESS_BUCKETS:
                harness_breakdown[k] += int(hb.get(k, 0) or 0)

    runtime_backfill: dict[str, Any] | None = None
    if is_legacy and correlate_runtime_log:
        runtime_backfill = _correlate_runtime_log(session_id, log_dir=log_dir)
        if runtime_backfill["turns_ms"]:
            turn_wall_ms = sum(runtime_backfill["turns_ms"])
            active_ms = max(0, turn_wall_ms - (approval_wait_ms or 0))
        if runtime_backfill["llm_ms"]:
            llm_total_ms = sum(runtime_backfill["llm_ms"])

    harness_total_ms = sum(harness_breakdown.values())
    exclusive_ms: dict[str, int] = {}
    exclusive_pct: dict[str, float] = {}
    if active_ms is not None:
        other_gap = max(0, active_ms - llm_total_ms - tool_wall_ms - harness_total_ms)
        exclusive_ms = {
            "llm_ttft": llm_ttft_ms,
            "llm_reasoning": llm_reasoning_ms,
            "llm_generation": llm_gen_ms,
            "llm_retry": llm_retry_ms,
            "tool_reading": tool_activity["reading"],
            "tool_searching": tool_activity["searching"],
            "tool_editing": tool_activity["editing"],
            "tool_executing": tool_activity["executing"],
            "tool_verifying": tool_activity["verifying"],
            "tool_mcp": tool_activity["mcp"],
            "tool_delegating": tool_activity["delegating"],
            "tool_other": tool_activity["other"],
            "harness_compaction": harness_breakdown["compaction"],
            "harness_goal_eval": harness_breakdown["goal_eval"],
            "harness_hooks": harness_breakdown["hooks"],
            "harness_instruction_cleaning": harness_breakdown["instruction_cleaning"],
            "harness_checkpoint": harness_breakdown["checkpoint"],
            "overhead": other_gap,
        }
        denom = sum(exclusive_ms.values()) or 1
        exclusive_pct = {k: round(v / denom * 100, 1) for k, v in exclusive_ms.items()}

    # 延迟分布
    llm_durs = [
        int(e["duration_ms"]) for e in llm_events if isinstance(e.get("duration_ms"), int | float)
    ]
    ttft_durs = [int(e["ttft_ms"]) for e in llm_events if isinstance(e.get("ttft_ms"), int | float)]
    tool_durs = [
        int(e["exec_ms"]) for e in tool_events if isinstance(e.get("exec_ms"), int | float)
    ]
    cmd_durs = [
        int(e["exec_ms"])
        for e in tool_events
        if e.get("tool") == "run_command" and isinstance(e.get("exec_ms"), int | float)
    ]

    # Token 与费用
    main_usage = _empty_usage()
    cache_counts_complete = True
    by_purpose: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("type") == "usage":
            _usage_add(main_usage, ev)
            if ev.get("prompt_tokens") and ev.get("cached_tokens") is None:
                cache_counts_complete = False
            p = str(ev.get("purpose") or "main")
            entry = by_purpose.setdefault(p, {"calls": 0, **_empty_usage()})
            entry["calls"] += 1
            _usage_add(entry, ev)
    for ev in llm_events:
        m = str(ev["model"])
        row = by_model.setdefault(
            m,
            {
                "calls": 0,
                "duration_ms": 0,
                "errors": 0,
                "tool_calls": 0,
                "measured": 0,
                **_empty_usage(),
            },
        )
        row["errors"] += int(ev.get("status") == "error")
        row["tool_calls"] += len(ev.get("tool_calls_emitted") or [])
        row["measured"] += int(bool(ev.get("usage")))
        row["calls"] += 1
        row["duration_ms"] += int(ev.get("duration_ms", 0) or 0)
        _usage_add(row, ev.get("usage"))

    # 子代理与蜂群
    sub_tree, sub_meta = _collect_children(store, events)
    sub_usage = _empty_usage()
    sub_cum_active_ms = 0
    for node in sub_tree:
        _usage_add(sub_usage, node["usage"])
        if isinstance(node.get("active_ms"), int | float):
            sub_cum_active_ms += int(node["active_ms"])
        elif isinstance(node.get("wall_ms"), int | float):
            sub_cum_active_ms += int(node["wall_ms"])

    combined_usage = {k: main_usage[k] + sub_usage[k] for k in main_usage}
    cost_dict = None
    rates = dict(magpie_prices())
    if price is not None:
        rates[price.model] = price
    for name, row in by_model.items():
        rate = rates.get(name)
        row["price"] = rate.model_dump() if rate else None
        usage = TokenUsage(**{k: row[k] for k in _empty_usage()})
        row["cost"] = (
            cost_to_dict(calculate_cost(usage, rate)) if rate and row["measured"] else None
        )
    costs = [r["cost"] for r in by_model.values() if r["cost"]]
    if (
        costs
        and len(costs) == len(by_model)
        and len({c["currency"] for c in costs}) == 1
        and not sub_usage["total_tokens"]
        and sum(r["total_tokens"] for r in by_model.values()) == main_usage["total_tokens"]
    ):
        cost_dict = {k: sum(c[k] for c in costs) for k in costs[0] if k != "currency"}
        cost_dict["currency"] = costs[0]["currency"]
    elif price and not by_model:
        cost_dict = cost_to_dict(calculate_cost(TokenUsage(**main_usage), price))

    behavior = collect_behavior(session_id, events, lambda cid: _read_jsonl(store.path_for(cid)))

    # 工具与命令统计
    by_tool_map: dict[str, dict[str, Any]] = {}
    by_reason: Counter[str] = Counter()
    cmd_by_exit: Counter[str] = Counter()
    cmd_by_reason: Counter[str] = Counter()
    cmd_by_prefix_map: dict[str, dict[str, Any]] = {}
    cmd_records: list[dict[str, Any]] = []
    pack_stats: dict[str, dict[str, Any]] = {}
    spill_ref_to_pack: dict[str, str] = {}
    recalled_refs: set[str] = set()
    dedup_reads = 0
    syntax_errors = 0
    repeat_warnings = sum(
        int(e.get("counts", {}).get("repeat_warnings", 0) or 0) for e in turn_events
    )
    repeat_stops = 0
    mcp_tool_stats: dict[str, dict[str, Any]] = {}
    mcp_server_calls: Counter[str] = Counter()
    mcp_server_errors: Counter[str] = Counter()
    mcp_server_ms: Counter[str] = Counter()
    verify_count = 0
    exec_count = 0

    for ev in tool_events:
        name = str(ev.get("tool") or "")
        status = str(ev.get("status") or "ok")
        reason = str(ev.get("reason_code") or "OK")
        out_chars = int(ev.get("output_chars", 0) or 0)
        exec_ms = ev.get("exec_ms")
        by_reason[reason] += 1
        if status == "dedup_hit" or ev.get("dedup_hit"):
            dedup_reads += 1
        if ev.get("syntax_error_detected"):
            syntax_errors += 1
        if reason == "REPEAT_STOP":
            repeat_stops += 1

        row = by_tool_map.setdefault(
            name,
            {
                "tool": name,
                "source": ev.get("source") or "builtin",
                "calls": 0,
                "ok": 0,
                "errors": 0,
                "timeouts": 0,
                "denied": 0,
                "blocked": 0,
                "output_chars": 0,
                "max_output_chars": 0,
                "durations_ms": [],
            },
        )
        row["calls"] += 1
        row["output_chars"] += out_chars
        row["max_output_chars"] = max(row["max_output_chars"], out_chars)
        if status in ("ok", "dedup_hit"):
            row["ok"] += 1
        elif status == "timeout":
            row["timeouts"] += 1
            row["errors"] += 1
        elif status == "denied":
            row["denied"] += 1
            row["errors"] += 1
        elif status == "blocked":
            row["blocked"] += 1
            row["errors"] += 1
        else:
            row["errors"] += 1
        if isinstance(exec_ms, int | float):
            row["durations_ms"].append(int(exec_ms))

        # MCP 统计
        src = str(ev.get("source") or "")
        srv = src.removeprefix("mcp:") if src.startswith("mcp:") else _mcp_server_from_tool(name)
        if srv:
            mcp_server_calls[srv] += 1
            if status not in ("ok", "dedup_hit"):
                mcp_server_errors[srv] += 1
            if isinstance(exec_ms, int | float):
                mcp_server_ms[srv] += int(exec_ms)
            mt = mcp_tool_stats.setdefault(
                name,
                {
                    "server": srv,
                    "tool": name,
                    "calls": 0,
                    "errors": 0,
                    "timeouts": 0,
                    "total_ms": 0,
                },
            )
            mt["calls"] += 1
            if status == "timeout":
                mt["timeouts"] += 1
            if status not in ("ok", "dedup_hit"):
                mt["errors"] += 1
            if isinstance(exec_ms, int | float):
                mt["total_ms"] += int(exec_ms)

        # 回读跟踪（兼容新老事件）
        if name in ("result_read", "result_search"):
            pass

        cmd = ev.get("cmd")
        if name == "run_command" and isinstance(cmd, dict):
            prefix = (
                normalize_command_prefix(
                    cmd.get("command_prefix"), str(cmd.get("command_preview") or "")
                )
                or "cmd"
            )
            is_verify = bool(cmd.get("is_verify"))
            if is_verify:
                verify_count += 1
            else:
                exec_count += 1
            ec = cmd.get("exit_code")
            if ec is not None:
                cmd_by_exit[str(ec)] += 1
            cmd_by_reason[reason] += 1
            if cmd.get("output_compacted"):
                pack = str(cmd.get("filter_pack") or "unknown")
                ps = pack_stats.setdefault(pack, {"count": 0, "recalled": 0, "raw_chars": 0})
                ps["count"] += 1
                ps["raw_chars"] += int(cmd.get("output_raw_chars", 0) or 0)
                if isinstance(cmd.get("spill_ref"), str):
                    spill_ref_to_pack[cmd["spill_ref"]] = pack
            pr = cmd_by_prefix_map.setdefault(
                prefix,
                {
                    "prefix": prefix,
                    "is_verify": is_verify,
                    "calls": 0,
                    "ok": 0,
                    "failed": 0,
                    "timeout": 0,
                    "denied": 0,
                    "durations_ms": [],
                    "exit_codes": Counter(),
                },
            )
            pr["calls"] += 1
            if status == "ok":
                pr["ok"] += 1
            elif status == "timeout":
                pr["timeout"] += 1
            elif status == "denied":
                pr["denied"] += 1
            else:
                pr["failed"] += 1
            if isinstance(exec_ms, int | float):
                pr["durations_ms"].append(int(exec_ms))
            if ec is not None:
                pr["exit_codes"][str(ec)] += 1
            cmd_records.append(
                {
                    "at": ev.get("at"),
                    "turn_id": ev.get("turn_id"),
                    "call_id": ev.get("call_id"),
                    "model": ev.get("model"),
                    "step": ev.get("step"),
                    "batch_id": ev.get("batch_id"),
                    "parallel_batch_size": ev.get("parallel_batch_size"),
                    "command_prefix": prefix,
                    "command_preview": cmd.get("command_preview", ""),
                    "is_verify": is_verify,
                    "status": status,
                    "reason_code": reason,
                    "exit_code": ec,
                    "timed_out": bool(cmd.get("timed_out")),
                    "timeout_seconds": cmd.get("timeout_seconds"),
                    "exec_ms": exec_ms,
                    "approval_wait_ms": ev.get("approval_wait_ms", 0),
                    "output_compacted": bool(cmd.get("output_compacted")),
                    "filter_pack": cmd.get("filter_pack"),
                    "spill_ref": cmd.get("spill_ref"),
                }
            )

    # 扫描 message 里对 result_read / result_search 的 ref 引用来算精确回读率
    for ev in events:
        if ev.get("type") != "message":
            continue
        msg = ev.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for call in msg.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            raw_fn = call.get("function")
            fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
            if fn.get("name") in ("result_read", "result_search"):
                try:
                    args = json.loads(str(fn.get("arguments") or "{}"))
                    ref = args.get("ref")
                    if isinstance(ref, str) and ref in spill_ref_to_pack:
                        recalled_refs.add(ref)
                except json.JSONDecodeError:
                    continue
    for ref in recalled_refs:
        pack = spill_ref_to_pack.get(ref)
        if pack and pack in pack_stats:
            pack_stats[pack]["recalled"] += 1

    total_compacted = sum(p["count"] for p in pack_stats.values())
    total_recalled = sum(p["recalled"] for p in pack_stats.values())

    by_tool_rows: list[dict[str, Any]] = []
    for row in sorted(by_tool_map.values(), key=lambda x: (-x["calls"], -x["output_chars"])):
        durs = row.pop("durations_ms")
        pct = summarize_percentiles(durs)
        row["total_ms"] = sum(durs) if durs else None
        row["p50_ms"] = pct["p50"] if durs else None
        row["p95_ms"] = pct["p95"] if durs else None
        row["max_ms"] = pct["max"] if durs else None
        by_tool_rows.append(row)

    cmd_prefix_rows: list[dict[str, Any]] = []
    for pr in sorted(cmd_by_prefix_map.values(), key=lambda x: (-x["calls"], -x["failed"])):
        durs = pr.pop("durations_ms")
        ecs = pr.pop("exit_codes")
        pct = summarize_percentiles(durs)
        pr["exit_codes"] = dict(ecs)
        pr["p50_ms"] = pct["p50"] if durs else None
        pr["max_ms"] = pct["max"] if durs else None
        cmd_prefix_rows.append(pr)

    # Skills 暴露 vs 使用
    exposed_skills_map: dict[str, dict[str, Any]] = {}
    exposed_mcp_map: dict[str, dict[str, Any]] = {}
    skill_tax_samples: list[int] = []
    mcp_schema_samples: list[int] = []
    mcp_inst_samples: list[int] = []
    for snap in ctx_events:
        sk_list = snap.get("exposed_skills") or ()
        sk_tax = 0
        for sk in sk_list:
            if not isinstance(sk, dict) or not sk.get("name"):
                continue
            name = str(sk["name"])
            tok = int(sk.get("desc_tokens", 0) or 0)
            sk_tax += tok
            exposed_skills_map.setdefault(
                name, {"name": name, "source": sk.get("source") or "unknown", "desc_tokens": tok}
            )
        if sk_list:
            skill_tax_samples.append(sk_tax)
        mc_list = snap.get("exposed_mcp_servers") or ()
        s_tax = 0
        i_tax = 0
        for srv in mc_list:
            if not isinstance(srv, dict) or not srv.get("name"):
                continue
            sname = str(srv["name"])
            st_tok = int(srv.get("schema_tokens", 0) or 0)
            in_tok = int(srv.get("instructions_tokens", 0) or 0)
            s_tax += st_tok
            i_tax += in_tok
            exposed_mcp_map[sname] = {
                "name": sname,
                "state": srv.get("state"),
                "tool_count": int(srv.get("tool_count", 0) or 0),
                "schema_tokens": st_tok,
                "instructions_tokens": in_tok,
                "startup_ms": srv.get("startup_ms"),
                "trusted": bool(srv.get("trusted")),
                "deferred": bool(srv.get("deferred")),
            }
        if mc_list:
            mcp_schema_samples.append(s_tax)
            mcp_inst_samples.append(i_tax)

    skill_used_map: dict[str, dict[str, Any]] = {}
    skill_by_channel: Counter[str] = Counter()
    for ev in skill_events:
        sname = str(ev.get("skill_name") or "")
        if not sname:
            continue
        ch = str(ev.get("channel") or "tool_call")
        skill_by_channel[ch] += 1
        row = skill_used_map.setdefault(
            sname,
            {
                "name": sname,
                "source": ev.get("source") or "unknown",
                "calls": 0,
                "errors": 0,
                "channels": Counter(),
            },
        )
        row["calls"] += 1
        if ev.get("ok") is False:
            row["errors"] += 1
        row["channels"][ch] += 1

    skill_used_rows = [
        {**r, "channels": dict(r["channels"])}
        for r in sorted(skill_used_map.values(), key=lambda x: -x["calls"])
    ]
    unused_skills = sorted(set(exposed_skills_map) - set(skill_used_map))

    mcp_server_rows: list[dict[str, Any]] = []
    all_mcp_names = sorted(set(exposed_mcp_map) | set(mcp_server_calls))
    unused_mcp: list[str] = []
    for sname in all_mcp_names:
        info = exposed_mcp_map.get(
            sname,
            {
                "name": sname,
                "state": "unknown",
                "tool_count": 0,
                "schema_tokens": 0,
                "instructions_tokens": 0,
                "startup_ms": None,
                "trusted": False,
            },
        )
        calls = int(mcp_server_calls.get(sname, 0))
        errs = int(mcp_server_errors.get(sname, 0))
        tot_ms = int(mcp_server_ms.get(sname, 0))
        if calls == 0 and sname in exposed_mcp_map:
            unused_mcp.append(sname)
        mcp_server_rows.append(
            {
                **info,
                "calls": calls,
                "errors": errs,
                "avg_ms": round(tot_ms / calls) if calls else None,
            }
        )

    # Hooks 汇总
    hook_by_name: dict[str, dict[str, Any]] = {}
    hook_blocks: list[dict[str, Any]] = []
    hook_total_ms = 0
    hook_blocked_count = 0
    hook_timeout_count = 0
    for ev in hook_events:
        hname = str(ev.get("hook_name") or "hook")
        dur = int(ev.get("duration_ms", 0) or 0)
        hook_total_ms += dur
        blocked = bool(ev.get("blocked"))
        timed_out = bool(ev.get("timed_out"))
        if blocked:
            hook_blocked_count += 1
            hook_blocks.append(
                {
                    "hook_name": hname,
                    "event": ev.get("event"),
                    "tool": ev.get("tool"),
                    "at": ev.get("at"),
                }
            )
        if timed_out:
            hook_timeout_count += 1
        hr = hook_by_name.setdefault(
            hname,
            {"hook_name": hname, "calls": 0, "blocked": 0, "timed_out": 0, "total_ms": 0},
        )
        hr["calls"] += 1
        hr["blocked"] += int(blocked)
        hr["timed_out"] += int(timed_out)
        hr["total_ms"] += dur

    # 上下文与缓存曲线
    compactions = [
        {
            "at": ev.get("at"),
            "trigger": ev.get("trigger"),
            "replaced_messages": ev.get("replaced_messages"),
            "boundary": ev.get("boundary"),
        }
        for ev in events
        if ev.get("type") == "compaction"
    ]
    prefix_breaks = []
    cold_starts = []
    previous = None
    for ev in llm_events:
        if ev.get("purpose", "main") != "main" or ev.get("status", "ok") != "ok":
            continue
        turn = ev.get("turn_id")
        scope = "unknown"
        if previous and previous.get("turn_id") and turn:
            scope = "within_turn" if previous["turn_id"] == turn else "cross_turn"
            usage = ev.get("usage") or {}
            # 排除首次请求、模型切换、短提示和缺少缓存计数的旧记录。
            if (
                scope == "cross_turn"
                and ev.get("model")
                and ev["model"] == previous.get("model")
                and int(usage.get("prompt_tokens") or 0) >= 1024
                and usage.get("cached_tokens") == 0
            ):
                cold_starts.append({"turn_id": turn, "model": ev["model"], "at": ev.get("at")})
        if ev.get("prefix_changed"):
            prefix_breaks.append(
                {
                    "at": ev.get("at"),
                    "step": ev.get("step"),
                    "turn_id": turn,
                    "scope": scope,
                    "sections": ev.get("prefix_changed_sections") or [],
                }
            )
        previous = ev
    step_curve = [
        {
            "step": idx,
            "model": ev["model"],
            "at": ev.get("at"),
            "purpose": ev.get("purpose", "main"),
            "prompt_tokens": int((ev.get("usage") or {}).get("prompt_tokens", 0) or 0),
            "cached_tokens": int((ev.get("usage") or {}).get("cached_tokens", 0) or 0),
            "completion_tokens": int((ev.get("usage") or {}).get("completion_tokens", 0) or 0),
            "duration_ms": ev.get("duration_ms"),
            "ttft_ms": ev.get("ttft_ms"),
            "prefix_changed": bool(ev.get("prefix_changed")),
        }
        for idx, ev in enumerate(llm_events, start=1)
        if ev.get("purpose", "main") == "main"
    ]

    # 时间轴 Span（供瀑布图使用）
    timeline: list[dict[str, Any]] = []
    base_epoch = dt_start.timestamp() * 1000 if dt_start is not None else 0.0
    for ev in [*llm_events, *tool_events]:
        t_end = _parse_iso(ev.get("at"))
        dur = ev.get("duration_ms")
        if t_end is None or not isinstance(dur, int | float) or base_epoch == 0.0:
            continue
        end_ms = max(0, round(t_end.timestamp() * 1000 - base_epoch))
        start_ms = max(0, end_ms - int(dur))
        if ev.get("type") == "llm/call":
            timeline.append(
                {
                    "lane": "main",
                    "kind": "llm",
                    "model": ev["model"],
                    "label": f"LLM ({ev.get('purpose', 'main')})",
                    "activity": "llm",
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "duration_ms": int(dur),
                    "ttft_ms": ev.get("ttft_ms"),
                    "status": ev.get("status", "ok"),
                    "turn_id": ev.get("turn_id"),
                }
            )
        else:
            timeline.append(
                {
                    "lane": "main",
                    "kind": "tool",
                    "model": ev.get("model"),
                    "label": str(ev.get("tool") or "tool"),
                    "activity": str(ev.get("activity") or "other"),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "duration_ms": int(dur),
                    "exec_ms": ev.get("exec_ms"),
                    "status": ev.get("status", "ok"),
                    "reason_code": ev.get("reason_code", "OK"),
                    "call_id": ev.get("call_id"),
                    "turn_id": ev.get("turn_id"),
                }
            )
    timeline.sort(key=lambda item: (item["start_ms"], item["end_ms"]))

    # 蜂群汇总
    swarm_info = None
    if swarm_events:
        swarm_info = {
            k: v for k, v in swarm_events[-1].items() if k not in ("type", "schema_v", "by", "w")
        }
    else:
        swarm_info = _load_swarm_board_stats(store, session_id)

    total_prompt = main_usage["prompt_tokens"]
    cache_hit_rate = (
        round(main_usage["cached_tokens"] / total_prompt, 4)
        if total_prompt and cache_counts_complete
        else None
    )

    tool_speedup = round(tool_cumulative_ms / tool_wall_ms, 2) if tool_wall_ms > 0 else 1.0
    sub_wait_ms = tool_activity["delegating"]
    sub_speedup = round(sub_cum_active_ms / sub_wait_ms, 2) if sub_wait_ms > 0 else 1.0

    sandbox_denials = [
        {"call_id": r.get("call_id"), "tool": r.get("tool"), "reason_code": r.get("reason_code")}
        for r in tool_events
        if r.get("reason_code")
        in ("SANDBOX_DENIED", "SANDBOX_UNAVAILABLE", "SANDBOX_RUNNER_FAILURE")
    ]

    audit_doc: dict[str, Any] = {
        "schema_version": "1.0",
        "exported_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "data_completeness": "partial (legacy)" if is_legacy else "full",
        "runtime_log_correlated": runtime_backfill is not None,
        "session": {
            "id": session_id,
            "title": title,
            "cwd": str(meta.get("cwd") or ""),
            "remote": meta.get("remote"),
            "created_at": created_at,
            "updated_at": updated_at,
            "model": model,
            "reasoning_effort": effort,
            "permission_final": f"{perm_mode}/{approval_policy}",
            "xsgent_version": __version__,
            "turn_count": len(turn_events),
            "message_count": sum(1 for e in events if e.get("type") == "message"),
        },
        "timing": {
            "session_span_ms": session_span_ms,
            "user_idle_ms": (
                max(0, session_span_ms - turn_wall_ms)
                if session_span_ms is not None and turn_wall_ms is not None
                else None
            ),
            "turn_wall_ms": turn_wall_ms,
            "approval_wait_ms": approval_wait_ms,
            "active_ms": active_ms,
            "exclusive_breakdown_ms": exclusive_ms,
            "exclusive_breakdown_pct": exclusive_pct,
            "cumulative_ms": {"tool": tool_cumulative_ms, "subagent": sub_cum_active_ms},
            "speedup": {"tool_parallel": tool_speedup, "subagent_parallel": sub_speedup},
            "percentiles_ms": {
                "llm_total": summarize_percentiles(llm_durs),
                "llm_ttft": summarize_percentiles(ttft_durs),
                "tool": summarize_percentiles(tool_durs),
                "command": summarize_percentiles(cmd_durs),
            },
            "latency_buckets": {
                "llm": latency_histogram(llm_durs),
                "tool": latency_histogram(tool_durs),
                "command": latency_histogram(cmd_durs),
            },
        },
        "tokens_and_cost": {
            "main": main_usage,
            "subagents": sub_usage,
            "combined": combined_usage,
            "by_purpose": by_purpose,
            "by_model": by_model,
            "cost": cost_dict,
        },
        "commands": {
            "total": len(cmd_records),
            "ok": sum(1 for r in cmd_records if r["status"] == "ok"),
            "failed": sum(1 for r in cmd_records if r["status"] == "failed"),
            "timeout": sum(1 for r in cmd_records if r["status"] == "timeout"),
            "denied": sum(1 for r in cmd_records if r["status"] == "denied"),
            "blocked": sum(1 for r in cmd_records if r["status"] == "blocked"),
            "by_exit_code": dict(cmd_by_exit),
            "by_reason_code": dict(cmd_by_reason),
            "by_prefix": cmd_prefix_rows,
            "verify_vs_exec": {"verify": verify_count, "exec": exec_count},
            "compaction_stats": {
                "compacted_count": total_compacted,
                "recalled_count": total_recalled,
                "spill_recall_rate": (
                    round(total_recalled / total_compacted, 4) if total_compacted else 0.0
                ),
                "by_pack": pack_stats,
            },
            "background_jobs": bg_events,
            "records": cmd_records,
        },
        "tools": {
            "total": len(tool_events),
            "ok": sum(1 for e in tool_events if e.get("status") in ("ok", "dedup_hit")),
            "errors": sum(
                1 for e in tool_events if e.get("status") not in ("ok", "dedup_hit", "cancelled")
            ),
            "by_tool": by_tool_rows,
            "by_reason_code": dict(by_reason),
            "dedup_reads": dedup_reads,
            "syntax_errors_caught": syntax_errors,
            "repeat_warnings": repeat_warnings,
            "repeat_stops": repeat_stops,
        },
        "subagents": {
            "tree": sub_tree,
            "summary": sub_meta["summary"],
            "by_role": sub_meta["by_role"],
            "swarm": swarm_info,
        },
        "skills": {
            "exposed": list(exposed_skills_map.values()),
            "used": skill_used_rows,
            "by_channel": {
                "tool_call": int(skill_by_channel.get("tool_call", 0)),
                "slash_command": int(skill_by_channel.get("slash_command", 0)),
                "expert_auto": int(skill_by_channel.get("expert_auto", 0)),
                "direct_file_read": int(skill_by_channel.get("direct_file_read", 0)),
            },
            "unused_exposed": unused_skills,
            "exposed_prompt_tokens_avg": (
                round(sum(skill_tax_samples) / len(skill_tax_samples)) if skill_tax_samples else 0
            ),
        },
        "mcp": {
            "servers": mcp_server_rows,
            "tools_used": sorted(mcp_tool_stats.values(), key=lambda x: -x["calls"]),
            "unused_servers": unused_mcp,
            "total_schema_tokens_avg": (
                round(sum(mcp_schema_samples) / len(mcp_schema_samples))
                if mcp_schema_samples
                else 0
            ),
            "total_instructions_tokens_avg": (
                round(sum(mcp_inst_samples) / len(mcp_inst_samples)) if mcp_inst_samples else 0
            ),
        },
        "hooks": {
            "total": len(hook_events),
            "blocked": hook_blocked_count,
            "timed_out": hook_timeout_count,
            "total_ms": hook_total_ms,
            "by_hook": sorted(hook_by_name.values(), key=lambda x: -x["calls"]),
        },
        "context_and_cache": {
            "cache_hit_rate": cache_hit_rate,
            "compactions": compactions,
            "prefix_breaks": prefix_breaks,
            "same_model_cold_starts": cold_starts,
            "step_curve": step_curve,
        },
        "security_audit": {
            "permission_changes": perm_changes,
            "escalations": escalations,
            "approvals": approvals,
            "sandbox_denials": sandbox_denials,
            "hook_blocks": hook_blocks,
            "mcp_external_calls": sum(mcp_server_calls.values()),
            "rewinds": rewinds,
        },
        "review": load_review(store, session_id),
        "timeline": timeline,
        "model_behavior": behavior,
        "requests": [
            {
                k: ev.get(k)
                for k in (
                    "model",
                    "purpose",
                    "status",
                    "at",
                    "duration_ms",
                    "ttft_ms",
                    "usage",
                    "step",
                    "tools",
                    "tool_calls_emitted",
                    "turn_id",
                )
            }
            for ev in llm_events
        ],
    }
    audit_doc["diagnostics"] = evaluate_findings(audit_doc)
    if include_messages:
        audit_doc["messages"] = [
            {"at": ev.get("at"), "message": ev.get("message")}
            for ev in events
            if ev.get("type") == "message"
        ]
    return audit_doc


def parse_since_days(spec: str | None) -> float | None:
    """解析 ``7d`` / ``24h`` / ``14`` 等时间窗口为天数。"""
    if not spec:
        return None
    s = spec.strip().lower()
    if s.endswith("d"):
        return float(s[:-1])
    if s.endswith("h"):
        return float(s[:-1]) / 24.0
    return float(s)


def build_multi_session_audit(
    store: SessionStore,
    *,
    since_days: float | None = None,
    cwd: Path | None = None,
    correlate_runtime_log: bool = False,
    include_benign_cmds: bool = False,
) -> dict[str, Any]:
    """跨会话聚合统计（包含 overall 总体摘要、按 model 切片、趋势与 RSI 失败登记表）。"""
    cutoff: float | None = None
    if since_days is not None:
        cutoff = (datetime.now().astimezone() - timedelta(days=since_days)).timestamp()
    cwd_key = str(cwd.resolve()) if cwd is not None else None

    audits: list[dict[str, Any]] = []
    for summary in store.list_sessions(include_archived=True, since_mtime=cutoff):
        if (
            cwd_key is not None
            and summary.remote is None
            and str(Path(summary.cwd).resolve()) != cwd_key
        ):
            continue
        try:
            audits.append(
                build_session_audit(store, summary.id, correlate_runtime_log=correlate_runtime_log)
            )
        except (SessionError, OSError):
            continue

    by_day: dict[str, dict[str, Any]] = {}
    reason_totals: Counter[str] = Counter()
    rule_totals: Counter[str] = Counter()
    skill_stats: dict[str, dict[str, Any]] = {}
    mcp_stats: dict[str, dict[str, Any]] = {}

    by_model: dict[str, dict[str, Any]] = {}
    model_reasons: dict[str, Counter[str]] = {}
    model_sessions: dict[str, set[str]] = {}
    model_days: dict[str, dict[str, dict[str, Any]]] = {}
    behavior: dict[str, Any] = {}

    full_sessions = 0
    legacy_sessions = 0
    reviewed_sessions = 0
    active_ms_total = 0
    active_sessions = 0
    tokens_total = 0
    main_prompt_total = 0
    main_cached_total = 0
    cmd_total = 0
    cmd_ok = 0
    cmd_failed = 0
    tool_total = 0
    tool_errors = 0
    health_scores: list[int] = []
    findings_total = 0
    costs_by_currency: dict[str, float] = {}

    for doc in audits:
        sid = doc["session"]["id"]
        if doc.get("data_completeness") == "full":
            full_sessions += 1
        else:
            legacy_sessions += 1
        if (doc.get("review") or {}).get("status", "unreviewed") != "unreviewed":
            reviewed_sessions += 1
        health_scores.append(int(doc["diagnostics"]["health_score"]))
        findings_total += len(doc["diagnostics"]["findings"])

        am = doc["timing"].get("active_ms")
        if isinstance(am, int | float):
            active_ms_total += int(am)
            active_sessions += 1
        tokens_total += int(doc["tokens_and_cost"]["combined"]["total_tokens"])
        main_cached_total += int(doc["tokens_and_cost"]["main"]["cached_tokens"])
        main_prompt_total += int(doc["tokens_and_cost"]["main"]["prompt_tokens"])
        cmd_total += int(doc["commands"]["total"])
        cmd_ok += int(doc["commands"]["ok"])
        cmd_failed += int(doc["commands"]["failed"]) + int(doc["commands"]["timeout"])
        tool_total += int(doc["tools"]["total"])
        tool_errors += int(doc["tools"]["errors"])

        merge_behavior(behavior, doc["model_behavior"])
        day = str((doc.get("session") or {}).get("created_at") or "")[:10] or "unknown"
        for name, metrics in doc["tokens_and_cost"]["by_model"].items():
            group = by_model.setdefault(name, {"price": metrics["price"], "cost": None})
            model_sessions.setdefault(name, set()).add(sid)
            for key, value in metrics.items():
                if isinstance(value, int):
                    group[key] = group.get(key, 0) + value
            if metrics["cost"]:
                cur = str(metrics["cost"]["currency"])
                subtotal = group["cost"] or {"currency": cur}
                for key, value in metrics["cost"].items():
                    if key != "currency":
                        subtotal[key] = subtotal.get(key, 0.0) + value
                group["cost"] = subtotal
                costs_by_currency[cur] = costs_by_currency.get(cur, 0.0) + float(
                    metrics["cost"].get("total_cost", 0.0)
                )
            mday = model_days.setdefault(name, {}).setdefault(
                day,
                {
                    "day": day,
                    "calls": 0,
                    "errors": 0,
                    "tokens_total": 0,
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "duration_ms": 0,
                },
            )
            mday["calls"] += int(metrics.get("calls", 0))
            mday["errors"] += int(metrics.get("errors", 0))
            mday["tokens_total"] += int(metrics.get("total_tokens", 0))
            mday["prompt_tokens"] += int(metrics.get("prompt_tokens", 0))
            mday["cached_tokens"] += int(metrics.get("cached_tokens", 0))
            mday["duration_ms"] += int(metrics.get("duration_ms", 0))

        # 从命令记录按执行模型归集失败原因码（若历史记录未关联模型则只进总体）
        for rec in doc["commands"]["records"]:
            mname = rec.get("model")
            rc = rec.get("reason_code")
            if mname and rc and rc not in ("OK", "READ_DEDUP_HIT"):
                model_reasons.setdefault(str(mname), Counter())[str(rc)] += 1

        # 补充仅在 behavior 里出现的模型（例如旧日志无 usage 但有模型标签）
        for mname in doc["model_behavior"]:
            model_sessions.setdefault(mname, set()).add(sid)

        d = by_day.setdefault(
            day,
            {
                "day": day,
                "sessions": 0,
                "active_ms_total": 0,
                "active_sessions": 0,
                "cmd_total": 0,
                "cmd_failed": 0,
                "tokens_total": 0,
                "cached_tokens": 0,
                "prompt_tokens": 0,
                "findings_count": 0,
            },
        )
        d["sessions"] += 1
        if isinstance(am, int | float):
            d["active_ms_total"] += int(am)
            d["active_sessions"] += 1
        d["cmd_total"] += int(doc["commands"]["total"])
        d["cmd_failed"] += int(doc["commands"]["failed"]) + int(doc["commands"]["timeout"])
        d["tokens_total"] += int(doc["tokens_and_cost"]["combined"]["total_tokens"])
        d["cached_tokens"] += int(doc["tokens_and_cost"]["main"]["cached_tokens"])
        d["prompt_tokens"] += int(doc["tokens_and_cost"]["main"]["prompt_tokens"])
        d["findings_count"] += len(doc["diagnostics"]["findings"])

        for rc, cnt in doc["tools"]["by_reason_code"].items():
            if rc not in ("OK", "READ_DEDUP_HIT"):
                reason_totals[rc] += int(cnt)
        for fd in doc["diagnostics"]["findings"]:
            rule_totals[fd["rule_id"]] += int(fd.get("count", 1))

        for sk in doc["skills"]["exposed"]:
            srow = skill_stats.setdefault(
                sk["name"],
                {
                    "name": sk["name"],
                    "exposed_sessions": 0,
                    "used_sessions": 0,
                    "calls": 0,
                    "tax_tokens": 0,
                },
            )
            srow["exposed_sessions"] += 1
            srow["tax_tokens"] += int(sk.get("desc_tokens", 0) or 0)
        for sk in doc["skills"]["used"]:
            srow = skill_stats.setdefault(
                sk["name"],
                {
                    "name": sk["name"],
                    "exposed_sessions": 0,
                    "used_sessions": 0,
                    "calls": 0,
                    "tax_tokens": 0,
                },
            )
            srow["used_sessions"] += 1
            srow["calls"] += int(sk.get("calls", 0) or 0)

        for ms in doc["mcp"]["servers"]:
            mrow = mcp_stats.setdefault(
                ms["name"],
                {
                    "name": ms["name"],
                    "exposed_sessions": 0,
                    "used_sessions": 0,
                    "calls": 0,
                    "errors": 0,
                    "tax_tokens": 0,
                },
            )
            mrow["exposed_sessions"] += 1
            mrow["tax_tokens"] += int(ms.get("schema_tokens", 0) or 0) + int(
                ms.get("instructions_tokens", 0) or 0
            )
            if ms.get("calls", 0):
                mrow["used_sessions"] += 1
                mrow["calls"] += int(ms["calls"])
                mrow["errors"] += int(ms.get("errors", 0))

    # 丰富每个模型切片：补齐缓存命中率、行为指标、失败原因码、每日趋势与会话数
    model_names = sorted(
        set(by_model) | set(behavior),
        key=lambda n: (
            -(by_model.get(n, {}).get("calls", 0)),
            -(behavior.get(n, {}).get("tool_requests", 0)),
            n,
        ),
    )
    model_details: dict[str, dict[str, Any]] = {}
    for mname in model_names:
        bm = by_model.get(
            mname,
            {
                "price": None,
                "cost": None,
                "calls": 0,
                "errors": 0,
                "tool_calls": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "duration_ms": 0,
            },
        )
        p_tok = int(bm.get("prompt_tokens", 0) or 0)
        c_tok = int(bm.get("cached_tokens", 0) or 0)
        calls = int(bm.get("calls", 0) or 0)
        dur = int(bm.get("duration_ms", 0) or 0)
        hit = round(c_tok / p_tok, 4) if p_tok > 0 else None
        bm["cache_hit_rate"] = hit
        bm["sessions"] = len(model_sessions.get(mname, ()))
        bm["avg_duration_ms"] = round(dur / calls) if calls else None
        by_model[mname] = bm

        m_trend = []
        for day in sorted(model_days.get(mname, ())):
            md = model_days[mname][day]
            m_trend.append(
                {
                    "day": day,
                    "calls": md["calls"],
                    "errors": md["errors"],
                    "tokens_total": md["tokens_total"],
                    "cache_hit_rate": (
                        round(md["cached_tokens"] / md["prompt_tokens"], 4)
                        if md["prompt_tokens"]
                        else None
                    ),
                    "avg_duration_ms": (
                        round(md["duration_ms"] / md["calls"]) if md["calls"] else None
                    ),
                }
            )
        beh = behavior.get(mname)
        beh_metrics = compute_behavior_metrics(beh) if isinstance(beh, dict) else None
        cost_obj = bm.get("cost")
        cost_total = float(cost_obj["total_cost"]) if isinstance(cost_obj, dict) else None
        exec_tools = int((beh or {}).get("executed_tools") or bm.get("tool_calls") or 0)
        cost_per_call = round(cost_total / calls, 6) if cost_total is not None and calls else None
        cost_per_tool = (
            round(cost_total / exec_tools, 6) if cost_total is not None and exec_tools else None
        )
        model_details[mname] = {
            **bm,
            "model": mname,
            "behavior": beh,
            "behavior_metrics": beh_metrics,
            "cost_per_call": cost_per_call,
            "cost_per_tool": cost_per_tool,
            "top_reason_codes": dict(model_reasons.get(mname, Counter()).most_common(12)),
            "trend": m_trend,
        }

    skill_progress = skill_window_progress([doc["skills"] for doc in audits])
    findings = skill_progress["findings"]
    for fd in findings:
        rule_totals[fd["rule_id"]] += fd["count"]

    rsi_report = compute_rsi_from_audits(
        audits,
        since_days=since_days,
        cwd=cwd_key,
        include_benign_cmds=include_benign_cmds,
    )

    trend = []
    for day in sorted(by_day):
        d = by_day[day]
        trend.append(
            {
                "day": day,
                "sessions": d["sessions"],
                "avg_active_ms": (
                    round(d["active_ms_total"] / d["active_sessions"])
                    if d["active_sessions"]
                    else None
                ),
                "cmd_fail_rate": (
                    round(d["cmd_failed"] / d["cmd_total"], 4) if d["cmd_total"] else 0.0
                ),
                "cache_hit_rate": (
                    round(d["cached_tokens"] / d["prompt_tokens"], 4)
                    if d["prompt_tokens"]
                    else None
                ),
                "tokens_total": d["tokens_total"],
                "findings_count": d["findings_count"],
            }
        )

    overall: dict[str, Any] = {
        "session_count": len(audits),
        "full_sessions": full_sessions,
        "legacy_sessions": legacy_sessions,
        "reviewed_sessions": reviewed_sessions,
        "active_ms_total": active_ms_total,
        "avg_active_ms": round(active_ms_total / active_sessions) if active_sessions else None,
        "tokens_total": tokens_total,
        "prompt_tokens": main_prompt_total,
        "cached_tokens": main_cached_total,
        "cache_hit_rate": (
            round(main_cached_total / main_prompt_total, 4) if main_prompt_total else None
        ),
        "cmd_total": cmd_total,
        "cmd_ok": cmd_ok,
        "cmd_failed": cmd_failed,
        "cmd_fail_rate": round(cmd_failed / cmd_total, 4) if cmd_total else 0.0,
        "tool_total": tool_total,
        "tool_errors": tool_errors,
        "tool_error_rate": round(tool_errors / tool_total, 4) if tool_total else 0.0,
        "findings_total": findings_total,
        "health_score_avg": (
            round(sum(health_scores) / len(health_scores), 1) if health_scores else None
        ),
        "costs_by_currency": {k: round(v, 6) for k, v in sorted(costs_by_currency.items())},
        "models_count": len(model_names),
    }

    return {
        "schema_version": "1.1",
        "scope": {"since_days": since_days, "cwd": cwd_key, "session_count": len(audits)},
        "overall": overall,
        "skill_window": {
            "valid_sessions": skill_progress["valid_sessions"],
            "available_sessions": skill_progress["available_sessions"],
            "required_sessions": skill_progress["required_sessions"],
        },
        "trend": trend,
        "model_behavior": behavior,
        "by_model": by_model,
        "model_details": model_details,
        "top_reason_codes": dict(reason_totals.most_common(20)),
        "cross_session_findings": findings,
        "top_rules": dict(rule_totals.most_common(20)),
        "failure_registry": rsi_report["failure_registry"],
        "rsi_summary": {
            "suppressed_commands": rsi_report["suppressed_commands"],
            "suppressed_timeout_dups": rsi_report["suppressed_timeout_dups"],
            "total_items": len(rsi_report["failure_registry"]),
        },
        "skills": sorted(skill_stats.values(), key=lambda x: (-x["calls"], -x["tax_tokens"])),
        "mcp": sorted(mcp_stats.values(), key=lambda x: (-x["calls"], -x["tax_tokens"])),
        "sessions": [
            {
                "id": d["session"]["id"],
                "title": d["session"]["title"],
                "created_at": d["session"]["created_at"],
                "active_ms": d["timing"]["active_ms"],
                "tokens": d["tokens_and_cost"]["combined"]["total_tokens"],
                "cmd_total": d["commands"]["total"],
                "cmd_failed": d["commands"]["failed"] + d["commands"]["timeout"],
                "health_score": d["diagnostics"]["health_score"],
                "data_completeness": d["data_completeness"],
                "review_status": d["review"]["status"],
            }
            for d in audits
        ],
    }
