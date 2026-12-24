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

from xsgent.agent.cost import calculate_cost, cost_to_dict
from xsgent.agent.magpie_prices import magpie_prices
from xsgent.agent.mcp_discovery import DEFERRED_BUILTIN_TOOLS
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
from xsgent.status import classify_verify_level, is_verify_command

_RE_RUNTIME_TURN = re.compile(r"回合(?:结束|失败|取消)\s+session=(\S+)\s+耗时([\d.]+)s")
_RE_RUNTIME_LLM = re.compile(r"模型回复\s+session=(\S+).*?耗时([\d.]+)s")
_RE_RUNTIME_TOOL = re.compile(r"工具结束\s+session=(\S+)\s+(\S+)\s+耗时([\d.]+)s")

_EDIT_TOOLS = frozenset({"write_file", "edit_file", "multi_edit"})
_READ_TOOLS = frozenset({"read_file", "read_symbol"})
_SYMBOL_NAV_TOOLS = frozenset(
    {
        "outline",
        "read_symbol",
        "find_symbol",
        "lsp_definition",
        "lsp_references",
        "lsp_hover",
        "lsp_rename",
    }
)
_RAW_EXPLORE_TOOLS = frozenset({"read_file", "grep", "glob"})
_BUILD_TEST_PREFIXES = frozenset(
    {
        "cmake",
        "make",
        "ninja",
        "ctest",
        "pytest",
        "uv run pytest",
        "python3 -m pytest",
        "cargo",
        "go",
        "gcc",
        "g++",
        "clang",
        "clang++",
        "npm test",
        "pnpm test",
        "vitest",
        "jest",
    }
)
_SSH_BYPASS_RE = re.compile(
    r'(?:^|[;&|]\s*|\$\(\s*)(?:timeout\s+\S+\s+)?(?:ssh\s+-o\s|ssh\s+[A-Za-z0-9_.-]+@|SSH="ssh\s)',
    re.IGNORECASE,
)
_INTERJECTION_PREFIX = "[用户在你工作时补充]"
_TTL_EXPIRY_GAP_MS = 300_000


def _norm_rel_path(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    p = raw.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p or None


def _extract_args_paths(args: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key in ("path", "file_path", "target"):
        norm = _norm_rel_path(args.get(key))
        if norm and norm not in out:
            out.append(norm)
    paths = args.get("paths")
    if isinstance(paths, list):
        for item in paths:
            norm = _norm_rel_path(item)
            if norm and norm not in out:
                out.append(norm)
    return out[:20]


def _extract_call_args_map(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """从 assistant 消息的 tool_calls 提取 call_id → {name, args} 映射，供旧日志兜底。"""
    mapping: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("type") != "message":
            continue
        msg = ev.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for call in msg.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            cid = str(call.get("id") or "")
            raw_fn = call.get("function")
            fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
            if not cid:
                continue
            raw_args = str(fn.get("arguments") or "{}")
            try:
                args = json.loads(raw_args) if raw_args else {}
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            mapping[cid] = {"name": str(fn.get("name") or ""), "args": args}
    return mapping


def _event_paths(
    ev: dict[str, Any], call_args_by_id: dict[str, dict[str, Any]]
) -> list[str]:
    raw_targets = ev.get("target_paths")
    if isinstance(raw_targets, list) and raw_targets:
        out: list[str] = []
        for item in raw_targets:
            norm = _norm_rel_path(item)
            if norm and norm not in out:
                out.append(norm)
        if out:
            return out[:20]
    cid = str(ev.get("call_id") or "")
    if cid and cid in call_args_by_id:
        return _extract_args_paths(call_args_by_id[cid]["args"])
    return []


def _is_deferred_builtin_bypass(prefix: str, preview: str) -> bool:
    p = (prefix or "").strip().lower()
    s = (preview or "").strip()
    if p in ("ssh", "-o", "batchmode=yes") and not s.startswith(
        ("cat ", "ls ", "grep ", "echo ", "test ")
    ):
        return True
    if _SSH_BYPASS_RE.search(s) and not s.startswith(("cat ~/.ssh", "ls ~/.ssh", "grep ")):
        return True
    if any(op in s for op in ("|", "&&", "||", ";", ">", "<")):
        return False
    if p in ("cat", "head", "tail") or p.startswith(("cat ", "head ", "tail ")):
        return True
    if p in ("grep", "rg", "ack", "ag") or p.startswith(("grep ", "rg ")):
        return True
    if p in ("find", "fd") or p.startswith(("find ", "fd ")):
        return True
    return p == "ls" or p.startswith("ls ")


def _float_percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * pct)))
    return ordered[idx]


def _calibration_stats(ratios: list[float]) -> dict[str, Any]:
    if not ratios:
        return {"samples": 0, "ratio_p50": None, "ratio_p95": None, "mean_bias_pct": None}
    mean_ratio = sum(ratios) / len(ratios)
    return {
        "samples": len(ratios),
        "ratio_p50": round(_float_percentile(ratios, 0.5), 3),
        "ratio_p95": round(_float_percentile(ratios, 0.95), 3),
        "mean_bias_pct": round((mean_ratio - 1.0) * 100, 1),
    }


def classify_task_archetype(audit_signals: dict[str, Any]) -> str:
    """按零成本确定性规则将单会话归入任务原型桶（设计 0013 §2.3(1)）。

    支持直接传入完整 ``audit`` 字典，或精简信号字典。
    """
    if "session" in audit_signals and "tools" in audit_signals:
        session = audit_signals.get("session") or {}
        sub = audit_signals.get("subagents") or {}
        cmds = audit_signals.get("commands") or {}
        tools = audit_signals.get("tools") or {}
        outcome = audit_signals.get("outcome_and_rework") or {}
        ev_loop = outcome.get("edit_verify_loop") or {}
        churn = outcome.get("edit_churn") or {}

        has_swarm = bool(sub.get("swarm"))
        sub_count = int((sub.get("summary") or {}).get("count", 0) or 0)
        tool_names = {
            str(row.get("tool") or "")
            for row in tools.get("by_tool") or ()
            if isinstance(row, dict)
        }
        cmd_prefixes = [
            str(row.get("prefix") or "").lower()
            for row in cmds.get("by_prefix") or ()
            if isinstance(row, dict)
        ]
        cmd_prefix_calls = {
            str(row.get("prefix") or "").lower(): int(row.get("calls", 0) or 0)
            for row in cmds.get("by_prefix") or ()
            if isinstance(row, dict)
        }
        cmd_previews = [
            str(rec.get("command_preview") or "").lower()
            for rec in cmds.get("records") or ()
            if isinstance(rec, dict)
        ]
        filter_packs = set((cmds.get("compaction_stats") or {}).get("by_pack") or ())
        cmd_total = int(cmds.get("total", 0) or 0)
        cmd_failed = int(cmds.get("failed", 0) or 0) + int(cmds.get("timeout", 0) or 0)
        remote = session.get("remote")
        edited_files_count = int(churn.get("edited_files_count", 0) or 0)
        fix_cycles = int(ev_loop.get("fix_cycles", 0) or 0)
        syntax_errors = int(ev_loop.get("syntax_errors_caught", 0) or 0)
        read_or_search = sum(
            int(row.get("calls", 0) or 0)
            for row in tools.get("by_tool") or ()
            if isinstance(row, dict)
            and row.get("tool") in (*_READ_TOOLS, *_SYMBOL_NAV_TOOLS, "grep", "glob", "list_dir")
        )
        msg_count = int(session.get("message_count", 0) or 0)
    else:
        has_swarm = bool(audit_signals.get("has_swarm") or audit_signals.get("swarm"))
        sub_count = int(audit_signals.get("subagent_count", 0) or 0)
        tool_names = {str(t) for t in audit_signals.get("tool_names") or ()}
        cmd_prefixes = [str(p).lower() for p in audit_signals.get("cmd_prefixes") or ()]
        cmd_prefix_calls = {
            str(k).lower(): int(v)
            for k, v in (audit_signals.get("cmd_prefix_calls") or {}).items()
        }
        cmd_previews = [str(p).lower() for p in audit_signals.get("cmd_previews") or ()]
        filter_packs = {str(p) for p in audit_signals.get("filter_packs") or ()}
        cmd_total = int(audit_signals.get("cmd_total", 0) or 0)
        cmd_failed = int(audit_signals.get("cmd_failed", 0) or 0)
        remote = audit_signals.get("remote")
        edited_files_count = int(audit_signals.get("edited_files_count", 0) or 0)
        fix_cycles = int(audit_signals.get("fix_cycles", 0) or 0)
        syntax_errors = int(audit_signals.get("syntax_errors_caught", 0) or 0)
        read_or_search = int(audit_signals.get("read_or_search_calls", 0) or 0)
        msg_count = int(audit_signals.get("message_count", 0) or 0)

    if has_swarm or sub_count >= 3:
        return "swarm_orchestration"
    if (
        any(t.startswith("media_") for t in tool_names)
        or "media-log" in filter_packs
        or any(tok in p for p in (*cmd_prefixes, *cmd_previews) for tok in ("ffmpeg", "ffprobe"))
    ):
        return "media_analysis"
    ssh_calls = sum(
        cnt for pref, cnt in cmd_prefix_calls.items() if pref == "ssh" or pref.startswith("ssh ")
    )
    if (
        "ssh_exec" in tool_names
        or bool(remote)
        or (cmd_total > 0 and ssh_calls / cmd_total >= 0.5)
    ):
        return "remote_ops"
    used_build_test = any(
        pref in _BUILD_TEST_PREFIXES
        or any(pref.startswith(f"{bp} ") for bp in _BUILD_TEST_PREFIXES)
        for pref in cmd_prefixes
    )
    if used_build_test and (
        fix_cycles >= 1 or syntax_errors >= 1 or (cmd_failed >= 1 and edited_files_count >= 1)
    ):
        return "build_debug"
    if edited_files_count >= 3:
        return "multi_file_refactor"
    if 1 <= edited_files_count <= 2:
        return "single_file_edit"
    if edited_files_count == 0 and (read_or_search > 0 or msg_count >= 2):
        return "qa_research"
    return "general"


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
    completed_idx: dict[str, int] = {}
    applied_by_wt: dict[str, dict[str, Any]] = {}
    for idx, ev in enumerate(events):
        et = ev.get("type")
        if et == "worktree/applied":
            wt_id = ev.get("worktree_id")
            if isinstance(wt_id, str) and wt_id:
                rec = applied_by_wt.setdefault(
                    wt_id, {"merged": False, "conflict": False, "conflict_files": []}
                )
                if not ev.get("check_only") and ev.get("ok"):
                    rec["merged"] = True
                if ev.get("conflict"):
                    rec["conflict"] = True
                    for cf in ev.get("conflict_files") or ():
                        if isinstance(cf, str) and cf not in rec["conflict_files"]:
                            rec["conflict_files"].append(cf)
            continue
        cid = ev.get("child_id")
        if not isinstance(cid, str):
            continue
        if et == "subagent/started":
            started[cid] = ev
        elif et == "subagent/completed":
            completed[cid] = ev
            completed_idx[cid] = idx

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
    wt_outcomes = {
        "used": 0,
        "merged": 0,
        "empty_discarded": 0,
        "conflict": 0,
        "abandoned": 0,
        "out_of_scope_count": 0,
    }

    for cid in dict.fromkeys([*started, *completed]):
        st = started.get(cid, {})
        dn = completed.get(cid, {})
        status = str(dn.get("status") or "unknown")
        role = str(dn.get("role") or st.get("role") or "general")
        isolation = str(dn.get("isolation") or st.get("isolation") or "none")
        raw_usage = dn.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        wt_info = dn.get("worktree") if isinstance(dn.get("worktree"), dict) else None
        wt_id = wt_info.get("id") if isinstance(wt_info, dict) else None
        applied = applied_by_wt.get(wt_id) if isinstance(wt_id, str) else None
        wt_merged = bool(
            (wt_info and wt_info.get("merged")) or (applied and applied["merged"])
        )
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
            "worktree": wt_info,
            "started_at": st.get("at"),
            "completed_at": dn.get("at"),
        }
        tree.append(node)
        summary["count"] += 1
        bucket = status if status in summary else "unknown"
        summary[bucket] += 1
        if isolation == "worktree" or wt_info is not None:
            summary["worktree_used"] += 1
            wt_outcomes["used"] += 1
            if wt_merged:
                summary["worktree_merged"] += 1
                wt_outcomes["merged"] += 1
            elif wt_info and (
                wt_info.get("empty_discarded") or wt_info.get("state") == "discarded"
            ):
                wt_outcomes["empty_discarded"] += 1
            elif (
                (wt_info and (wt_info.get("conflict") or wt_info.get("state") == "conflict"))
                or (applied and applied["conflict"])
            ):
                wt_outcomes["conflict"] += 1
            else:
                wt_outcomes["abandoned"] += 1
            if wt_info:
                wt_outcomes["out_of_scope_count"] += len(wt_info.get("out_of_scope_files") or ())
        elif wt_merged:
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

    # 跨父子/兄弟代理重复探索统计
    child_read_sets: dict[str, set[str]] = {}
    for node in tree:
        cid = node["child_id"]
        try:
            cpath = store.path_for(cid)
        except (SessionError, OSError):
            continue
        if not cpath.is_file():
            continue
        cevents = _read_jsonl(cpath)
        if not cevents:
            continue
        c_args_map = _extract_call_args_map(cevents)
        reads: set[str] = set()
        for cev in cevents:
            if cev.get("type") == "tool/executed" and cev.get("tool") in _READ_TOOLS:
                reads.update(_event_paths(cev, c_args_map))
        if not reads:
            # 旧日志无 tool/executed 兜底
            for cev in cevents:
                if cev.get("type") != "message":
                    continue
                msg = cev.get("message")
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                for call in msg.get("tool_calls") or ():
                    if not isinstance(call, dict):
                        continue
                    raw_fn = call.get("function")
                    fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
                    if fn.get("name") in _READ_TOOLS:
                        info = c_args_map.get(str(call.get("id") or ""))
                        if info:
                            reads.update(_extract_args_paths(info["args"]))
        if reads:
            child_read_sets[cid] = reads

    child_union: set[str] = set()
    file_child_count: Counter[str] = Counter()
    file_earliest_done: dict[str, int] = {}
    for cid, reads in child_read_sets.items():
        child_union.update(reads)
        done_pos = completed_idx.get(cid)
        for p in reads:
            file_child_count[p] += 1
            if done_pos is not None:
                prev = file_earliest_done.get(p)
                if prev is None or done_pos < prev:
                    file_earliest_done[p] = done_pos

    sibling_overlap = {p for p, cnt in file_child_count.items() if cnt >= 2}
    parent_reread: set[str] = set()
    if file_earliest_done:
        p_args_map = _extract_call_args_map(events)
        p_has_tool_exec = any(e.get("type") == "tool/executed" for e in events)
        for idx, ev in enumerate(events):
            if p_has_tool_exec:
                if ev.get("type") == "tool/executed" and ev.get("tool") in _READ_TOOLS:
                    for p in _event_paths(ev, p_args_map):
                        done_pos = file_earliest_done.get(p)
                        if done_pos is not None and idx > done_pos:
                            parent_reread.add(p)
            elif ev.get("type") == "message":
                msg = ev.get("message")
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                for call in msg.get("tool_calls") or ():
                    if not isinstance(call, dict):
                        continue
                    raw_fn = call.get("function")
                    fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
                    if fn.get("name") in _READ_TOOLS:
                        info = p_args_map.get(str(call.get("id") or ""))
                        if info:
                            for p in _extract_args_paths(info["args"]):
                                done_pos = file_earliest_done.get(p)
                                if done_pos is not None and idx > done_pos:
                                    parent_reread.add(p)

    dup_exploration = {
        "parent_reread_files": len(parent_reread),
        "parent_reread_rate": (
            round(len(parent_reread) / len(child_union), 4) if child_union else None
        ),
        "sibling_overlap_files": len(sibling_overlap),
        "sibling_overlap_rate": (
            round(len(sibling_overlap) / len(child_union), 4)
            if len(child_read_sets) >= 2 and child_union
            else None
        ),
        "sample_files": sorted(parent_reread | sibling_overlap)[:10],
    }

    return tree, {
        "summary": summary,
        "by_role": sorted(by_role.values(), key=lambda x: -x["count"]),
        "duplicate_exploration": dup_exploration,
        "worktree_outcomes": wt_outcomes,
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

    # 基础会话信息与 Harness 指纹（绝不用当前运行 __version__ 覆盖历史会话）
    title = None
    model = None
    effort = None
    perm_mode = "workspace-write"
    approval_policy = "ask"
    harness_info: dict[str, Any] = {}
    first_harness_ver: str | None = None
    first_harness_sha: str | None = None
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
        elif t in ("turn/started", "turn/completed") and isinstance(ev.get("harness"), dict):
            h = ev["harness"]
            if first_harness_ver is None and isinstance(h.get("xsgent_version"), str):
                first_harness_ver = h["xsgent_version"]
            if first_harness_sha is None and isinstance(h.get("harness_git_sha"), str):
                first_harness_sha = h["harness_git_sha"]
            harness_info = {
                **harness_info,
                **{k: v for k, v in h.items() if v is not None},
            }

    xsgent_ver = (
        str(meta["xsgent_version"])
        if isinstance(meta.get("xsgent_version"), str) and meta["xsgent_version"]
        else (first_harness_ver or "unknown")
    )
    harness_sha = (
        str(meta["harness_git_sha"])
        if isinstance(meta.get("harness_git_sha"), str) and meta["harness_git_sha"]
        else first_harness_sha
    )
    call_args_by_id = _extract_call_args_map(events)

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

    priced_models = sum(1 for r in by_model.values() if r["cost"])
    unpriced_tokens = sum(
        int(r.get("total_tokens", 0) or 0) for r in by_model.values() if not r["cost"]
    )
    cost_coverage = {
        "complete": cost_dict is not None,
        "priced_models": priced_models,
        "total_models": len(by_model),
        "unpriced_main_tokens": unpriced_tokens,
        "unpriced_subagent_tokens": int(sub_usage.get("total_tokens", 0) or 0),
    }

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
    raw_chars_total = 0
    compacted_chars_total = 0
    fallback_count = 0
    by_fallback_reason: Counter[str] = Counter()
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
    # 发现漏斗 & 符号导航 & 编辑返工
    search_calls = 0
    empty_searches = 0
    searches_followed_by_call = 0
    mcp_call_invocations = 0
    deferred_builtin_calls = 0
    deferred_builtin_bypasses = 0
    symbol_calls = 0
    raw_explore_calls = 0
    edits_by_path: Counter[str] = Counter()
    total_edits = 0
    gross_lines_changed = 0
    defer_builtin_enabled = bool(harness_info.get("defer_builtin_tools"))

    for ev_idx, ev in enumerate(tool_events):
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

        # 符号导航 vs 原始探索
        if name in _SYMBOL_NAV_TOOLS:
            symbol_calls += 1
        elif name in _RAW_EXPLORE_TOOLS:
            raw_explore_calls += 1

        # 延迟工具发现漏斗
        disc = ev.get("discovery") if isinstance(ev.get("discovery"), dict) else None
        is_search = name == "mcp_search_tools" or (
            disc is not None and disc.get("action") == "search"
        )
        if is_search:
            search_calls += 1
            is_empty_search = False
            if disc is not None:
                total_m = disc.get("total_matches")
                ret_m = disc.get("returned")
                if (isinstance(total_m, int) and total_m == 0) or (
                    total_m is None and isinstance(ret_m, int) and ret_m == 0
                ):
                    empty_searches += 1
                    is_empty_search = True
            # 非空搜索：检查接下来 2 个工具事件内是否触发了按需调用/延迟工具/MCP 工具
            if not is_empty_search:
                for nxt in tool_events[ev_idx + 1 : ev_idx + 3]:
                    nxt_name = str(nxt.get("tool") or "")
                    nxt_disc = (
                        nxt.get("discovery") if isinstance(nxt.get("discovery"), dict) else None
                    )
                    nxt_src = str(nxt.get("source") or "")
                    if (
                        nxt_name == "mcp_call_tool"
                        or (nxt_disc is not None and nxt_disc.get("action") == "call")
                        or nxt_name in DEFERRED_BUILTIN_TOOLS
                        or nxt_src.startswith("mcp:")
                    ):
                        searches_followed_by_call += 1
                        break
        if name == "mcp_call_tool" or (disc is not None and disc.get("action") == "call"):
            mcp_call_invocations += 1
        if (disc is not None and disc.get("is_deferred_builtin") is True) or (
            name in DEFERRED_BUILTIN_TOOLS
        ):
            deferred_builtin_calls += 1

        # 编辑 Churn 统计
        if name in _EDIT_TOOLS and status == "ok":
            total_edits += 1
            epaths = _event_paths(ev, call_args_by_id)
            for p in epaths:
                edits_by_path[p] += 1
            raw_edit = ev.get("edit")
            if isinstance(raw_edit, dict):
                gross_lines_changed += int(raw_edit.get("added_lines", 0) or 0) + int(
                    raw_edit.get("removed_lines", 0) or 0
                )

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
            preview_text = str(cmd.get("command_preview") or "")
            # 用最新规则重新判定（修复旧日志复合命令漏算与纯格式化写入误算）
            is_verify = (
                is_verify_command(preview_text) if preview_text else bool(cmd.get("is_verify"))
            )
            masked_failure = cmd.get("masked_failure")
            verify_level = classify_verify_level(preview_text) if is_verify else "L0"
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
                raw_c = int(cmd.get("output_raw_chars", 0) or 0)
                ps["raw_chars"] += raw_c
                comp_c = int(cmd.get("output_compacted_chars", 0) or 0)
                if comp_c <= 0 and raw_c > 0 and 0 < out_chars <= raw_c:
                    comp_c = out_chars
                if raw_c > 0:
                    raw_chars_total += raw_c
                    compacted_chars_total += comp_c
                if isinstance(cmd.get("spill_ref"), str):
                    spill_ref_to_pack[cmd["spill_ref"]] = pack
            fb_reason = cmd.get("filter_fallback_reason")
            if isinstance(fb_reason, str) and fb_reason:
                fallback_count += 1
                by_fallback_reason[fb_reason] += 1
            if defer_builtin_enabled and _is_deferred_builtin_bypass(
                prefix, str(cmd.get("command_preview") or "")
            ):
                deferred_builtin_bypasses += 1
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
                    "verify_level": verify_level,
                    "masked_failure": masked_failure,
                    "background": bool(cmd.get("background")),
                    "job_id": cmd.get("job_id"),
                    "status": "failed" if (masked_failure and status == "ok") else status,
                    "reason_code": reason,
                    "exit_code": ec,
                    "timed_out": bool(cmd.get("timed_out")),
                    "timeout_seconds": cmd.get("timeout_seconds"),
                    "exec_ms": exec_ms,
                    "approval_wait_ms": ev.get("approval_wait_ms", 0),
                    "output_compacted": bool(cmd.get("output_compacted")),
                    "output_raw_chars": int(cmd.get("output_raw_chars", 0) or 0),
                    "output_compacted_chars": int(cmd.get("output_compacted_chars", 0) or 0),
                    "filter_pack": cmd.get("filter_pack"),
                    "filter_fallback_reason": cmd.get("filter_fallback_reason"),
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
    saved_chars_total = max(0, raw_chars_total - compacted_chars_total)
    compression_ratio = (
        round(compacted_chars_total / raw_chars_total, 4) if raw_chars_total > 0 else None
    )

    # 未回读重试嫌疑：输出被精简、spill_ref 未被回读、且紧接着 2 个工具内同命令前缀再次失败
    unrecalled_retry_suspects = 0
    for idx, ev in enumerate(tool_events):
        if ev.get("tool") != "run_command":
            continue
        cmd = ev.get("cmd")
        if not isinstance(cmd, dict) or not cmd.get("output_compacted"):
            continue
        sref = cmd.get("spill_ref")
        if isinstance(sref, str) and sref in recalled_refs:
            continue
        prefix = (
            normalize_command_prefix(
                cmd.get("command_prefix"), str(cmd.get("command_preview") or "")
            )
            or "cmd"
        )
        for nxt in tool_events[idx + 1 : idx + 3]:
            if nxt.get("tool") != "run_command":
                continue
            ncmd = nxt.get("cmd")
            if not isinstance(ncmd, dict):
                continue
            npref = (
                normalize_command_prefix(
                    ncmd.get("command_prefix"), str(ncmd.get("command_preview") or "")
                )
                or "cmd"
            )
            if npref == prefix and nxt.get("status") in ("failed", "timeout"):
                unrecalled_retry_suspects += 1
                break

    # Edit → Verify 闭环与语法修错步数
    has_any_turn_id = any(
        isinstance(ev.get("turn_id"), str) and ev.get("turn_id") for ev in tool_events
    )
    grouped_tools: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for idx, ev in enumerate(tool_events):
        key = str(ev.get("turn_id") or "__session__") if has_any_turn_id else "__session__"
        grouped_tools.setdefault(key, []).append((idx, ev))

    # 后台任务完成结果映射（关联后台验证命令的真实退出码）
    bg_exit_by_id: dict[str, dict[str, Any]] = {}
    for bg_ev in bg_events:
        jid = bg_ev.get("job_id")
        if isinstance(jid, str) and jid:
            bg_exit_by_id[jid] = bg_ev

    turns_with_edits = 0
    turns_with_edits_verified = 0
    turns_with_final_verify = 0
    first_pass_verify_ok = 0
    final_verify_green_turns = 0
    masked_verify_failures = 0
    verify_levels: Counter[str] = Counter()
    fix_cycles = 0
    fix_cycle_steps = 0
    syntax_fix_steps: list[int] = []
    pending_syntax: dict[str, tuple[int, int | None]] = {}

    for _tid, items in grouped_tools.items():
        saw_edit = False
        verifies_after_edit: list[bool] = []
        # 状态机：unmodified -> unverified -> running / passed / failed -> (再编辑) unverified
        state = "unmodified"
        pending_fail_verify: tuple[int, int | None] | None = None
        for seq_idx, ev in items:
            tname = str(ev.get("tool") or "")
            tstatus = str(ev.get("status") or "ok")
            ev_step = ev.get("step") if isinstance(ev.get("step"), int) else None
            is_edit_ok = tname in _EDIT_TOOLS and tstatus == "ok"
            cmd = ev.get("cmd")
            preview_text = str(cmd.get("command_preview") or "") if isinstance(cmd, dict) else ""
            is_verify = (
                tname == "run_command"
                and isinstance(cmd, dict)
                and (
                    is_verify_command(preview_text)
                    if preview_text
                    else bool(cmd.get("is_verify"))
                )
            )
            epaths = _event_paths(ev, call_args_by_id) if tname in _EDIT_TOOLS else []

            if ev.get("syntax_error_detected"):
                for p in epaths or [f"__anon_{seq_idx}"]:
                    pending_syntax[p] = (seq_idx, ev_step)
            elif is_edit_ok:
                for p in epaths:
                    if p in pending_syntax:
                        s_idx, s_step = pending_syntax.pop(p)
                        delta = (
                            ev_step - s_step
                            if ev_step is not None and s_step is not None and ev_step > s_step
                            else max(1, seq_idx - s_idx)
                        )
                        syntax_fix_steps.append(delta)

            if is_edit_ok:
                saw_edit = True
                state = "unverified"
                if pending_fail_verify is not None:
                    f_idx, f_step = pending_fail_verify
                    delta = (
                        ev_step - f_step
                        if ev_step is not None and f_step is not None and ev_step > f_step
                        else max(1, seq_idx - f_idx)
                    )
                    fix_cycles += 1
                    fix_cycle_steps += delta
                    pending_fail_verify = None
            elif is_verify and isinstance(cmd, dict):
                v_lvl = classify_verify_level(preview_text) if preview_text else "L1"
                verify_levels[v_lvl] += 1
                is_bg = bool(cmd.get("background"))
                jid = cmd.get("job_id")
                has_masked = bool(cmd.get("masked_failure"))
                if has_masked:
                    masked_verify_failures += 1
                if is_bg and isinstance(jid, str) and jid:
                    bg_done = bg_exit_by_id.get(jid)
                    if bg_done is None:
                        if saw_edit:
                            state = "running"
                        pending_fail_verify = None
                        continue
                    ok = bg_done.get("exit_code") == 0 and not bg_done.get("killed_by_user")
                else:
                    ok = (tstatus == "ok") and not has_masked
                if saw_edit:
                    verifies_after_edit.append(ok)
                    state = "passed" if ok else "failed"
                pending_fail_verify = (seq_idx, ev_step) if not ok else None

        if saw_edit:
            turns_with_edits += 1
            if verifies_after_edit:
                turns_with_edits_verified += 1
                if verifies_after_edit[0]:
                    first_pass_verify_ok += 1
            if state in ("passed", "failed"):
                turns_with_final_verify += 1
            if state == "passed":
                final_verify_green_turns += 1

    syntax_fix_steps_avg = (
        round(sum(syntax_fix_steps) / len(syntax_fix_steps), 2) if syntax_fix_steps else None
    )

    # 净改动与 Edit Churn
    net_diff_turns = [
        ev["git_net_diff"]
        for ev in turn_events
        if isinstance(ev.get("git_net_diff"), dict)
    ]
    net_lines_changed: int | None = (
        sum(
            int(d.get("added", 0) or 0) + int(d.get("removed", 0) or 0)
            for d in net_diff_turns
        )
        if net_diff_turns
        else None
    )
    churn_ratio = (
        round(gross_lines_changed / net_lines_changed, 2)
        if net_lines_changed is not None and net_lines_changed > 0
        else None
    )
    repeat_edited_files = [
        {"path": p, "edits": c}
        for p, c in edits_by_path.most_common()
        if c >= 3
    ]

    # 用户摩擦：区分真实用户插话与系统通知（如权限切换）
    def _is_system_interjection_text(text: str) -> bool:
        return (
            text.startswith("[系统权限变更]")
            or text.startswith("我已把本会话权限切换为 ")
            or "[系统权限变更]" in text
        )

    interjection_ev_list = [ev for ev in events if ev.get("type") == "turn/interjection"]
    system_interjections = 0
    if interjection_ev_list:
        interjection_events = 0
        for ev in interjection_ev_list:
            src = str(ev.get("source") or "user")
            if src != "user":
                system_interjections += 1
            else:
                interjection_events += 1
    else:
        interjection_events = 0
        for ev in events:
            if (
                ev.get("type") == "message"
                and isinstance(ev.get("message"), dict)
                and ev["message"].get("role") == "user"
                and isinstance(ev["message"].get("content"), str)
                and ev["message"]["content"].lstrip().startswith(_INTERJECTION_PREFIX)
            ):
                body = (
                    ev["message"]["content"].lstrip()[len(_INTERJECTION_PREFIX) :].strip()
                )
                if _is_system_interjection_text(body):
                    system_interjections += 1
                else:
                    interjection_events += 1

    cancellations_total = 0
    cancellations_early = 0
    cancellations_late = 0
    for ev in turn_events:
        if ev.get("status") == "cancelled":
            cancellations_total += 1
            raw_tm = ev.get("timing_ms")
            wall = raw_tm.get("wall") if isinstance(raw_tm, dict) else None
            if isinstance(wall, int | float):
                if wall < 5_000:
                    cancellations_early += 1
                elif wall >= 30_000:
                    cancellations_late += 1

    model_escalations = 0
    recent_ops: list[bool] = []
    last_model_seen: str | None = None
    for ev in events:
        et = ev.get("type")
        if et == "turn/started":
            tm_model = ev.get("model")
            if isinstance(tm_model, str) and tm_model and tm_model != "unknown":
                last_model_seen = tm_model
        elif et in ("tool/executed", "llm/call"):
            if et == "llm/call":
                lm = ev.get("model")
                if isinstance(lm, str) and lm and lm != "unknown":
                    last_model_seen = lm
            st = str(ev.get("status") or "ok")
            rc = str(ev.get("reason_code") or "")
            is_err = (
                st in ("failed", "timeout", "error", "denied", "blocked")
                or bool(ev.get("error_kind"))
                or (et == "tool/executed" and rc not in ("", "OK", "READ_DEDUP_HIT"))
            )
            recent_ops.append(is_err)
            if len(recent_ops) > 3:
                recent_ops.pop(0)
        elif et == "session/model":
            new_m = ev.get("model")
            if (
                isinstance(new_m, str)
                and new_m
                and last_model_seen is not None
                and new_m != last_model_seen
                and any(recent_ops)
            ):
                model_escalations += 1
            if isinstance(new_m, str) and new_m:
                last_model_seen = new_m

    fb_latest: dict[int, str] = {}
    for ev in events:
        if ev.get("type") == "feedback":
            r_idx = ev.get("raw_index")
            rating = str(ev.get("rating") or "")
            if isinstance(r_idx, int) and not isinstance(r_idx, bool) and r_idx >= 0:
                if rating in ("up", "down"):
                    fb_latest[r_idx] = rating
                elif rating == "":
                    fb_latest.pop(r_idx, None)
    thumbs_up = sum(1 for v in fb_latest.values() if v == "up")
    thumbs_down = sum(1 for v in fb_latest.values() if v == "down")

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
    unexpected_cold_starts_count = 0
    ttl_cold_starts_count = 0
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
                raw_gap = ev.get("gap_ms")
                gap_ms: int | None = None
                if isinstance(raw_gap, int | float) and raw_gap >= 0:
                    gap_ms = round(float(raw_gap))
                else:
                    t_prev = _parse_iso(previous.get("at"))
                    t_cur = _parse_iso(ev.get("at"))
                    if t_prev is not None and t_cur is not None:
                        diff_ms = round((t_cur - t_prev).total_seconds() * 1000)
                        if diff_ms >= 0:
                            gap_ms = diff_ms
                if gap_ms is None:
                    cause = "unknown"
                elif gap_ms >= _TTL_EXPIRY_GAP_MS:
                    cause = "ttl_expiry"
                else:
                    cause = "unexpected_miss"
                if cause == "ttl_expiry":
                    ttl_cold_starts_count += 1
                else:
                    unexpected_cold_starts_count += 1
                cold_starts.append(
                    {
                        "turn_id": turn,
                        "model": ev["model"],
                        "at": ev.get("at"),
                        "gap_ms": gap_ms,
                        "cause": cause,
                    }
                )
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

    # 静默上下文裁剪聚合
    calls_trimmed = 0
    dropped_turns_total = 0
    shortened_tools_total = 0
    dropped_messages_total = 0
    # Token 估算偏差校准
    cal_ratios: list[float] = []
    cal_by_model: dict[str, list[float]] = {}
    # LLM 可靠性：finish_reason、重试/退避、按协议聚合
    finish_counts: Counter[str] = Counter()
    finish_by_model: dict[str, Counter[str]] = {}
    total_retry_count = 0
    total_retry_backoff_ms = 0
    retried_calls = 0
    retries_by_protocol: dict[str, dict[str, int]] = {}
    retries_by_model: dict[str, dict[str, int]] = {}
    proto_acc: dict[str, dict[str, Any]] = {}

    for ev in llm_events:
        ct = ev.get("context_trimmed")
        if isinstance(ct, dict):
            dt = int(ct.get("dropped_turns", 0) or 0)
            st = int(ct.get("shortened_tools", 0) or 0)
            dm = int(ct.get("dropped_messages", 0) or 0)
            if dt > 0 or st > 0 or dm > 0:
                calls_trimmed += 1
                dropped_turns_total += dt
                shortened_tools_total += st
                dropped_messages_total += dm

        usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
        est_tok = ev.get("estimated_prompt_tokens")
        act_tok = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        mname = str(ev.get("model") or "unknown")
        if (
            isinstance(est_tok, int | float)
            and est_tok > 0
            and isinstance(act_tok, int | float)
            and act_tok > 0
        ):
            ratio = float(est_tok) / float(act_tok)
            cal_ratios.append(ratio)
            cal_by_model.setdefault(mname, []).append(ratio)

        fr = ev.get("finish_reason")
        if isinstance(fr, str) and fr.strip():
            fr_norm = fr.strip().lower()
            finish_counts[fr_norm] += 1
            finish_by_model.setdefault(mname, Counter())[fr_norm] += 1

        rc_val = int(ev.get("retry_count", 0) or 0)
        rb_val = int(ev.get("retry_backoff_ms", 0) or 0)
        total_retry_count += rc_val
        total_retry_backoff_ms += rb_val
        if rc_val > 0:
            retried_calls += 1

        proto = str(ev.get("protocol") or "unknown")
        rp = retries_by_protocol.setdefault(
            proto, {"retry_count": 0, "retry_backoff_ms": 0, "retried_calls": 0}
        )
        rp["retry_count"] += rc_val
        rp["retry_backoff_ms"] += rb_val
        if rc_val > 0:
            rp["retried_calls"] += 1

        rm = retries_by_model.setdefault(
            mname, {"retry_count": 0, "retry_backoff_ms": 0, "retried_calls": 0}
        )
        rm["retry_count"] += rc_val
        rm["retry_backoff_ms"] += rb_val
        if rc_val > 0:
            rm["retried_calls"] += 1

        pa = proto_acc.setdefault(
            proto,
            {
                "calls": 0,
                "errors": 0,
                "retries": 0,
                "retry_backoff_ms": 0,
                "ttft_sum": 0,
                "ttft_cnt": 0,
                "dur_sum": 0,
                "dur_cnt": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "cache_complete": True,
            },
        )
        pa["calls"] += 1
        if ev.get("status") == "error":
            pa["errors"] += 1
        pa["retries"] += rc_val
        pa["retry_backoff_ms"] += rb_val
        if isinstance(ev.get("ttft_ms"), int | float):
            pa["ttft_sum"] += int(ev["ttft_ms"])
            pa["ttft_cnt"] += 1
        if isinstance(ev.get("duration_ms"), int | float):
            pa["dur_sum"] += int(ev["duration_ms"])
            pa["dur_cnt"] += 1
        if isinstance(usage, dict) and usage.get("prompt_tokens"):
            pa["prompt_tokens"] += int(usage.get("prompt_tokens", 0) or 0)
            if usage.get("cached_tokens") is None:
                pa["cache_complete"] = False
            else:
                pa["cached_tokens"] += int(usage.get("cached_tokens", 0) or 0)

    by_protocol_summary: dict[str, dict[str, Any]] = {}
    for proto, pa in sorted(proto_acc.items()):
        by_protocol_summary[proto] = {
            "calls": pa["calls"],
            "errors": pa["errors"],
            "retries": pa["retries"],
            "retry_backoff_ms": pa["retry_backoff_ms"],
            "avg_ttft_ms": round(pa["ttft_sum"] / pa["ttft_cnt"]) if pa["ttft_cnt"] else None,
            "avg_duration_ms": round(pa["dur_sum"] / pa["dur_cnt"]) if pa["dur_cnt"] else None,
            "cache_hit_rate": (
                round(pa["cached_tokens"] / pa["prompt_tokens"], 4)
                if pa["prompt_tokens"] and pa["cache_complete"]
                else None
            ),
        }

    # 压缩后重读率、Token-Steps 驻留成本、读取消费效率
    pre_read_files: set[str] = set()
    active_reread_win: dict[str, Any] | None = None
    compactions_analyzed = 0
    reread_pre_total = 0
    reread_hits_total = 0
    reread_sample_files: set[str] = set()

    residency_active: list[dict[str, Any]] = []
    residency_totals: dict[str, dict[str, int]] = {}

    all_read_files: set[str] = set()
    read_files_used: set[str] = set()

    def _flush_reread_win() -> None:
        nonlocal active_reread_win, reread_pre_total, reread_hits_total
        if active_reread_win is None:
            return
        reread_pre_total += len(active_reread_win["pre_files"])
        reread_hits_total += len(active_reread_win["reread"])
        reread_sample_files.update(active_reread_win["reread"])
        active_reread_win = None

    def _flush_residency() -> None:
        for item in residency_active:
            rt = residency_totals.setdefault(
                item["tool"], {"token_steps": 0, "calls": 0, "surviving_steps_sum": 0}
            )
            rt["token_steps"] += item["est_tokens"] * item["surviving_steps"]
            rt["calls"] += 1
            rt["surviving_steps_sum"] += item["surviving_steps"]
        residency_active.clear()

    def _mark_text_refs(text: str) -> None:
        if not text or not all_read_files:
            return
        for p in all_read_files - read_files_used:
            base = p.rsplit("/", 1)[-1]
            if p in text or (len(base) >= 3 and base in text):
                read_files_used.add(p)

    # 若是老会话，构建 tool_call_id -> legacy record 映射以便按事件时序分析
    legacy_by_cid: dict[str, dict[str, Any]] = (
        {str(rec.get("call_id") or ""): rec for rec in tool_events if rec.get("call_id")}
        if is_legacy
        else {}
    )

    for ev in events:
        et = ev.get("type")
        if et == "compaction":
            _flush_reread_win()
            _flush_residency()
            compactions_analyzed += 1
            if pre_read_files:
                active_reread_win = {
                    "pre_files": set(pre_read_files),
                    "remaining": 10,
                    "reread": set(),
                }
        elif et == "llm/call":
            if ev.get("purpose", "main") == "main":
                for item in residency_active:
                    item["surviving_steps"] += 1
        elif et == "tool/executed":
            tname = str(ev.get("tool") or "")
            tpaths = _event_paths(ev, call_args_by_id)
            out_chars = int(ev.get("output_chars", 0) or 0)
            if out_chars > 0:
                residency_active.append(
                    {"tool": tname, "est_tokens": max(1, out_chars // 3), "surviving_steps": 0}
                )
            is_read = tname in _READ_TOOLS
            if active_reread_win is not None:
                active_reread_win["remaining"] -= 1
                if is_read:
                    for p in tpaths:
                        if p in active_reread_win["pre_files"]:
                            active_reread_win["reread"].add(p)
                if active_reread_win["remaining"] <= 0:
                    _flush_reread_win()
            if is_read:
                pre_read_files.update(tpaths)
                all_read_files.update(tpaths)
            elif tname in _EDIT_TOOLS and ev.get("status") == "ok":
                for p in tpaths:
                    if p in all_read_files:
                        read_files_used.add(p)
            elif tname == "run_command" and isinstance(ev.get("cmd"), dict):
                cmd_preview = str(ev["cmd"].get("command_preview") or "")
                cid = str(ev.get("call_id") or "")
                if cid in call_args_by_id:
                    cmd_preview = f"{cmd_preview} {call_args_by_id[cid]['args'].get('command', '')}"
                _mark_text_refs(cmd_preview)
        elif et == "message":
            msg = ev.get("message")
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role == "assistant":
                content = msg.get("content")
                if isinstance(content, str) and content:
                    _mark_text_refs(content)
            elif is_legacy and role == "tool":
                cid = str(msg.get("tool_call_id") or "")
                lrec = legacy_by_cid.get(cid)
                if lrec is not None:
                    tname = str(lrec.get("tool") or "")
                    tpaths = _event_paths(lrec, call_args_by_id)
                    out_chars = int(lrec.get("output_chars", 0) or 0)
                    if out_chars > 0:
                        residency_active.append(
                            {
                                "tool": tname,
                                "est_tokens": max(1, out_chars // 3),
                                "surviving_steps": 0,
                            }
                        )
                    is_read = tname in _READ_TOOLS
                    if active_reread_win is not None:
                        active_reread_win["remaining"] -= 1
                        if is_read:
                            for p in tpaths:
                                if p in active_reread_win["pre_files"]:
                                    active_reread_win["reread"].add(p)
                        if active_reread_win["remaining"] <= 0:
                            _flush_reread_win()
                    if is_read:
                        pre_read_files.update(tpaths)
                        all_read_files.update(tpaths)
                    elif tname in _EDIT_TOOLS and lrec.get("status") == "ok":
                        for p in tpaths:
                            if p in all_read_files:
                                read_files_used.add(p)
                    elif tname == "run_command" and isinstance(lrec.get("cmd"), dict):
                        _mark_text_refs(str(lrec["cmd"].get("command_preview") or ""))

    _flush_reread_win()
    _flush_residency()

    residency_by_tool = [
        {
            "tool": tname,
            "token_steps": rt["token_steps"],
            "calls": rt["calls"],
            "avg_surviving_steps": round(rt["surviving_steps_sum"] / rt["calls"], 2),
        }
        for tname, rt in sorted(residency_totals.items(), key=lambda kv: -kv[1]["token_steps"])[:10]
    ]
    wasted_read_files = max(0, len(all_read_files) - len(read_files_used))
    calibration_doc = {
        **_calibration_stats(cal_ratios),
        "by_model": {m: _calibration_stats(rs) for m, rs in sorted(cal_by_model.items())},
    }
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
        "schema_version": "1.2",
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
            "xsgent_version": xsgent_ver,
            "harness_git_sha": harness_sha,
            "harness": harness_info,
            "task_archetype": "general",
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
            "cost_coverage": cost_coverage,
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
                "raw_chars_total": raw_chars_total,
                "compacted_chars_total": compacted_chars_total,
                "saved_chars_total": saved_chars_total,
                "est_saved_tokens": saved_chars_total // 3,
                "compression_ratio": compression_ratio,
                "fallback_count": fallback_count,
                "by_fallback_reason": dict(by_fallback_reason),
                "unrecalled_retry_suspects": unrecalled_retry_suspects,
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
            "discovery_funnel": {
                "search_calls": search_calls,
                "empty_searches": empty_searches,
                "empty_search_rate": (
                    round(empty_searches / search_calls, 4) if search_calls else None
                ),
                "searches_followed_by_call": searches_followed_by_call,
                "search_to_call_rate": (
                    round(searches_followed_by_call / search_calls, 4) if search_calls else None
                ),
                "mcp_call_invocations": mcp_call_invocations,
                "deferred_builtin_calls": deferred_builtin_calls,
                "deferred_builtin_bypasses": deferred_builtin_bypasses,
            },
            "symbol_nav": {
                "symbol_calls": symbol_calls,
                "raw_explore_calls": raw_explore_calls,
                "symbol_adoption_rate": (
                    round(symbol_calls / (symbol_calls + raw_explore_calls), 4)
                    if (symbol_calls + raw_explore_calls) > 0
                    else None
                ),
            },
        },
        "subagents": {
            "tree": sub_tree,
            "summary": sub_meta["summary"],
            "by_role": sub_meta["by_role"],
            "swarm": swarm_info,
            "duplicate_exploration": sub_meta["duplicate_exploration"],
            "worktree_outcomes": sub_meta["worktree_outcomes"],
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
            "unexpected_cold_starts_count": unexpected_cold_starts_count,
            "ttl_cold_starts_count": ttl_cold_starts_count,
            "context_trimmed": {
                "calls_trimmed": calls_trimmed,
                "dropped_turns_total": dropped_turns_total,
                "shortened_tools_total": shortened_tools_total,
                "dropped_messages_total": dropped_messages_total,
            },
            "post_compaction_reread": {
                "compactions_analyzed": compactions_analyzed,
                "pre_files": reread_pre_total,
                "reread_files": reread_hits_total,
                "reread_rate": (
                    round(reread_hits_total / reread_pre_total, 4) if reread_pre_total else None
                ),
                "sample_files": sorted(reread_sample_files)[:10],
            },
            "residency_cost": {
                "total_token_steps": sum(rt["token_steps"] for rt in residency_totals.values()),
                "by_tool": residency_by_tool,
            },
            "read_efficiency": {
                "files_read": len(all_read_files),
                "files_used": len(read_files_used),
                "wasted_read_files": wasted_read_files,
                "wasted_read_rate": (
                    round(wasted_read_files / len(all_read_files), 4) if all_read_files else None
                ),
            },
            "token_estimator_calibration": calibration_doc,
            "step_curve": step_curve,
        },
        "outcome_and_rework": {
            "edit_verify_loop": {
                "turns_with_edits": turns_with_edits,
                "turns_with_edits_verified": turns_with_edits_verified,
                "turns_with_final_verify": turns_with_final_verify,
                "verify_coverage_rate": (
                    round(turns_with_edits_verified / turns_with_edits, 4)
                    if turns_with_edits
                    else None
                ),
                "verify_runs": verify_count,
                "verify_levels": dict(verify_levels),
                "masked_verify_failures": masked_verify_failures,
                "first_pass_verify_ok": first_pass_verify_ok,
                "first_pass_verify_rate": (
                    round(first_pass_verify_ok / turns_with_edits_verified, 4)
                    if turns_with_edits_verified
                    else None
                ),
                "final_verify_green_turns": final_verify_green_turns,
                "final_verify_green_rate": (
                    round(final_verify_green_turns / turns_with_final_verify, 4)
                    if turns_with_final_verify
                    else None
                ),
                "fix_cycles": fix_cycles,
                "fix_cycle_steps": fix_cycle_steps,
                "syntax_errors_caught": syntax_errors,
                "syntax_fix_steps_avg": syntax_fix_steps_avg,
            },
            "edit_churn": {
                "edited_files_count": len(edits_by_path),
                "total_edits": total_edits,
                "repeat_edited_files": repeat_edited_files,
                "max_edits_single_file": max(edits_by_path.values(), default=0),
                "gross_lines_changed": gross_lines_changed,
                "net_lines_changed": net_lines_changed,
                "churn_ratio": churn_ratio,
            },
            "user_friction": {
                "interjections": interjection_events,
                "system_interjections": system_interjections,
                "rewinds": len(rewinds),
                "rewind_rate": (
                    round(len(rewinds) / len(turn_events), 4) if turn_events else None
                ),
                "model_escalations": model_escalations,
                "cancellations_total": cancellations_total,
                "cancellations_early": cancellations_early,
                "cancellations_late": cancellations_late,
                "thumbs_up": thumbs_up,
                "thumbs_down": thumbs_down,
            },
        },
        "llm_reliability": {
            "finish_reasons": {
                "counts": dict(finish_counts),
                "length_truncations": int(finish_counts.get("length", 0)),
                "by_model": {m: dict(cnt) for m, cnt in sorted(finish_by_model.items())},
            },
            "retries": {
                "total_retry_count": total_retry_count,
                "total_retry_backoff_ms": total_retry_backoff_ms,
                "retried_calls": retried_calls,
                "by_protocol": retries_by_protocol,
                "by_model": retries_by_model,
            },
            "by_protocol": by_protocol_summary,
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
                    "estimated_prompt_tokens",
                    "protocol",
                    "retry_count",
                    "retry_backoff_ms",
                    "finish_reason",
                    "step",
                    "tools",
                    "tool_calls_emitted",
                    "turn_id",
                )
            }
            for ev in llm_events
        ],
    }
    audit_doc["session"]["task_archetype"] = classify_task_archetype(audit_doc)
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
    archetype: str | None = None,
) -> dict[str, Any]:
    """跨会话聚合统计（包含 overall、model/archetype/version/protocol 切片、趋势与 RSI）。"""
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
            doc = build_session_audit(
                store, summary.id, correlate_runtime_log=correlate_runtime_log
            )
        except (SessionError, OSError):
            continue
        if archetype and archetype != "all" and doc["session"].get("task_archetype") != archetype:
            continue
        audits.append(doc)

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
        raw_hs = doc["diagnostics"].get("health_score")
        if isinstance(raw_hs, int | float):
            health_scores.append(int(raw_hs))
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

    # v1.2 跨会话汇总：Archetype / Version / Protocol / Outcome / Context ROI / Discovery / Filter
    arch_acc: dict[str, dict[str, Any]] = {}
    ver_acc: dict[str, dict[str, Any]] = {}
    proto_multi: dict[str, dict[str, Any]] = {}

    oc_turns_edits = 0
    oc_turns_verified = 0
    oc_first_pass_ok = 0
    oc_final_green = 0
    oc_fix_cycles = 0
    oc_gross_lines = 0
    oc_net_lines = 0
    oc_has_net = False
    oc_interjections = 0
    oc_rewinds = 0
    oc_escalations = 0
    oc_cancels = 0
    oc_cancels_early = 0
    oc_cancels_late = 0
    oc_thumbs_up = 0
    oc_thumbs_down = 0

    cx_unexpected_cold = 0
    cx_ttl_cold = 0
    cx_calls_trimmed = 0
    cx_dropped_turns = 0
    cx_shortened_tools = 0
    cx_comp_analyzed = 0
    cx_pre_files = 0
    cx_reread_files = 0
    cx_token_steps = 0
    cx_files_read = 0
    cx_files_used = 0

    ds_search = 0
    ds_empty = 0
    ds_followed = 0
    ds_mcp_call = 0
    ds_def_calls = 0
    ds_def_bypasses = 0
    ds_sym_calls = 0
    ds_raw_explore = 0

    fl_compacted = 0
    fl_recalled = 0
    fl_raw_chars = 0
    fl_comp_chars = 0
    fl_fallback = 0
    fl_fallback_reasons: Counter[str] = Counter()
    fl_unrecalled_suspects = 0

    cal_ratios_all: list[float] = []
    cal_by_model_all: dict[str, list[float]] = {}

    rel_calls = 0
    rel_errors = 0
    rel_retries = 0
    rel_backoff_ms = 0
    rel_retried_calls = 0
    rel_fr_counts: Counter[str] = Counter()
    rel_fr_by_model: dict[str, Counter[str]] = {}

    for doc in audits:
        sess = doc.get("session") or {}
        arch = str(sess.get("task_archetype") or "general")
        ver = str(sess.get("xsgent_version") or "unknown")
        sha = sess.get("harness_git_sha")
        ver_key = f"{ver}@{sha}" if sha else ver
        am = doc["timing"].get("active_ms")
        tok_s = int(doc["tokens_and_cost"]["combined"]["total_tokens"])
        p_tok_s = int(doc["tokens_and_cost"]["main"]["prompt_tokens"])
        c_tok_s = int(doc["tokens_and_cost"]["main"]["cached_tokens"])
        cmd_t_s = int(doc["commands"]["total"])
        cmd_f_s = int(doc["commands"]["failed"]) + int(doc["commands"]["timeout"])
        raw_hs_s = doc["diagnostics"].get("health_score")
        hs_s = int(raw_hs_s) if isinstance(raw_hs_s, int | float) else None

        oc = doc.get("outcome_and_rework") or {}
        evl = oc.get("edit_verify_loop") or {}
        churn = oc.get("edit_churn") or {}
        fr = oc.get("user_friction") or {}
        lr = doc.get("llm_reliability") or {}
        lr_ret = lr.get("retries") or {}
        lr_fr = lr.get("finish_reasons") or {}

        t_edits = int(evl.get("turns_with_edits", 0) or 0)
        t_ver = int(evl.get("turns_with_edits_verified", 0) or 0)
        fp_ok = int(evl.get("first_pass_verify_ok", 0) or 0)
        fg_ok = int(evl.get("final_verify_green_turns", 0) or 0)
        beh_doc = doc.get("model_behavior") or {}
        hard_err = sum(
            int(b.get("hard_errors", 0) or 0) for b in beh_doc.values() if isinstance(b, dict)
        )
        valid_calls = sum(
            int(b.get("valid_tool_calls", 0) or 0) for b in beh_doc.values() if isinstance(b, dict)
        )

        aa = arch_acc.setdefault(
            arch,
            {
                "sessions": 0,
                "active_ms_sum": 0,
                "active_cnt": 0,
                "tokens_sum": 0,
                "turns_edits": 0,
                "turns_verified": 0,
                "first_pass_ok": 0,
                "hard_errors": 0,
                "valid_calls": 0,
                "hs_sum": 0,
                "hs_cnt": 0,
            },
        )
        aa["sessions"] += 1
        if isinstance(am, int | float):
            aa["active_ms_sum"] += int(am)
            aa["active_cnt"] += 1
        aa["tokens_sum"] += tok_s
        aa["turns_edits"] += t_edits
        aa["turns_verified"] += t_ver
        aa["first_pass_ok"] += fp_ok
        aa["hard_errors"] += hard_err
        aa["valid_calls"] += valid_calls
        if hs_s is not None:
            aa["hs_sum"] += hs_s
            aa["hs_cnt"] += 1

        va = ver_acc.setdefault(
            ver_key,
            {
                "xsgent_version": ver,
                "harness_git_sha": sha,
                "sessions": 0,
                "active_ms_sum": 0,
                "active_cnt": 0,
                "tokens_sum": 0,
                "prompt_sum": 0,
                "cached_sum": 0,
                "turns_edits": 0,
                "turns_verified": 0,
                "first_pass_ok": 0,
                "cmd_total": 0,
                "cmd_failed": 0,
                "retry_count": 0,
                "hs_sum": 0,
                "hs_cnt": 0,
            },
        )
        va["sessions"] += 1
        if isinstance(am, int | float):
            va["active_ms_sum"] += int(am)
            va["active_cnt"] += 1
        va["tokens_sum"] += tok_s
        va["prompt_sum"] += p_tok_s
        va["cached_sum"] += c_tok_s
        va["turns_edits"] += t_edits
        va["turns_verified"] += t_ver
        va["first_pass_ok"] += fp_ok
        va["cmd_total"] += cmd_t_s
        va["cmd_failed"] += cmd_f_s
        va["retry_count"] += int(lr_ret.get("total_retry_count", 0) or 0)
        if hs_s is not None:
            va["hs_sum"] += hs_s
            va["hs_cnt"] += 1

        oc_turns_edits += t_edits
        oc_turns_verified += t_ver
        oc_first_pass_ok += fp_ok
        oc_final_green += fg_ok
        oc_fix_cycles += int(evl.get("fix_cycles", 0) or 0)
        oc_gross_lines += int(churn.get("gross_lines_changed", 0) or 0)
        if churn.get("net_lines_changed") is not None:
            oc_has_net = True
            oc_net_lines += int(churn["net_lines_changed"])
        oc_interjections += int(fr.get("interjections", 0) or 0)
        oc_rewinds += int(fr.get("rewinds", 0) or 0)
        oc_escalations += int(fr.get("model_escalations", 0) or 0)
        oc_cancels += int(fr.get("cancellations_total", 0) or 0)
        oc_cancels_early += int(fr.get("cancellations_early", 0) or 0)
        oc_cancels_late += int(fr.get("cancellations_late", 0) or 0)
        oc_thumbs_up += int(fr.get("thumbs_up", 0) or 0)
        oc_thumbs_down += int(fr.get("thumbs_down", 0) or 0)

        ctx_d = doc.get("context_and_cache") or {}
        cx_unexpected_cold += int(ctx_d.get("unexpected_cold_starts_count", 0) or 0)
        cx_ttl_cold += int(ctx_d.get("ttl_cold_starts_count", 0) or 0)
        ct_d = ctx_d.get("context_trimmed") or {}
        cx_calls_trimmed += int(ct_d.get("calls_trimmed", 0) or 0)
        cx_dropped_turns += int(ct_d.get("dropped_turns_total", 0) or 0)
        cx_shortened_tools += int(ct_d.get("shortened_tools_total", 0) or 0)
        pcr = ctx_d.get("post_compaction_reread") or {}
        cx_comp_analyzed += int(pcr.get("compactions_analyzed", 0) or 0)
        cx_pre_files += int(pcr.get("pre_files", 0) or 0)
        cx_reread_files += int(pcr.get("reread_files", 0) or 0)
        cx_token_steps += int((ctx_d.get("residency_cost") or {}).get("total_token_steps", 0) or 0)
        re_d = ctx_d.get("read_efficiency") or {}
        cx_files_read += int(re_d.get("files_read", 0) or 0)
        cx_files_used += int(re_d.get("files_used", 0) or 0)

        df = (doc.get("tools") or {}).get("discovery_funnel") or {}
        ds_search += int(df.get("search_calls", 0) or 0)
        ds_empty += int(df.get("empty_searches", 0) or 0)
        ds_followed += int(df.get("searches_followed_by_call", 0) or 0)
        ds_mcp_call += int(df.get("mcp_call_invocations", 0) or 0)
        ds_def_calls += int(df.get("deferred_builtin_calls", 0) or 0)
        ds_def_bypasses += int(df.get("deferred_builtin_bypasses", 0) or 0)
        sn = (doc.get("tools") or {}).get("symbol_nav") or {}
        ds_sym_calls += int(sn.get("symbol_calls", 0) or 0)
        ds_raw_explore += int(sn.get("raw_explore_calls", 0) or 0)

        cs = (doc.get("commands") or {}).get("compaction_stats") or {}
        fl_compacted += int(cs.get("compacted_count", 0) or 0)
        fl_recalled += int(cs.get("recalled_count", 0) or 0)
        fl_raw_chars += int(cs.get("raw_chars_total", 0) or 0)
        fl_comp_chars += int(cs.get("compacted_chars_total", 0) or 0)
        fl_fallback += int(cs.get("fallback_count", 0) or 0)
        for rk, rv in (cs.get("by_fallback_reason") or {}).items():
            fl_fallback_reasons[str(rk)] += int(rv)
        fl_unrecalled_suspects += int(cs.get("unrecalled_retry_suspects", 0) or 0)

        rel_retries += int(lr_ret.get("total_retry_count", 0) or 0)
        rel_backoff_ms += int(lr_ret.get("total_retry_backoff_ms", 0) or 0)
        rel_retried_calls += int(lr_ret.get("retried_calls", 0) or 0)
        for fk, fv in (lr_fr.get("counts") or {}).items():
            rel_fr_counts[str(fk)] += int(fv)
        for fm, fdict in (lr_fr.get("by_model") or {}).items():
            if isinstance(fdict, dict):
                mc = rel_fr_by_model.setdefault(str(fm), Counter())
                for fk, fv in fdict.items():
                    mc[str(fk)] += int(fv)

        for req in doc.get("requests") or ():
            if not isinstance(req, dict):
                continue
            rel_calls += 1
            if req.get("status") == "error":
                rel_errors += 1
            proto = str(req.get("protocol") or "unknown")
            pm = proto_multi.setdefault(
                proto,
                {
                    "calls": 0,
                    "errors": 0,
                    "retries": 0,
                    "retry_backoff_ms": 0,
                    "ttft_sum": 0,
                    "ttft_cnt": 0,
                    "dur_sum": 0,
                    "dur_cnt": 0,
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "cache_complete": True,
                },
            )
            pm["calls"] += 1
            if req.get("status") == "error":
                pm["errors"] += 1
            pm["retries"] += int(req.get("retry_count", 0) or 0)
            pm["retry_backoff_ms"] += int(req.get("retry_backoff_ms", 0) or 0)
            if isinstance(req.get("ttft_ms"), int | float):
                pm["ttft_sum"] += int(req["ttft_ms"])
                pm["ttft_cnt"] += 1
            if isinstance(req.get("duration_ms"), int | float):
                pm["dur_sum"] += int(req["duration_ms"])
                pm["dur_cnt"] += 1
            u = req.get("usage")
            if isinstance(u, dict) and u.get("prompt_tokens"):
                pm["prompt_tokens"] += int(u.get("prompt_tokens", 0) or 0)
                if u.get("cached_tokens") is None:
                    pm["cache_complete"] = False
                else:
                    pm["cached_tokens"] += int(u.get("cached_tokens", 0) or 0)
                est_t = req.get("estimated_prompt_tokens")
                if isinstance(est_t, int | float) and est_t > 0:
                    ratio = float(est_t) / float(u["prompt_tokens"])
                    cal_ratios_all.append(ratio)
                    cal_by_model_all.setdefault(str(req.get("model") or "unknown"), []).append(
                        ratio
                    )

    by_archetype: dict[str, dict[str, Any]] = {}
    for arch, aa in sorted(arch_acc.items(), key=lambda kv: -kv[1]["sessions"]):
        sc = aa["sessions"]
        by_archetype[arch] = {
            "archetype": arch,
            "sessions": sc,
            "avg_active_ms": (
                round(aa["active_ms_sum"] / aa["active_cnt"]) if aa["active_cnt"] else None
            ),
            "avg_tokens": round(aa["tokens_sum"] / sc) if sc else None,
            "verify_coverage_rate": (
                round(aa["turns_verified"] / aa["turns_edits"], 4) if aa["turns_edits"] else None
            ),
            "first_pass_verify_rate": (
                round(aa["first_pass_ok"] / aa["turns_verified"], 4)
                if aa["turns_verified"]
                else None
            ),
            "hard_error_rate": (
                round(aa["hard_errors"] / aa["valid_calls"], 4) if aa["valid_calls"] else None
            ),
            "health_score_avg": round(aa["hs_sum"] / aa["hs_cnt"], 1) if aa["hs_cnt"] else None,
        }

    by_harness_version: dict[str, dict[str, Any]] = {}
    for vk, va in sorted(ver_acc.items(), key=lambda kv: -kv[1]["sessions"]):
        sc = va["sessions"]
        by_harness_version[vk] = {
            "key": vk,
            "xsgent_version": va["xsgent_version"],
            "harness_git_sha": va["harness_git_sha"],
            "sessions": sc,
            "avg_active_ms": (
                round(va["active_ms_sum"] / va["active_cnt"]) if va["active_cnt"] else None
            ),
            "avg_tokens": round(va["tokens_sum"] / sc) if sc else None,
            "cache_hit_rate": (
                round(va["cached_sum"] / va["prompt_sum"], 4) if va["prompt_sum"] else None
            ),
            "verify_coverage_rate": (
                round(va["turns_verified"] / va["turns_edits"], 4) if va["turns_edits"] else None
            ),
            "first_pass_verify_rate": (
                round(va["first_pass_ok"] / va["turns_verified"], 4)
                if va["turns_verified"]
                else None
            ),
            "cmd_fail_rate": (
                round(va["cmd_failed"] / va["cmd_total"], 4) if va["cmd_total"] else 0.0
            ),
            "retry_count": va["retry_count"],
            "health_score_avg": round(va["hs_sum"] / va["hs_cnt"], 1) if va["hs_cnt"] else None,
        }

    by_protocol_multi: dict[str, dict[str, Any]] = {}
    for proto, pm in sorted(proto_multi.items()):
        by_protocol_multi[proto] = {
            "protocol": proto,
            "calls": pm["calls"],
            "errors": pm["errors"],
            "retries": pm["retries"],
            "retry_backoff_ms": pm["retry_backoff_ms"],
            "avg_ttft_ms": round(pm["ttft_sum"] / pm["ttft_cnt"]) if pm["ttft_cnt"] else None,
            "avg_duration_ms": round(pm["dur_sum"] / pm["dur_cnt"]) if pm["dur_cnt"] else None,
            "cache_hit_rate": (
                round(pm["cached_tokens"] / pm["prompt_tokens"], 4)
                if pm["prompt_tokens"] and pm["cache_complete"]
                else None
            ),
        }

    fl_saved = max(0, fl_raw_chars - fl_comp_chars)
    cx_wasted = max(0, cx_files_read - cx_files_used)

    return {
        "schema_version": "1.2",
        "scope": {
            "since_days": since_days,
            "cwd": cwd_key,
            "archetype": archetype,
            "session_count": len(audits),
        },
        "overall": overall,
        "by_archetype": by_archetype,
        "by_harness_version": by_harness_version,
        "by_protocol": by_protocol_multi,
        "outcome_summary": {
            "turns_with_edits": oc_turns_edits,
            "turns_with_edits_verified": oc_turns_verified,
            "verify_coverage_rate": (
                round(oc_turns_verified / oc_turns_edits, 4) if oc_turns_edits else None
            ),
            "first_pass_verify_ok": oc_first_pass_ok,
            "first_pass_verify_rate": (
                round(oc_first_pass_ok / oc_turns_verified, 4) if oc_turns_verified else None
            ),
            "final_verify_green_turns": oc_final_green,
            "final_verify_green_rate": (
                round(oc_final_green / oc_turns_verified, 4) if oc_turns_verified else None
            ),
            "fix_cycles": oc_fix_cycles,
            "gross_lines_changed": oc_gross_lines,
            "net_lines_changed": oc_net_lines if oc_has_net else None,
            "churn_ratio": (
                round(oc_gross_lines / oc_net_lines, 2)
                if oc_has_net and oc_net_lines > 0
                else None
            ),
            "interjections": oc_interjections,
            "rewinds": oc_rewinds,
            "model_escalations": oc_escalations,
            "cancellations_total": oc_cancels,
            "cancellations_early": oc_cancels_early,
            "cancellations_late": oc_cancels_late,
            "thumbs_up": oc_thumbs_up,
            "thumbs_down": oc_thumbs_down,
        },
        "context_roi_summary": {
            "unexpected_cold_starts": cx_unexpected_cold,
            "ttl_cold_starts": cx_ttl_cold,
            "calls_trimmed": cx_calls_trimmed,
            "dropped_turns_total": cx_dropped_turns,
            "shortened_tools_total": cx_shortened_tools,
            "compactions_analyzed": cx_comp_analyzed,
            "pre_files": cx_pre_files,
            "reread_files": cx_reread_files,
            "post_compaction_reread_rate": (
                round(cx_reread_files / cx_pre_files, 4) if cx_pre_files else None
            ),
            "total_token_steps": cx_token_steps,
            "files_read": cx_files_read,
            "files_used": cx_files_used,
            "wasted_read_rate": (
                round(cx_wasted / cx_files_read, 4) if cx_files_read else None
            ),
        },
        "discovery_summary": {
            "search_calls": ds_search,
            "empty_searches": ds_empty,
            "empty_search_rate": round(ds_empty / ds_search, 4) if ds_search else None,
            "searches_followed_by_call": ds_followed,
            "search_to_call_rate": round(ds_followed / ds_search, 4) if ds_search else None,
            "mcp_call_invocations": ds_mcp_call,
            "deferred_builtin_calls": ds_def_calls,
            "deferred_builtin_bypasses": ds_def_bypasses,
            "symbol_calls": ds_sym_calls,
            "raw_explore_calls": ds_raw_explore,
            "symbol_adoption_rate": (
                round(ds_sym_calls / (ds_sym_calls + ds_raw_explore), 4)
                if (ds_sym_calls + ds_raw_explore) > 0
                else None
            ),
        },
        "filter_roi_summary": {
            "compacted_count": fl_compacted,
            "recalled_count": fl_recalled,
            "spill_recall_rate": (
                round(fl_recalled / fl_compacted, 4) if fl_compacted else 0.0
            ),
            "raw_chars_total": fl_raw_chars,
            "compacted_chars_total": fl_comp_chars,
            "saved_chars_total": fl_saved,
            "est_saved_tokens": fl_saved // 3,
            "compression_ratio": (
                round(fl_comp_chars / fl_raw_chars, 4) if fl_raw_chars > 0 else None
            ),
            "fallback_count": fl_fallback,
            "by_fallback_reason": dict(fl_fallback_reasons),
            "unrecalled_retry_suspects": fl_unrecalled_suspects,
        },
        "estimator_calibration": {
            **_calibration_stats(cal_ratios_all),
            "by_model": {m: _calibration_stats(rs) for m, rs in sorted(cal_by_model_all.items())},
        },
        "llm_reliability_summary": {
            "total_calls": rel_calls,
            "total_errors": rel_errors,
            "total_retry_count": rel_retries,
            "total_retry_backoff_ms": rel_backoff_ms,
            "retried_calls": rel_retried_calls,
            "finish_reasons": {
                "counts": dict(rel_fr_counts),
                "length_truncations": int(rel_fr_counts.get("length", 0)),
                "by_model": {m: dict(c) for m, c in sorted(rel_fr_by_model.items())},
            },
        },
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
                "task_archetype": d["session"].get("task_archetype", "general"),
                "xsgent_version": d["session"].get("xsgent_version", "unknown"),
                "harness_git_sha": d["session"].get("harness_git_sha"),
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
