"""会话事件读取、规范化、旧日志兼容、路径提取与子代理/蜂群数据加载。"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionError, SessionStore
from xsgent.agent.telemetry import (
    classify_tool_error_text,
    extract_command_prefix,
    extract_exit_code,
)
from xsgent.config import xsgent_home
from xsgent.status import is_verify_command

RE_RUNTIME_TURN = re.compile(r"回合(?:结束|失败|取消)\s+session=(\S+)\s+耗时([\d.]+)s")
RE_RUNTIME_LLM = re.compile(r"模型回复\s+session=(\S+).*?耗时([\d.]+)s")
RE_RUNTIME_TOOL = re.compile(r"工具结束\s+session=(\S+)\s+(\S+)\s+耗时([\d.]+)s")

EDIT_TOOLS = frozenset({"write_file", "edit_file", "multi_edit"})
READ_TOOLS = frozenset({"read_file", "read_symbol"})
SYMBOL_NAV_TOOLS = frozenset(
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
RAW_EXPLORE_TOOLS = frozenset({"read_file", "grep", "glob"})
BUILD_TEST_PREFIXES = frozenset(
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
SSH_BYPASS_RE = re.compile(
    r'(?:^|[;&|]\s*|\$\(\s*)(?:timeout\s+\S+\s+)?(?:ssh\s+-o\s|ssh\s+[A-Za-z0-9_.-]+@|SSH="ssh\s)',
    re.IGNORECASE,
)
INTERJECTION_PREFIX = "[用户在你工作时补充]"
TTL_EXPIRY_GAP_MS = 300_000


def is_system_interjection_text(text: str) -> bool:
    return (
        text.startswith("[系统权限变更]")
        or text.startswith("我已把本会话权限切换为 ")
        or "[系统权限变更]" in text
    )


def norm_rel_path(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    p = raw.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p or None


def extract_args_paths(args: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key in ("path", "file_path", "target"):
        norm = norm_rel_path(args.get(key))
        if norm and norm not in out:
            out.append(norm)
    paths = args.get("paths")
    if isinstance(paths, list):
        for item in paths:
            norm = norm_rel_path(item)
            if norm and norm not in out:
                out.append(norm)
    return out[:20]


def extract_call_args_map(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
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


def event_paths(
    ev: dict[str, Any], call_args_by_id: dict[str, dict[str, Any]]
) -> list[str]:
    raw_targets = ev.get("target_paths")
    if isinstance(raw_targets, list) and raw_targets:
        out: list[str] = []
        for item in raw_targets:
            norm = norm_rel_path(item)
            if norm and norm not in out:
                out.append(norm)
        if out:
            return out[:20]
    cid = str(ev.get("call_id") or "")
    if cid and cid in call_args_by_id:
        return extract_args_paths(call_args_by_id[cid]["args"])
    return []


def is_deferred_builtin_bypass(prefix: str, preview: str) -> bool:
    p = (prefix or "").strip().lower()
    s = (preview or "").strip()
    if p in ("ssh", "-o", "batchmode=yes") and not s.startswith(
        ("cat ", "ls ", "grep ", "echo ", "test ")
    ):
        return True
    if SSH_BYPASS_RE.search(s) and not s.startswith(("cat ~/.ssh", "ls ~/.ssh", "grep ")):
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


TASK_ARCHETYPES = (
    "general", "qa_research", "media_analysis", "remote_ops", "build_debug",
    "multi_file_refactor", "single_file_edit", "swarm_orchestration", "unknown",
)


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
            and row.get("tool") in (*READ_TOOLS, *SYMBOL_NAV_TOOLS, "grep", "glob", "list_dir")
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
        pref in BUILD_TEST_PREFIXES
        or any(pref.startswith(f"{bp} ") for bp in BUILD_TEST_PREFIXES)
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


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """流式解析 JSONL；读取中断向调用方报告，不把部分数据冒充完整。"""
    if not path.is_file():
        return
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and "type" in obj:
                yield obj


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        return list(iter_jsonl(path))
    except OSError:
        return []


def parse_iso(ts: object) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def window_events(
    events: list[dict[str, Any]], window: tuple[float, float] | None
) -> list[dict[str, Any]]:
    """按事件时间截取 [start, end)，保留会话身份，无法定位时间的事件不计入限时统计。"""
    if window is None:
        return events
    start, end = window
    return [
        ev
        for ev in events
        if ev.get("type") == "meta"
        or ((at := parse_iso(ev.get("at"))) is not None and start <= at.timestamp() < end)
    ]


def correlate_runtime_log(session_id: str, log_dir: Path | None = None) -> dict[str, Any]:
    """按 session=<id> 扫描 ``~/.xsgent/logs/xsgent.log*``，回补尚未轮转掉的耗时。"""
    base = log_dir if log_dir is not None else xsgent_home() / "logs"
    result: dict[str, Any] = {"source": "xsgent.log", "turns_ms": [], "llm_ms": [], "tools_ms": {}}
    if not base.is_dir():
        return result
    needle = f"session={session_id}"
    for path in sorted(base.glob("xsgent.log*")):
        pending: dict[str, Any] = {"turns_ms": [], "llm_ms": [], "tools_ms": {}}
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if needle not in line:
                        continue
                    m_turn = RE_RUNTIME_TURN.search(line)
                    if m_turn and m_turn.group(1) == session_id:
                        pending["turns_ms"].append(round(float(m_turn.group(2)) * 1000))
                        continue
                    m_llm = RE_RUNTIME_LLM.search(line)
                    if m_llm and m_llm.group(1) == session_id:
                        pending["llm_ms"].append(round(float(m_llm.group(2)) * 1000))
                        continue
                    m_tool = RE_RUNTIME_TOOL.search(line)
                    if m_tool and m_tool.group(1) == session_id:
                        pending["tools_ms"].setdefault(m_tool.group(2), []).append(
                            round(float(m_tool.group(3)) * 1000)
                        )
        except OSError:
            continue
        for key in ("turns_ms", "llm_ms"):
            result[key].extend(pending[key])
        for tool, values in pending["tools_ms"].items():
            result["tools_ms"].setdefault(tool, []).extend(values)
    return result


def mcp_server_from_tool(tool_name: str) -> str | None:
    if tool_name.startswith("mcp__"):
        parts = tool_name[5:].split("__", 1)
        if parts[0]:
            return parts[0]
    return None


def build_legacy_tool_records(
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
                "source": f"mcp:{s}" if (s := mcp_server_from_tool(name)) else "builtin",
                "activity": "mcp" if mcp_server_from_tool(name) else "other",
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


def load_swarm_board_data(
    store: SessionStore, session_id: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """读取蜂群任务板统计与任务明细（供 ``subagents.swarm`` 与 ``tasks`` 复用）。"""
    swarm_dir = store.path_for(session_id).with_suffix("") / "swarm"
    if not swarm_dir.is_dir():
        return None, []
    files = sorted(swarm_dir.glob("*.jsonl"))
    if not files:
        return None, []
    tasks: dict[str, dict[str, Any]] = {}
    task_approvals: Counter[str] = Counter()
    task_rejections: Counter[str] = Counter()
    posts = 0
    approvals = 0
    rejections = 0
    for f in files:
        for ev in read_jsonl(f):
            if ev.get("type") == "post":
                posts += 1
            elif ev.get("type") == "task" and isinstance(ev.get("task"), dict):
                t = dict(ev["task"])
                tid = t.get("id")
                if isinstance(tid, str):
                    if ev.get("at") and not t.get("board_event_at"):
                        t["board_event_at"] = ev["at"]
                    tasks[tid] = t
                    if ev.get("action") == "approve":
                        task_approvals[tid] += 1
                    elif ev.get("action") == "reject":
                        task_rejections[tid] += 1
                if ev.get("action") == "approve":
                    approvals += 1
                elif ev.get("action") == "reject":
                    rejections += 1
    by_status = Counter(str(t.get("status") or "unknown") for t in tasks.values())
    stats = {
        "files": [f.name for f in files],
        "tasks_total": len(tasks),
        "by_status": dict(by_status),
        "total_attempts": sum(int(t.get("attempt", 0) or 0) for t in tasks.values()),
        "review_approvals": approvals,
        "review_rejections": rejections,
        "posts": posts,
    }
    task_list: list[dict[str, Any]] = []
    for tid, t in tasks.items():
        task_list.append(
            {
                **t,
                "review_approvals": int(task_approvals.get(tid, 0)),
                "review_rejections": int(task_rejections.get(tid, 0)),
            }
        )
    return stats, task_list


def load_swarm_board_stats(store: SessionStore, session_id: str) -> dict[str, Any] | None:
    stats, _ = load_swarm_board_data(store, session_id)
    return stats


def collect_branch_metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    """统计统一分支引擎与 SignalRouter 的协作指标（§6.4 #3）。"""
    signals_emitted = 0
    router_calls = 0
    router_tokens_from_llm = 0
    router_tokens_from_decisions = 0
    has_router_llm_events = False
    router_latencies: list[int] = []
    signals_delivered = 0
    signals_injected = 0
    branches_marked_stale = 0
    pruned_branch_ids: set[str] = set()
    pruned_extra = 0
    review_approvals = 0
    review_rejections = 0

    for ev in events:
        et = ev.get("type")
        if et == "branch/signal":
            signals_emitted += 1
        elif et == "branch/injected":
            signals_injected += 1
        elif et == "branch/routed":
            mode = str(ev.get("mode") or "")
            delivered = ev.get("delivered")
            if isinstance(delivered, list):
                signals_delivered += len(delivered)
            if mode not in ("short_circuit", "budget_exceeded"):
                router_calls += 1
                lat = ev.get("latency_ms")
                if isinstance(lat, int | float) and lat >= 0:
                    router_latencies.append(int(lat))
            tok = ev.get("tokens")
            if isinstance(tok, int | float) and tok > 0:
                router_tokens_from_decisions += int(tok)
        elif et == "router/failed":
            router_calls += 1
            lat = ev.get("latency_ms")
            if isinstance(lat, int | float) and lat >= 0:
                router_latencies.append(int(lat))
            tok = ev.get("tokens")
            if isinstance(tok, int | float) and tok > 0:
                router_tokens_from_decisions += int(tok)
        elif et == "llm/call" and ev.get("purpose") == "branch_router":
            has_router_llm_events = True
            raw_usage = ev.get("usage")
            if isinstance(raw_usage, dict):
                tot = raw_usage.get("total_tokens")
                if isinstance(tot, int | float) and tot > 0:
                    router_tokens_from_llm += int(tot)
        elif et == "branch/stale":
            action = str(ev.get("action") or "mark_stale")
            bid = ev.get("branch_id")
            if action == "auto_stop":
                if isinstance(bid, str) and bid:
                    pruned_branch_ids.add(bid)
                else:
                    pruned_extra += 1
            else:
                branches_marked_stale += 1
        elif et == "branch/stopped" and (ev.get("status") or ev.get("state")) == "pruned":
            bid = ev.get("branch_id")
            if isinstance(bid, str) and bid:
                pruned_branch_ids.add(bid)
            else:
                pruned_extra += 1
        elif et == "branch/reviewed":
            if ev.get("approve") is True and not ev.get("invalid"):
                review_approvals += 1
            else:
                review_rejections += 1

    router_tokens = (
        router_tokens_from_llm if has_router_llm_events else router_tokens_from_decisions
    )
    return {
        "signals_emitted": signals_emitted,
        "router_calls": router_calls,
        "router_tokens": router_tokens,
        "router_avg_latency_ms": (
            round(sum(router_latencies) / len(router_latencies))
            if router_latencies
            else None
        ),
        "signals_delivered": signals_delivered,
        "signals_injected": signals_injected,
        "branches_marked_stale": branches_marked_stale,
        "branches_pruned": len(pruned_branch_ids) + pruned_extra,
        "review_approvals": review_approvals,
        "review_rejections": review_rejections,
    }


def collect_children(
    store: SessionStore, events: list[dict[str, Any]], *, window: tuple[float, float] | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    started: dict[str, dict[str, Any]] = {}
    completed: dict[str, dict[str, Any]] = {}
    completed_idx: dict[str, int] = {}
    applied_by_wt: dict[str, dict[str, Any]] = {}
    branch_to_child: dict[str, str] = {}
    branch_meta: dict[str, dict[str, Any]] = {}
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
        if et == "branch/spawned":
            bid = ev.get("branch_id")
            cid_raw = ev.get("child_id")
            cid = cid_raw if isinstance(cid_raw, str) and cid_raw else (
                bid if isinstance(bid, str) and bid else None
            )
            if cid is None:
                continue
            if isinstance(bid, str) and bid:
                branch_to_child[bid] = cid
            started[cid] = ev
            bm = branch_meta.setdefault(
                cid,
                {
                    "branch_id": bid if isinstance(bid, str) else cid,
                    "stale": False,
                    "stale_reason": "",
                    "signals_emitted": 0,
                    "signals_received": 0,
                    "context_mode": ev.get("context_mode"),
                },
            )
            if ev.get("context_mode"):
                bm["context_mode"] = ev.get("context_mode")
            continue
        if et in ("branch/completed", "branch/stopped", "branch/blocked"):
            bid = ev.get("branch_id")
            cid_raw = ev.get("child_id")
            cid = (
                cid_raw
                if isinstance(cid_raw, str) and cid_raw
                else (branch_to_child.get(bid, bid) if isinstance(bid, str) and bid else None)
            )
            if cid is None:
                continue
            prev_dn = completed.get(cid, {})
            if et == "branch/completed":
                completed[cid] = ev
                completed_idx[cid] = idx
            elif et == "branch/stopped":
                merged_dn = {
                    **prev_dn,
                    **ev,
                    "status": str(ev.get("status") or ev.get("state") or "cancelled"),
                }
                completed[cid] = merged_dn
                completed_idx[cid] = idx
            elif et == "branch/blocked":
                merged_dn = {**prev_dn, **ev, "status": "blocked"}
                completed[cid] = merged_dn
                completed_idx[cid] = idx
            continue
        if et == "branch/stale":
            bid = ev.get("branch_id")
            if isinstance(bid, str) and bid:
                cid = branch_to_child.get(bid, bid)
                bm = branch_meta.setdefault(
                    cid,
                    {
                        "branch_id": bid,
                        "stale": False,
                        "stale_reason": "",
                        "signals_emitted": 0,
                        "signals_received": 0,
                        "context_mode": None,
                    },
                )
                bm["stale"] = True
                bm["stale_reason"] = str(ev.get("reason") or bm["stale_reason"])
            continue
        if et == "branch/signal":
            src = ev.get("source_branch")
            if isinstance(src, str) and src and src != "trunk":
                cid = branch_to_child.get(src, src)
                if cid in started or cid in branch_meta:
                    bm = branch_meta.setdefault(
                        cid,
                        {
                            "branch_id": src,
                            "stale": False,
                            "stale_reason": "",
                            "signals_emitted": 0,
                            "signals_received": 0,
                            "context_mode": None,
                        },
                    )
                    bm["signals_emitted"] += 1
            continue
        if et == "branch/injected":
            bid = ev.get("branch_id")
            if isinstance(bid, str) and bid and bid != "trunk":
                cid = branch_to_child.get(bid, bid)
                bm = branch_meta.setdefault(
                    cid,
                    {
                        "branch_id": bid,
                        "stale": False,
                        "stale_reason": "",
                        "signals_emitted": 0,
                        "signals_received": 0,
                        "context_mode": None,
                    },
                )
                bm["signals_received"] += 1
            continue
        cid = ev.get("child_id")
        if not isinstance(cid, str):
            continue
        if et == "subagent/started":
            started[cid] = ev
        elif et == "subagent/completed":
            completed[cid] = ev
            completed_idx[cid] = idx
        elif et == "branch/completed":
            prev = completed.get(cid)
            if prev is None:
                completed[cid] = ev
                completed_idx[cid] = idx
            else:
                merged = dict(prev)
                for key in ("partial_result_preserved", "worktree_id", "worktree_state", "status"):
                    if ev.get(key) is not None and merged.get(key) is None:
                        merged[key] = ev[key]
                completed[cid] = merged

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
        bm = branch_meta.get(cid)
        wt_id = (
            wt_info.get("id")
            if isinstance(wt_info, dict)
            else (dn.get("worktree_id") or st.get("worktree_id"))
        )
        applied = applied_by_wt.get(wt_id) if isinstance(wt_id, str) else None
        wt_merged = bool(
            (wt_info and wt_info.get("merged")) or (applied and applied["merged"])
        )
        node = {
            "child_id": cid,
            "branch_id": bm["branch_id"] if bm else (dn.get("branch_id") or st.get("branch_id")),
            "label": dn.get("label") or st.get("label") or (bm["branch_id"] if bm else cid),
            "description": dn.get("description") or st.get("description") or "",
            "kind": dn.get("kind") or st.get("kind") or ("branch" if bm else "subagent"),
            "role": role,
            "model": dn.get("model") or st.get("model"),
            "reasoning_effort": dn.get("reasoning_effort") or st.get("reasoning_effort"),
            "isolation": isolation,
            "context_mode": bm["context_mode"] if bm else st.get("context_mode"),
            "stale": bool(bm["stale"]) if bm else False,
            "stale_reason": bm["stale_reason"] if bm else "",
            "signals_emitted": int(bm["signals_emitted"]) if bm else 0,
            "signals_received": int(bm["signals_received"]) if bm else 0,
            "status": status,
            "failure_code": dn.get("failure_code"),
            "partial_result_preserved": dn.get("partial_result_preserved"),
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
            "turn_id": st.get("turn_id") or dn.get("turn_id"),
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

    child_read_sets: dict[str, set[str]] = {}
    for node in tree:
        cid = node["child_id"]
        try:
            if not store.exists(cid):
                continue
        except (SessionError, OSError):
            continue
        cevents = window_events(store.read_events(cid), window)
        if not cevents:
            continue
        c_args_map = extract_call_args_map(cevents)
        reads: set[str] = set()
        for cev in cevents:
            if cev.get("type") == "tool/executed" and cev.get("tool") in READ_TOOLS:
                reads.update(event_paths(cev, c_args_map))
        if not reads:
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
                    if fn.get("name") in READ_TOOLS:
                        info = c_args_map.get(str(call.get("id") or ""))
                        if info:
                            reads.update(extract_args_paths(info["args"]))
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
        p_args_map = extract_call_args_map(events)
        p_has_tool_exec = any(e.get("type") == "tool/executed" for e in events)
        for idx, ev in enumerate(events):
            if p_has_tool_exec:
                if ev.get("type") == "tool/executed" and ev.get("tool") in READ_TOOLS:
                    for p in event_paths(ev, p_args_map):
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
                    if fn.get("name") in READ_TOOLS:
                        info = p_args_map.get(str(call.get("id") or ""))
                        if info:
                            for p in extract_args_paths(info["args"]):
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
        "branch_metrics": collect_branch_metrics(events),
    }
