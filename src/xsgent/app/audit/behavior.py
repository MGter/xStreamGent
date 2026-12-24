"""按模型关联决策请求与工具执行。每个会话独立匹配，跨会话只累计计数。"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from typing import Any

from xsgent.agent.session import SessionError
from xsgent.agent.telemetry import normalize_command_prefix

Record = dict[str, Any]

_META_ONLY_TOOLS = frozenset(
    {"todo_write", "mcp_search_tools", "task_list", "task_get", "board_read"}
)
_MAX_MERGE_KEYS = frozenset({"final_chars_max", "ttft_max_ms"})


def _empty_effort_row() -> Record:
    return {
        "requests": 0,
        "tool_requests": 0,
        "emitted_tools": 0,
        "executed_tools": 0,
        "multi_requests": 0,
        "parallel_requests": 0,
        "todo_only_requests": 0,
        "llm_ms": 0,
        "llm_ms_calls": 0,
        "reasoning_ms": 0,
        "reasoning_ms_calls": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
    }


def _empty_row() -> Record:
    return {
        "requests": 0,
        "child_requests": 0,
        "tool_requests": 0,
        "subagent_requests": 0,
        "subagent_calls": 0,
        "multi_requests": 0,
        "parallel_requests": 0,
        "parallel_batches": 0,
        "parallel_subagent_requests": 0,
        # 单位产出与耗时（全部为可加总计数，跨会话合并无误差）
        "emitted_tools": 0,
        "executed_tools": 0,
        "llm_ms": 0,
        "llm_ms_calls": 0,
        "ttft_ms": 0,
        "ttft_calls": 0,
        "ttft_max_ms": 0,
        "generation_ms": 0,
        "generation_calls": 0,
        "generation_tokens": 0,
        # 思考预算与 Token
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "reasoning_ms": 0,
        "reasoning_ms_calls": 0,
        # 空转、重复与纠错
        "todo_only_requests": 0,
        "todo_only_llm_ms": 0,
        "meta_only_requests": 0,
        "todo_split_requests": 0,
        "dup_tool_calls": 0,
        "tool_errors": 0,
        "failed_steps": 0,
        "retry_same_tool_steps": 0,
        # 取证密度与阅读克制度
        "read_calls": 0,
        "read_ranged_calls": 0,
        "cmd_count": 0,
        "cmd_chars_sum": 0,
        "cmd_multiline": 0,
        "cmd_pipe": 0,
        "cmd_loop": 0,
        "cmd_python": 0,
        "tool_output_chars": 0,
        "tool_output_count": 0,
        # 过程播报与最终答复收敛度
        "narration_requests": 0,
        "final_requests": 0,
        "final_chars": 0,
        "final_chars_max": 0,
        # 分布与推理档位分桶
        "tools": {},
        "commands": {},
        "parallel_commands": {},
        "by_effort": {},
    }


def _effort_label(raw: Any) -> str:
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    return "default"


def _inspect_assistant_messages(events: list[Record]) -> dict[str, list[Record]]:
    """按回合顺序收集助手消息特征，用于与同回合 main llm/call 顺序对齐。"""
    by_turn: dict[str, list[Record]] = {}
    cur_turn = ""
    for ev in events:
        kind = ev.get("type")
        if kind == "turn/started":
            cur_turn = str(ev.get("turn_id") or "")
        elif kind == "message":
            msg = ev.get("message")
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            tid = str(ev.get("turn_id") or cur_turn)
            raw_tcs = msg.get("tool_calls")
            tcs = raw_tcs if isinstance(raw_tcs, list) else []
            content = msg.get("content")
            text = content.strip() if isinstance(content, str) else ""
            entry: Record = {
                "has_tools": bool(tcs),
                "has_text": bool(text),
                "text_len": len(text),
                "read_calls": 0,
                "read_ranged_calls": 0,
                "cmd_count": 0,
                "cmd_chars_sum": 0,
                "cmd_multiline": 0,
                "cmd_pipe": 0,
                "cmd_loop": 0,
                "cmd_python": 0,
                "tool_sigs": [],
            }
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    continue
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {})
                entry["tool_sigs"].append((name, args_str))
                try:
                    parsed = json.loads(args_str) if isinstance(raw_args, str) else (raw_args or {})
                except (ValueError, TypeError):
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}
                if name == "read_file":
                    entry["read_calls"] += 1
                    if any(
                        parsed.get(k) not in (None, "", 0, False)
                        for k in ("offset", "limit", "start_line", "end_line")
                    ):
                        entry["read_ranged_calls"] += 1
                elif name in ("run_command", "ssh_exec"):
                    cmd = str(parsed.get("command") or parsed.get("cmd") or "")
                    entry["cmd_count"] += 1
                    entry["cmd_chars_sum"] += len(cmd)
                    if "\n" in cmd.strip():
                        entry["cmd_multiline"] += 1
                    if "|" in cmd:
                        entry["cmd_pipe"] += 1
                    if "for " in cmd or "while " in cmd:
                        entry["cmd_loop"] += 1
                    if "python" in cmd:
                        entry["cmd_python"] += 1
            by_turn.setdefault(tid, []).append(entry)
    return by_turn


def _has_todo_splitting_batch(tool_names: list[str]) -> bool:
    """判断 todo_write 是否夹在其他工具中间（导致本可连续的只读批被拆断）。"""
    if len(tool_names) < 3 or "todo_write" not in tool_names:
        return False
    first_todo = tool_names.index("todo_write")
    last_todo = len(tool_names) - 1 - tool_names[::-1].index("todo_write")
    return first_todo > 0 and last_todo < len(tool_names) - 1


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
                for k in (
                    "call_id",
                    "tool",
                    "status",
                    "batch_id",
                    "parallel_batch_size",
                    "exec_ms",
                    "output_chars",
                    "repeat_count",
                )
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
        msg_by_turn = _inspect_assistant_messages(log)
        turn_msg_cursor: Counter[str] = Counter()
        turn_seen_sigs: dict[str, set[tuple[str, str]]] = {}
        turn_prev_failed: dict[str, set[str]] = {}

        for req in link_tools(log):
            row = result.setdefault(req["model"], _empty_row())
            effort = _effort_label(req.get("reasoning_effort"))
            eff_row = row["by_effort"].setdefault(effort, _empty_effort_row())

            tid = str(req.get("turn_id") or "")
            msg_list = msg_by_turn.get(tid) or []
            msg_idx = turn_msg_cursor[tid]
            msg_info = msg_list[msg_idx] if msg_idx < len(msg_list) else None
            turn_msg_cursor[tid] += 1

            tools = req["tools"]
            names = req.get("tool_calls_emitted") or [t["tool"] for t in tools]
            emitted_n = len(names)
            is_tool_req = bool(names)
            is_multi = emitted_n > 1

            row["requests"] += 1
            row["child_requests"] += int(child)
            row["tool_requests"] += int(is_tool_req)
            row["emitted_tools"] += emitted_n
            row["subagent_requests"] += int("subagent" in names)
            row["subagent_calls"] += names.count("subagent")
            row["multi_requests"] += int(is_multi)

            eff_row["requests"] += 1
            eff_row["tool_requests"] += int(is_tool_req)
            eff_row["emitted_tools"] += emitted_n
            eff_row["multi_requests"] += int(is_multi)

            # 耗时与 Token（仅在字段存在且合法时累计）
            dur = req.get("duration_ms")
            if isinstance(dur, int | float) and dur >= 0:
                dur_int = int(dur)
                row["llm_ms"] += dur_int
                row["llm_ms_calls"] += 1
                eff_row["llm_ms"] += dur_int
                eff_row["llm_ms_calls"] += 1
            ttft = req.get("ttft_ms")
            if isinstance(ttft, int | float) and ttft >= 0:
                ttft_int = int(ttft)
                row["ttft_ms"] += ttft_int
                row["ttft_calls"] += 1
                if ttft_int > row["ttft_max_ms"]:
                    row["ttft_max_ms"] = ttft_int
            reas_ms = req.get("reasoning_ms")
            if isinstance(reas_ms, int | float) and reas_ms >= 0:
                rms_int = int(reas_ms)
                row["reasoning_ms"] += rms_int
                row["reasoning_ms_calls"] += 1
                eff_row["reasoning_ms"] += rms_int
                eff_row["reasoning_ms_calls"] += 1
            raw_usage = req.get("usage")
            usage = raw_usage if isinstance(raw_usage, dict) else {}
            p_tok = int(usage.get("prompt_tokens") or 0)
            c_tok = int(usage.get("completion_tokens") or 0)
            r_tok = int(usage.get("reasoning_tokens") or 0)
            if p_tok > 0:
                row["prompt_tokens"] += p_tok
            if c_tok > 0:
                row["completion_tokens"] += c_tok
                eff_row["completion_tokens"] += c_tok
            if r_tok > 0:
                row["reasoning_tokens"] += r_tok
                eff_row["reasoning_tokens"] += r_tok
            gen_ms = req.get("generation_ms")
            if isinstance(gen_ms, int | float) and gen_ms > 0 and c_tok > 0:
                row["generation_ms"] += int(gen_ms)
                row["generation_calls"] += 1
                row["generation_tokens"] += c_tok

            # 空转 / 纯记账 / 夹层拆分
            name_set = {str(n) for n in names if n}
            is_todo_only = name_set == {"todo_write"}
            if is_todo_only:
                row["todo_only_requests"] += 1
                eff_row["todo_only_requests"] += 1
                if isinstance(dur, int | float) and dur >= 0:
                    row["todo_only_llm_ms"] += int(dur)
            if name_set and name_set <= _META_ONLY_TOOLS:
                row["meta_only_requests"] += 1
            if _has_todo_splitting_batch([str(n) for n in names]):
                row["todo_split_requests"] += 1

            # 只计有多个执行记录的并行批次，拒绝、拦截和去重不计为执行。
            ran = [t for t in tools if t["status"] in ("ok", "failed", "timeout")]
            row["executed_tools"] += len(ran)
            eff_row["executed_tools"] += len(ran)
            batches = Counter(
                t["batch_id"] for t in ran if t["batch_id"] and (t["parallel_batch_size"] or 0) > 1
            )
            parallel = {b for b, n in batches.items() if n > 1}
            is_par = bool(parallel)
            row["parallel_requests"] += int(is_par)
            eff_row["parallel_requests"] += int(is_par)
            row["parallel_batches"] += len(parallel)
            delegates = Counter(
                t["batch_id"] for t in ran if t["tool"] == "subagent" and t["batch_id"] in parallel
            )
            row["parallel_subagent_requests"] += int(any(n > 1 for n in delegates.values()))

            # 失败与下一步重试检测
            prev_failed = turn_prev_failed.get(tid) or set()
            if prev_failed and is_tool_req:
                row["failed_steps"] += 1
                if name_set & prev_failed:
                    row["retry_same_tool_steps"] += 1
            cur_failed: set[str] = set()

            saw_repeat_field = False
            for t in ran:
                name = t["tool"] or "unknown"
                row["tools"][name] = row["tools"].get(name, 0) + 1
                if t["status"] in ("failed", "timeout"):
                    row["tool_errors"] += 1
                    cur_failed.add(name)
                out_ch = t.get("output_chars")
                if isinstance(out_ch, int | float) and out_ch >= 0:
                    row["tool_output_chars"] += int(out_ch)
                    row["tool_output_count"] += 1
                rep = t.get("repeat_count")
                if isinstance(rep, int):
                    saw_repeat_field = True
                    if rep >= 2:
                        row["dup_tool_calls"] += 1
                prefix = t.get("command_prefix")
                if prefix:
                    row["commands"][prefix] = row["commands"].get(prefix, 0) + 1
                    if t["batch_id"] in parallel:
                        counts = row["parallel_commands"]
                        counts[prefix] = counts.get(prefix, 0) + 1
            turn_prev_failed[tid] = cur_failed

            # 从关联的助手消息补充阅读克制度、命令密度、播报率、答复长度与重复回退检测
            if msg_info is not None:
                if msg_info["has_tools"]:
                    if msg_info["has_text"]:
                        row["narration_requests"] += 1
                elif msg_info["has_text"]:
                    row["final_requests"] += 1
                    row["final_chars"] += msg_info["text_len"]
                    if msg_info["text_len"] > row["final_chars_max"]:
                        row["final_chars_max"] = msg_info["text_len"]
                for k in (
                    "read_calls",
                    "read_ranged_calls",
                    "cmd_count",
                    "cmd_chars_sum",
                    "cmd_multiline",
                    "cmd_pipe",
                    "cmd_loop",
                    "cmd_python",
                ):
                    row[k] += msg_info[k]
                if not saw_repeat_field and msg_info["tool_sigs"]:
                    seen_sigs = turn_seen_sigs.setdefault(tid, set())
                    for sig in msg_info["tool_sigs"]:
                        if sig in seen_sigs:
                            row["dup_tool_calls"] += 1
                        seen_sigs.add(sig)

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


def _merge_mapping(dest: Record, src: Record) -> None:
    for key, value in src.items():
        if key in _MAX_MERGE_KEYS:
            dest[key] = max(int(dest.get(key) or 0), int(value or 0))
        elif isinstance(value, dict):
            sub = dest.setdefault(key, {})
            _merge_mapping(sub, value)
        else:
            dest[key] = dest.get(key, 0) + value


def merge_behavior(target: Record, source: Record) -> None:
    for model, row in source.items():
        dest = target.setdefault(model, {})
        _merge_mapping(dest, row)


def _safe_div(num: int | float, den: int | float) -> float | None:
    return round(num / den, 4) if den > 0 else None


def compute_behavior_metrics(row: Record) -> dict[str, Any]:
    """从可加总的计数行派生易读的效率、思考、克制度与表达指标。"""
    tr = int(row.get("tool_requests") or 0)
    exec_n = int(row.get("executed_tools") or 0)
    emit_n = int(row.get("emitted_tools") or 0)
    llm_ms = int(row.get("llm_ms") or 0)
    llm_calls = int(row.get("llm_ms_calls") or 0)
    ttft_ms = int(row.get("ttft_ms") or 0)
    ttft_calls = int(row.get("ttft_calls") or 0)
    gen_ms = int(row.get("generation_ms") or 0)
    gen_tok = int(row.get("generation_tokens") or 0)
    reas_ms = int(row.get("reasoning_ms") or 0)
    reas_calls = int(row.get("reasoning_ms_calls") or 0)
    comp_tok = int(row.get("completion_tokens") or 0)
    reas_tok = int(row.get("reasoning_tokens") or 0)
    reads = int(row.get("read_calls") or 0)
    cmds = int(row.get("cmd_count") or 0)
    finals = int(row.get("final_requests") or 0)
    out_cnt = int(row.get("tool_output_count") or 0)
    fail_steps = int(row.get("failed_steps") or 0)
    return {
        "tools_per_tool_request": round(emit_n / tr, 2) if tr else None,
        "exec_tools_per_tool_request": round(exec_n / tr, 2) if tr else None,
        "avg_llm_ms": round(llm_ms / llm_calls) if llm_calls else None,
        "llm_ms_per_tool": round(llm_ms / exec_n) if exec_n else None,
        "avg_ttft_ms": round(ttft_ms / ttft_calls) if ttft_calls else None,
        "effective_tps": round(gen_tok / (gen_ms / 1000.0), 1) if gen_ms >= 100 else None,
        "avg_reasoning_ms": round(reas_ms / reas_calls) if reas_calls else None,
        "reasoning_ms_share": _safe_div(reas_ms, llm_ms),
        "reasoning_token_share": _safe_div(reas_tok, comp_tok),
        "reasoning_tokens_per_tool": round(reas_tok / exec_n) if exec_n else None,
        "todo_only_rate": _safe_div(int(row.get("todo_only_requests") or 0), tr),
        "meta_only_rate": _safe_div(int(row.get("meta_only_requests") or 0), tr),
        "dup_tool_rate": _safe_div(int(row.get("dup_tool_calls") or 0), exec_n),
        "tool_error_rate": _safe_div(int(row.get("tool_errors") or 0), exec_n),
        "retry_after_fail_rate": _safe_div(
            int(row.get("retry_same_tool_steps") or 0), fail_steps
        ),
        "read_ranged_rate": _safe_div(int(row.get("read_ranged_calls") or 0), reads),
        "avg_cmd_chars": round(int(row.get("cmd_chars_sum") or 0) / cmds) if cmds else None,
        "cmd_multiline_rate": _safe_div(int(row.get("cmd_multiline") or 0), cmds),
        "cmd_pipe_rate": _safe_div(int(row.get("cmd_pipe") or 0), cmds),
        "cmd_loop_rate": _safe_div(int(row.get("cmd_loop") or 0), cmds),
        "cmd_python_rate": _safe_div(int(row.get("cmd_python") or 0), cmds),
        "avg_tool_output_chars": (
            round(int(row.get("tool_output_chars") or 0) / out_cnt) if out_cnt else None
        ),
        "narration_rate": _safe_div(int(row.get("narration_requests") or 0), tr),
        "avg_final_chars": round(int(row.get("final_chars") or 0) / finals) if finals else None,
    }


def _fmt_pct(value: float | None) -> str:
    return f"{value:.1%}" if value is not None else "—"


def _fmt_ms_short(value: int | float | None) -> str:
    if value is None:
        return "—"
    if value < 1000:
        return f"{round(value)}ms"
    return f"{value / 1000:.2f}s"


def behavior_lines(models: Record) -> list[str]:
    if not models:
        return []
    lines = ["模型行为（含子代理，比例按发起工具调用的请求计算）"]
    for model, row in models.items():
        n = row["tool_requests"]
        m = compute_behavior_metrics(row)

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
        eff_parts = [
            f"工具/步 {m['tools_per_tool_request']:.2f}"
            if m["tools_per_tool_request"] is not None
            else "工具/步 —",
            f"LLM/工具 {_fmt_ms_short(m['llm_ms_per_tool'])}",
            f"均思考 {_fmt_ms_short(m['avg_reasoning_ms'])}"
            f"（占比 {_fmt_pct(m['reasoning_token_share'])}）",
            f"纯todo {ratio('todo_only_requests')}",
            f"重复 {row.get('dup_tool_calls', 0)} ({_fmt_pct(m['dup_tool_rate'])})",
        ]
        if row.get("todo_split_requests"):
            eff_parts.append(f"todo夹层拆分 {row['todo_split_requests']}")
        lines.append("  效率  " + " · ".join(eff_parts))
        exp_parts = [
            f"分段读 {row.get('read_ranged_calls', 0)}/{row.get('read_calls', 0)}"
            f" ({_fmt_pct(m['read_ranged_rate'])})",
            f"命令均长 {m['avg_cmd_chars'] if m['avg_cmd_chars'] is not None else '—'}"
            f"（多行 {_fmt_pct(m['cmd_multiline_rate'])} · py {_fmt_pct(m['cmd_python_rate'])}）",
            f"播报率 {_fmt_pct(m['narration_rate'])}",
            f"答复均长 {m['avg_final_chars'] if m['avg_final_chars'] is not None else '—'} 字",
        ]
        lines.append("  取证  " + " · ".join(exp_parts))
        by_effort = row.get("by_effort") or {}
        if by_effort:
            segs = []
            for eff, er in sorted(by_effort.items(), key=lambda kv: -kv[1].get("requests", 0)):
                em = compute_behavior_metrics(er)
                segs.append(
                    f"{eff}:{er.get('requests', 0)}次"
                    f"({em['tools_per_tool_request'] or 0:.2f}/步, "
                    f"LLM/工具 {_fmt_ms_short(em['llm_ms_per_tool'])})"
                )
            lines.append("  档位  " + " · ".join(segs))
        for key, label in [
            ("tools", "工具"),
            ("commands", "命令"),
            ("parallel_commands", "并行命令"),
        ]:
            top = Counter(row[key]).most_common(8)
            if top:
                lines.append("  " + label + "  " + " · ".join(f"{k} ×{v}" for k, v in top))
    return lines
