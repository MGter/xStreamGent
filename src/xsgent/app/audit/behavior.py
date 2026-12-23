"""按模型关联决策请求与工具执行。每个会话独立匹配，跨会话只累计计数。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import Any

from xsgent.agent.session import SessionError
from xsgent.agent.telemetry import normalize_command_prefix

Record = dict[str, Any]


def link_tools(events: list[Record]) -> list[Record]:
    """旧日志按回合和步骤匹配，新增的调用 ID 可进一步核对同一步的调用。"""
    requests: list[Record] = []
    steps: dict[tuple[str, int], Record] = {}
    model = None
    for ev in events:
        kind = ev.get("type")
        if kind == "session/model":
            model = ev.get("model")
        step = ev.get("step")
        key = (str(ev.get("turn_id") or ""), step) if isinstance(step, int) else None
        if kind == "llm/call" and ev.get("purpose", "main") == "main":
            if key is not None:
                steps.pop(key, None)
            if ev.get("status", "ok") != "ok":
                continue
            ev["model"] = ev.get("model") or model or "unknown"
            ev["tools"] = []
            requests.append(ev)
            if key is not None:
                steps[key] = ev
        elif kind == "tool/executed" and key is not None and key in steps:
            req = steps[key]
            ids = req.get("tool_call_ids")
            if isinstance(ids, list) and ev.get("call_id") not in ids:
                continue
            ev["model"] = req["model"]
            tool = {
                k: ev.get(k)
                for k in ("call_id", "tool", "status", "batch_id", "parallel_batch_size", "exec_ms")
            }
            if ev.get("tool") == "run_command" and isinstance(ev.get("cmd"), dict):
                cmd = ev["cmd"]
                prefix = normalize_command_prefix(
                    cmd.get("command_prefix"), str(cmd.get("command_preview") or "")
                )
                if prefix:
                    tool["command_prefix"] = prefix
            req["tools"].append(tool)
    return requests


def collect_behavior(
    session_id: str, events: list[Record], read_child: Callable[[str], list[Record]]
) -> Record:
    """遍历同一委派树，子模型执行的命令只归给子模型。"""
    result: Record = {}
    pending = [(session_id, events)]
    seen = {session_id}
    while pending:
        sid, log = pending.pop()
        child = any(e.get("type") == "meta" and e.get("parent_id") for e in log)
        for req in link_tools(log):
            row = result.setdefault(
                req["model"],
                {
                    "requests": 0,
                    "child_requests": 0,
                    "tool_requests": 0,
                    "subagent_requests": 0,
                    "subagent_calls": 0,
                    "multi_requests": 0,
                    "parallel_requests": 0,
                    "parallel_batches": 0,
                    "parallel_subagent_requests": 0,
                    "tools": {},
                    "commands": {},
                    "parallel_commands": {},
                },
            )
            tools = req["tools"]
            names = req.get("tool_calls_emitted") or [t["tool"] for t in tools]
            row["requests"] += 1
            row["child_requests"] += int(child)
            row["tool_requests"] += int(bool(names))
            row["subagent_requests"] += int("subagent" in names)
            row["subagent_calls"] += names.count("subagent")
            row["multi_requests"] += int(len(names) > 1)
            # 只计有多个执行记录的并行批次，拒绝、拦截和去重不计为执行。
            ran = [t for t in tools if t["status"] in ("ok", "failed", "timeout")]
            batches = Counter(
                t["batch_id"] for t in ran if t["batch_id"] and (t["parallel_batch_size"] or 0) > 1
            )
            parallel = {b for b, n in batches.items() if n > 1}
            row["parallel_requests"] += int(bool(parallel))
            row["parallel_batches"] += len(parallel)
            delegates = Counter(
                t["batch_id"] for t in ran if t["tool"] == "subagent" and t["batch_id"] in parallel
            )
            row["parallel_subagent_requests"] += int(any(n > 1 for n in delegates.values()))
            for t in ran:
                name = t["tool"] or "unknown"
                row["tools"][name] = row["tools"].get(name, 0) + 1
                prefix = t.get("command_prefix")
                if prefix:
                    row["commands"][prefix] = row["commands"].get(prefix, 0) + 1
                    if t["batch_id"] in parallel:
                        counts = row["parallel_commands"]
                        counts[prefix] = counts.get(prefix, 0) + 1
        for ev in log:
            cid = ev.get("child_id")
            if (
                ev.get("type") not in ("subagent/started", "subagent/completed")
                or not isinstance(cid, str)
                or cid in seen
            ):
                continue
            try:
                nested = read_child(cid)
            except SessionError:
                continue
            if any(e.get("type") == "meta" and e.get("parent_id") == sid for e in nested):
                seen.add(cid)
                pending.append((cid, nested))
    return result


def merge_behavior(target: Record, source: Record) -> None:
    for model, row in source.items():
        dest = target.setdefault(model, {})
        for key, value in row.items():
            if isinstance(value, dict):
                counts = dest.setdefault(key, {})
                for name, n in value.items():
                    counts[name] = counts.get(name, 0) + n
            else:
                dest[key] = dest.get(key, 0) + value


def behavior_lines(models: Record) -> list[str]:
    if not models:
        return []
    lines = ["模型行为（含子代理，比例按发起工具调用的请求计算）"]
    for model, row in models.items():
        n = row["tool_requests"]

        def ratio(key: str, row: Record = row, n: int = n) -> str:
            return f"{row[key]}/{n} ({row[key] / n:.1%})" if n else "—"

        lines.append(
            f"{model} · 决策 {row['requests']} 次（子代理 {row['child_requests']}）"
            f"· 工具请求 {n} 次"
        )
        lines.append(
            f"  委派 {ratio('subagent_requests')}，共 {row['subagent_calls']} 次 · "
            f"同批多子代理 {row['parallel_subagent_requests']} 次"
        )
        lines.append(
            f"  单次多工具 {ratio('multi_requests')} · "
            f"并行调度 {ratio('parallel_requests')}，共 {row['parallel_batches']} 批"
        )
        for key, label in [
            ("tools", "工具"),
            ("commands", "命令"),
            ("parallel_commands", "并行命令"),
        ]:
            top = Counter(row[key]).most_common(8)
            if top:
                lines.append("  " + label + "  " + " · ".join(f"{k} ×{v}" for k, v in top))
    return lines
