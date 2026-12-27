"""按模型关联决策请求与工具执行。每个会话独立匹配，跨会话只累计计数。"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from xsgent.agent.session import SessionError
from xsgent.agent.telemetry import normalize_command_prefix

Record = dict[str, Any]

_META_ONLY_TOOLS = frozenset(
    {"todo_write", "mcp_search_tools", "task_list", "task_get", "board_read", "facts_read"}
)
_MAX_MERGE_KEYS = frozenset({"final_chars_max", "ttft_max_ms"})
# 模型自身参数/编辑/路径/语法/超时等硬错（剔除审批、沙箱与子代理长任务超时）
_HARD_CALL_REASONS = frozenset(
    {
        "INVALID_ARGS",
        "EDIT_NOT_FOUND",
        "EDIT_NOT_UNIQUE",
        "FILE_UNREAD_BEFORE_WRITE",
        "FILE_STALE_MTIME",
        "FILE_NOT_FOUND",
        "PATH_OUT_OF_BOUNDS",
        "ESCALATION_INVALID",
        "COMMAND_TIMEOUT",
        "REPEAT_STOP",
        "SUBAGENT_UNKNOWN_ROLE",
        "SUBAGENT_MODEL_UNAVAILABLE",
        "TOOL_EXCEPTION",
    }
)
_IGNORE_CALL_REASONS = frozenset(
    {
        "APPROVAL_REJECTED",
        "APPROVAL_CANCELLED",
        "APPROVAL_UNAVAILABLE",
        "SANDBOX_DENIED",
        "SANDBOX_UNAVAILABLE",
        "SANDBOX_RUNNER_FAILURE",
        "HOOK_BLOCKED",
        "SUBAGENT_TIMEOUT",
    }
)
_PROBE_CMD_PREFIXES = (
    "grep",
    "rg",
    "diff",
    "cmp",
    "test",
    "[",
    "pytest",
    "uv run pytest",
    "python3 -m pytest",
)
_SHELL_ERR_RE = re.compile(
    r"(command not found|syntax error|unexpected EOF|invalid option|unrecognized option|"
    r"unknown option|usage:|No such file or directory|Permission denied|"
    r"SyntaxError:|ModuleNotFoundError:)",
    re.IGNORECASE,
)
_SSH_BYPASS_RE = re.compile(
    r'(?:^|[;&|]\s*|\$\(\s*)(?:timeout\s+\S+\s+)?(?:ssh\s+-o\s|ssh\s+[A-Za-z0-9_.-]+@|SSH="ssh\s)',
    re.IGNORECASE,
)
_DEDICATED_TOOLS = frozenset({"read_file", "grep", "glob", "list_dir", "ssh_exec", "skill"})


def _check_tool_bypass(prefix: str, preview: str) -> str | None:
    """识别用 run_command 直接替代内置专用工具（read_file/grep/glob/list_dir/ssh_exec）的调用。"""
    p = (prefix or "").strip().lower()
    s = (preview or "").strip()
    if p in ("ssh", "-o", "batchmode=yes") and not s.startswith(
        ("cat ", "ls ", "grep ", "echo ", "test ")
    ):
        return "ssh_exec"
    if _SSH_BYPASS_RE.search(s) and not s.startswith(("cat ~/.ssh", "ls ~/.ssh", "grep ")):
        return "ssh_exec"
    if any(op in s for op in ("|", "&&", "||", ";", ">", "<")):
        return None
    if p in ("cat", "head", "tail") or p.startswith(("cat ", "head ", "tail ")):
        return "read_file"
    if p in ("grep", "rg", "ack", "ag") or p.startswith(("grep ", "rg ")):
        return "grep"
    if p in ("find", "fd") or p.startswith(("find ", "fd ")):
        return "glob"
    if p == "ls" or p.startswith("ls "):
        return "list_dir"
    return None


def _check_skill_bypass(preview: str, exposed_unused: set[str]) -> str | None:
    """识别会话已暴露某 skill 却未先调用 skill 工具、直接用 run_command 执行同名命令的情况。"""
    s = (preview or "").strip()
    for sk in sorted(exposed_unused):
        if len(sk) < 2:
            continue
        if re.search(rf"(?:^|[;&|]\s*|\$\(\s*){re.escape(sk)}\b", s, re.IGNORECASE):
            return f"skill:{sk}"
    return None


def _is_hard_call_error(tool: Record) -> tuple[bool, bool]:
    """判断单次工具执行是否计入有效样本，以及是否属于模型调用硬错。

    返回 ``(counts_as_valid, is_hard_error)``。
    """
    status = str(tool.get("status") or "")
    rc = str(tool.get("reason_code") or "")
    if rc in _IGNORE_CALL_REASONS or status in ("denied", "blocked", "deduped"):
        return False, False
    if status not in ("ok", "failed", "timeout"):
        return False, False
    if status == "ok":
        return True, False
    if rc in _HARD_CALL_REASONS:
        return True, True
    if rc == "NONZERO_EXIT":
        pfx = str(tool.get("command_prefix") or "").lower()
        ec = tool.get("exit_code")
        err_txt = str(tool.get("error_text") or "")
        is_probe = any(pfx == p or pfx.startswith(p + " ") for p in _PROBE_CMD_PREFIXES)
        if ec in (126, 127) or (not is_probe and (ec == 2 or bool(_SHELL_ERR_RE.search(err_txt)))):
            return True, True
        return True, False
    return True, status == "timeout"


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
        "prompt_tokens": 0,
        "cached_tokens": 0,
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
        # 实战可靠性与回合计数（主会话 / 子代理 / plan 分开统计，跨会话可精确加总）
        "valid_tool_calls": 0,
        "hard_call_errors": 0,
        "soft_nonzero_exits": 0,
        "completed_turns": 0,
        "turn_steps_sum": 0,
        "main_turns": 0,
        "main_llm_ms": 0,
        "main_turn_steps": 0,
        "subagent_turns": 0,
        "subagent_llm_ms": 0,
        "subagent_turn_steps": 0,
        "plan_turns": 0,
        "plan_llm_ms": 0,
        "plan_turn_steps": 0,
        # 用户对回答的点赞/点踩反馈（按每条回答最终状态累计）
        "thumbs_up": 0,
        "thumbs_down": 0,
        # 指令遵循：绕开内置专用工具或已暴露未加载 skill 直接走 run_command
        "compliance_checks": 0,
        "tool_bypass_count": 0,
        "skill_bypass_count": 0,
        "bypass_counts": {},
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
                    "reason_code",
                    "batch_id",
                    "parallel_batch_size",
                    "exec_ms",
                    "output_chars",
                    "repeat_count",
                )
            }
            if ev.get("error") or ev.get("output_preview"):
                tool["error_text"] = str(ev.get("error") or ev.get("output_preview") or "")[:400]
            if ev.get("tool") == "run_command" and isinstance(ev.get("cmd"), dict):
                cmd = ev["cmd"]
                if isinstance(cmd.get("exit_code"), int):
                    tool["exit_code"] = cmd["exit_code"]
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
    pending: list[tuple[str, list[Record], str]] = [(session_id, events, "")]
    seen = {session_id}
    while pending:
        sid, log, inherited_role = pending.pop()
        child = any(e.get("type") == "meta" and e.get("parent_id") for e in log)
        meta_role = ""
        for e in log:
            if e.get("type") == "meta":
                meta_role = str(e.get("role") or e.get("label") or "")
                break
        session_role = (inherited_role or meta_role).lower()
        session_bucket = "plan" if "plan" in session_role else ("subagent" if child else "main")
        turn_agents: dict[str, str] = {}
        for e in log:
            if e.get("type") == "turn/started" and e.get("turn_id"):
                turn_agents[str(e["turn_id"])] = str(e.get("agent") or "").lower()
        msg_by_turn = _inspect_assistant_messages(log)
        turn_msg_cursor: Counter[str] = Counter()
        turn_seen_sigs: dict[str, set[tuple[str, str]]] = {}
        turn_prev_failed: dict[str, set[str]] = {}
        turn_steps_by_bucket: Counter[tuple[str, str, str]] = Counter()
        turn_llm_ms_by_bucket: Counter[tuple[str, str, str]] = Counter()

        # 按日志顺序识别绕开专用工具或已暴露未加载 skill 的 run_command 调用
        exposed_skills: set[str] = set()
        used_skills: set[str] = set()
        tool_bypass_by_call: dict[str, str] = {}
        skill_bypass_by_call: dict[str, str] = {}
        for ev in log:
            ek = ev.get("type")
            if ek == "context/snapshot":
                for sk in ev.get("exposed_skills") or []:
                    if isinstance(sk, dict) and sk.get("name"):
                        exposed_skills.add(str(sk["name"]))
            elif ek == "skill/used" and ev.get("skill_name"):
                used_skills.add(str(ev["skill_name"]))
            elif ek == "tool/executed" and ev.get("tool") == "run_command":
                cid_call = str(ev.get("call_id") or "")
                raw_cmd_obj = ev.get("cmd")
                cmd_obj: Record = raw_cmd_obj if isinstance(raw_cmd_obj, dict) else {}
                raw_pfx = str(cmd_obj.get("command_prefix") or "")
                raw_prev = str(cmd_obj.get("command_preview") or "")
                if not cid_call:
                    continue
                t_hit = _check_tool_bypass(raw_pfx, raw_prev)
                if t_hit:
                    tool_bypass_by_call[cid_call] = t_hit
                else:
                    s_hit = _check_skill_bypass(raw_prev, exposed_skills - used_skills)
                    if s_hit:
                        skill_bypass_by_call[cid_call] = s_hit

        for req in link_tools(log):
            row = result.setdefault(req["model"], _empty_row())
            effort = _effort_label(req.get("reasoning_effort"))
            eff_row = row["by_effort"].setdefault(effort, _empty_effort_row())

            tid = str(req.get("turn_id") or "")
            turn_agent = turn_agents.get(tid, "")
            bucket = "plan" if "plan" in turn_agent else session_bucket
            if tid:
                turn_steps_by_bucket[(req["model"], bucket, tid)] += 1
                raw_dur = req.get("duration_ms")
                if isinstance(raw_dur, int | float) and raw_dur >= 0:
                    turn_llm_ms_by_bucket[(req["model"], bucket, tid)] += int(raw_dur)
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
            row["subagent_requests"] += int("subagent" in names or "branch_spawn" in names)
            row["subagent_calls"] += names.count("subagent") + names.count("branch_spawn")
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
            cached_tok = int(usage.get("cached_tokens") or 0)
            c_tok = int(usage.get("completion_tokens") or 0)
            r_tok = int(usage.get("reasoning_tokens") or 0)
            if p_tok > 0:
                row["prompt_tokens"] += p_tok
                eff_row["prompt_tokens"] += p_tok
            if cached_tok > 0:
                eff_row["cached_tokens"] += cached_tok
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
                t["batch_id"]
                for t in ran
                if t["tool"] in ("subagent", "branch_spawn") and t["batch_id"] in parallel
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
                if name == "run_command" or name in _DEDICATED_TOOLS:
                    row["compliance_checks"] += 1
                    cid_call = str(t.get("call_id") or "")
                    if cid_call in tool_bypass_by_call:
                        target_name = tool_bypass_by_call[cid_call]
                        row["tool_bypass_count"] += 1
                        row["bypass_counts"][target_name] = (
                            row["bypass_counts"].get(target_name, 0) + 1
                        )
                    elif cid_call in skill_bypass_by_call:
                        target_name = skill_bypass_by_call[cid_call]
                        row["skill_bypass_count"] += 1
                        row["bypass_counts"][target_name] = (
                            row["bypass_counts"].get(target_name, 0) + 1
                        )
                is_valid, is_hard = _is_hard_call_error(t)
                if is_valid:
                    row["valid_tool_calls"] += 1
                    if is_hard:
                        row["hard_call_errors"] += 1
                    elif t.get("reason_code") == "NONZERO_EXIT":
                        row["soft_nonzero_exits"] += 1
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

        for (mname, bucket, tid), step_cnt in turn_steps_by_bucket.items():
            mrow = result.setdefault(mname, _empty_row())
            mrow["completed_turns"] += 1
            mrow["turn_steps_sum"] += step_cnt
            mrow[f"{bucket}_turns"] += 1
            mrow[f"{bucket}_turn_steps"] += step_cnt
            mrow[f"{bucket}_llm_ms"] += turn_llm_ms_by_bucket[(mname, bucket, tid)]

        # 重放本会话点赞/点踩反馈：同一条回答（raw_index）以最后一次评价为准，归属到产出该消息的模型
        msg_models: list[str] = []
        cur_model = "unknown"
        fb_latest: dict[int, tuple[str, str | None]] = {}
        for ev in log:
            kind = ev.get("type")
            if kind == "session/model" and isinstance(ev.get("model"), str):
                cur_model = ev["model"]
            elif kind == "llm/call" and ev.get("purpose", "main") == "main":
                if isinstance(ev.get("model"), str) and ev["model"]:
                    cur_model = ev["model"]
            elif kind == "message":
                msg_models.append(cur_model)
            elif kind == "feedback":
                r_idx = ev.get("raw_index")
                rating = str(ev.get("rating") or "")
                ev_model = ev.get("model") if isinstance(ev.get("model"), str) else None
                if isinstance(r_idx, int) and not isinstance(r_idx, bool) and r_idx >= 0:
                    if rating in ("up", "down"):
                        fb_latest[r_idx] = (rating, ev_model)
                    elif rating == "":
                        fb_latest.pop(r_idx, None)
        for r_idx, (rating, ev_model) in fb_latest.items():
            mname = (
                msg_models[r_idx]
                if r_idx < len(msg_models) and msg_models[r_idx] != "unknown"
                else (ev_model or "unknown")
            )
            mrow = result.setdefault(mname, _empty_row())
            if rating == "up":
                mrow["thumbs_up"] += 1
            else:
                mrow["thumbs_down"] += 1

        for ev in log:
            cid = ev.get("child_id")
            if (
                ev.get("type") not in ("subagent/started", "subagent/completed", "branch/spawned")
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
                c_role = str(ev.get("role") or ev.get("label") or "")
                pending.append((cid, nested, c_role))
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


RADAR_AXES: tuple[tuple[str, str, str, float, float, str, str], ...] = (
    (
        "call_accuracy",
        "调用精准度",
        "pct",
        0.90,
        1.00,
        "剔除白名单探测非零与审批/沙箱拦截后的硬错率（刻度 90%–100%）",
        "工具参数/路径/编辑或命令语法有硬错，建议优化工具描述与报错引导",
    ),
    (
        "step_efficiency",
        "步骤有效率",
        "pct",
        0.70,
        1.00,
        "非纯 todo_write/记账空转步占比（刻度 70%–100%）",
        "纯记账/todo 空转步偏多，建议约束 todo_write 与业务工具同批发出",
    ),
    (
        "batch",
        "批量吞吐",
        "per_step",
        1.00,
        3.00,
        "单次决策平均发起工具数（刻度 1.0–3.0/步）",
        "单步工具数偏低，可强化只读合批提示或放宽只读并发白名单",
    ),
    (
        "thinking_restraint",
        "思考克制度",
        "pct",
        0.00,
        1.00,
        "非思考输出 Token 占比（刻度 0%–100%，越低说明思考链越重）",
        "思考 Token 占比偏高，可下调 reasoning_effort 或按场景开关思考",
    ),
    (
        "read_restraint",
        "取证克制度",
        "pct",
        0.00,
        1.00,
        "read_file 指定行号或区间的比例（刻度 0%–100%）",
        "整文件读取偏多，可强化 read_file 分段读取约束并控制单次输出",
    ),
    (
        "instruction_following",
        "指令遵循",
        "pct",
        0.70,
        1.00,
        (
            "不绕开内置专用工具（read_file/grep/glob/list_dir/ssh_exec）"
            "与已暴露未加载 skill 的比例（刻度 70%–100%）"
        ),
        "存在绕开专用工具或已暴露 skill 直接走 run_command 的情况，建议强化工具路由提示",
    ),
)


def _extract_radar_raw(detail: Record) -> dict[str, tuple[int, int, float | None]]:
    """从单个模型的 model_details 记录中提取 6 项可调优抓手的原始值。"""
    raw_beh = detail.get("behavior")
    beh: Record = raw_beh if isinstance(raw_beh, dict) else detail
    valid_calls = int(beh.get("valid_tool_calls") or 0)
    hard_err = int(beh.get("hard_call_errors") or 0)
    exec_n = int(beh.get("executed_tools") or 0)
    tool_err = int(beh.get("tool_errors") or 0)
    acc_den = valid_calls if valid_calls > 0 else exec_n
    acc_err = hard_err if valid_calls > 0 else tool_err

    tr = int(beh.get("tool_requests") or 0)
    meta_only = int(beh.get("meta_only_requests") or beh.get("todo_only_requests") or 0)
    emitted = int(beh.get("emitted_tools") or 0)
    comp_tok = int(beh.get("completion_tokens") or detail.get("completion_tokens") or 0)
    reas_tok = int(beh.get("reasoning_tokens") or detail.get("reasoning_tokens") or 0)
    reads = int(beh.get("read_calls") or 0)
    ranged = int(beh.get("read_ranged_calls") or 0)
    comp_checks = int(beh.get("compliance_checks") or 0)
    bypass_total = int(beh.get("tool_bypass_count") or 0) + int(beh.get("skill_bypass_count") or 0)

    return {
        "call_accuracy": (
            max(acc_den - acc_err, 0),
            acc_den,
            max(acc_den - acc_err, 0) / acc_den if acc_den else None,
        ),
        "step_efficiency": (
            max(tr - meta_only, 0),
            tr,
            max(tr - meta_only, 0) / tr if tr else None,
        ),
        "batch": (emitted, tr, emitted / tr if tr else None),
        "thinking_restraint": (
            max(comp_tok - reas_tok, 0),
            comp_tok,
            max(comp_tok - reas_tok, 0) / comp_tok if comp_tok else None,
        ),
        "read_restraint": (ranged, reads, ranged / reads if reads else None),
        "instruction_following": (
            max(comp_checks - bypass_total, 0),
            comp_checks,
            max(comp_checks - bypass_total, 0) / comp_checks if comp_checks else None,
        ),
    }


def _pack_fixed_radar_axes(
    raw: dict[str, tuple[int, int, float | None]],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key, label, kind, floor, ceil, desc, advice in RADAR_AXES:
        num, den, val = raw[key]
        norm = 0.0
        if isinstance(val, int | float) and ceil > floor:
            norm = min(1.0, max(0.0, (val - floor) / (ceil - floor)))
        out.append(
            {
                "key": key,
                "label": label,
                "kind": kind,
                "num": num,
                "den": den,
                "value": round(val, 6) if isinstance(val, int | float) else None,
                "floor": floor,
                "ceil": ceil,
                "norm": round(norm, 4),
                "desc": desc,
                "advice": advice,
            }
        )
    return out


def build_radar_cohort(model_details: dict[str, Record]) -> dict[str, Any]:
    """按固定工程刻度构建跨会话 RSI 调优诊断六边形数据（绝对可比，便于纵向验收优化效果）。"""
    active = {
        name: d
        for name, d in model_details.items()
        if name != "unknown" and isinstance(d, dict) and (d.get("calls") or d.get("behavior"))
    }
    models_packed = {
        name: _pack_fixed_radar_axes(_extract_radar_raw(d)) for name, d in active.items()
    }

    baseline_axes: list[dict[str, Any]] | None = None
    if len(active) >= 2:
        beh_sum = sum_behavior_rows(
            [d["behavior"] for d in active.values() if isinstance(d.get("behavior"), dict)]
        )
        p_sum = sum(int(d.get("prompt_tokens") or 0) for d in active.values())
        c_sum = sum(int(d.get("cached_tokens") or 0) for d in active.values())
        base_detail: Record = {
            "behavior": beh_sum,
            "prompt_tokens": p_sum,
            "cached_tokens": c_sum,
            "cache_hit_rate": (c_sum / p_sum) if p_sum > 0 else None,
        }
        baseline_axes = _pack_fixed_radar_axes(_extract_radar_raw(base_detail))

    return {
        "model_count": len(active),
        "models": models_packed,
        "baseline": baseline_axes,
    }


def behavior_radar_axes(row: Record) -> list[dict[str, Any]]:
    """单模型 6 维调优诊断雷达图数据（固定工程刻度）。"""
    return _pack_fixed_radar_axes(_extract_radar_raw(row))


def sum_behavior_rows(rows: list[Record]) -> Record:
    """按计数加总多个模型的行为行，用于雷达图加权均值基线。"""
    keys = (
        "valid_tool_calls",
        "hard_call_errors",
        "soft_nonzero_exits",
        "completed_turns",
        "turn_steps_sum",
        "main_turns",
        "main_llm_ms",
        "main_turn_steps",
        "subagent_turns",
        "subagent_llm_ms",
        "subagent_turn_steps",
        "plan_turns",
        "plan_llm_ms",
        "plan_turn_steps",
        "executed_tools",
        "tool_errors",
        "tool_requests",
        "meta_only_requests",
        "todo_only_requests",
        "emitted_tools",
        "completion_tokens",
        "reasoning_tokens",
        "read_calls",
        "read_ranged_calls",
        "generation_ms",
        "generation_tokens",
        "llm_ms",
        "thumbs_up",
        "thumbs_down",
        "compliance_checks",
        "tool_bypass_count",
        "skill_bypass_count",
    )
    out: Record = {k: 0 for k in keys}
    for r in rows:
        if not isinstance(r, dict):
            continue
        for k in keys:
            out[k] += int(r.get(k) or 0)
    return out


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
