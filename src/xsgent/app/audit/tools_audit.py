"""工具、命令、输出精简、Skill/MCP/Hooks 聚合模块。"""

from __future__ import annotations

import json
import math
from collections import Counter
from typing import Any

from xsgent.agent.mcp_discovery import DEFERRED_BUILTIN_TOOLS
from xsgent.agent.telemetry import normalize_command_prefix, summarize_percentiles
from xsgent.app.audit.events import (
    EDIT_TOOLS,
    RAW_EXPLORE_TOOLS,
    SYMBOL_NAV_TOOLS,
    event_paths,
    is_deferred_builtin_bypass,
    mcp_server_from_tool,
)
from xsgent.status import classify_verify_level, is_verify_command


def aggregate_tools_and_commands(
    events: list[dict[str, Any]],
    tool_events: list[dict[str, Any]],
    turn_events: list[dict[str, Any]],
    bg_events: list[dict[str, Any]],
    call_args_by_id: dict[str, dict[str, Any]],
    *,
    defer_builtin_enabled: bool,
) -> dict[str, Any]:
    """汇总工具调用、命令统计、输出精简回读率、发现漏斗与符号导航采纳率。"""
    by_tool_map: dict[str, dict[str, Any]] = {}
    by_reason: Counter[str] = Counter()
    cmd_by_exit: Counter[str] = Counter()
    cmd_by_reason: Counter[str] = Counter()
    cmd_by_prefix_map: dict[str, dict[str, Any]] = {}
    cmd_records: list[dict[str, Any]] = []
    pack_stats: dict[str, dict[str, Any]] = {}
    spill_ref_to_pack: dict[str, str] = {}
    recalled_refs: set[str] = set()
    raw_chars_total = compacted_chars_total = fallback_count = 0
    by_fallback_reason: Counter[str] = Counter()
    dedup_reads = syntax_errors = repeat_stops = verify_count = exec_count = 0
    repeat_warnings = sum(
        int(e.get("counts", {}).get("repeat_warnings", 0) or 0) for e in turn_events
    )
    mcp_tool_stats: dict[str, dict[str, Any]] = {}
    mcp_server_calls: Counter[str] = Counter()
    mcp_server_errors: Counter[str] = Counter()
    mcp_server_ms: Counter[str] = Counter()
    search_calls = empty_searches = searches_followed_by_call = 0
    mcp_call_invocations = deferred_builtin_calls = deferred_builtin_bypasses = 0
    symbol_calls = raw_explore_calls = total_edits = gross_lines_changed = 0
    edits_by_path: Counter[str] = Counter()
    by_error_kind: Counter[str] = Counter()
    by_sandbox_mode: Counter[str] = Counter()
    repeat_calls_count = 0
    repeat_count_sum = 0
    repeat_count_max = 0
    pre_hook_durs: list[int] = []
    post_hook_durs: list[int] = []
    args_bytes_list: list[int] = []
    escalated_calls = 0
    spill_ref_calls = 0
    read_file_calls = 0
    duplicate_read_calls = 0
    read_evidence_calls = 0
    read_dedup_hits = 0
    read_spans_by_path: dict[str, tuple[str, list[tuple[int, int]]]] = {}
    edit_attempts_first = 0
    edit_first_successes = 0
    edit_in_retry: set[tuple[str, tuple[str, ...]]] = set()

    for ev_idx, ev in enumerate(tool_events):
        name = str(ev.get("tool") or "")
        status = str(ev.get("status") or "ok")
        reason = str(ev.get("reason_code") or "OK")
        out_chars = int(ev.get("output_chars", 0) or 0)
        exec_ms = ev.get("exec_ms")
        if (
            not isinstance(exec_ms, (int, float))
            or isinstance(exec_ms, bool)
            or not 0 <= exec_ms <= 2**63 - 1
            or not math.isfinite(exec_ms)
        ):
            exec_ms = None
        by_reason[reason] += 1
        err_kind = ev.get("error_kind")
        if isinstance(err_kind, str) and err_kind.strip():
            by_error_kind[err_kind.strip()] += 1
        sb_mode = ev.get("sandbox_mode")
        if isinstance(sb_mode, str) and sb_mode.strip():
            by_sandbox_mode[sb_mode.strip()] += 1
        rep_cnt = ev.get("repeat_count")
        if isinstance(rep_cnt, int | float) and rep_cnt > 1:
            rc_int = int(rep_cnt)
            repeat_calls_count += 1
            repeat_count_sum += rc_int
            repeat_count_max = max(repeat_count_max, rc_int)
        pre_hm = ev.get("pre_hook_ms")
        if isinstance(pre_hm, int | float) and pre_hm >= 0:
            pre_hook_durs.append(int(pre_hm))
        post_hm = ev.get("post_hook_ms")
        if isinstance(post_hm, int | float) and post_hm >= 0:
            post_hook_durs.append(int(post_hm))
        ab = ev.get("args_bytes")
        if isinstance(ab, int | float) and ab >= 0:
            args_bytes_list.append(int(ab))
        if ev.get("escalated"):
            escalated_calls += 1
        raw_cmd = ev.get("cmd")
        cmd_raw: dict[str, Any] = raw_cmd if isinstance(raw_cmd, dict) else {}
        if ev.get("spill_ref") or cmd_raw.get("spill_ref"):
            spill_ref_calls += 1
        if status == "dedup_hit" or ev.get("dedup_hit"):
            dedup_reads += 1
        if ev.get("syntax_error_detected"):
            syntax_errors += 1
        if reason == "REPEAT_STOP":
            repeat_stops += 1

        if name in SYMBOL_NAV_TOOLS:
            symbol_calls += 1
        elif name in RAW_EXPLORE_TOOLS:
            raw_explore_calls += 1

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

        if name == "read_file":
            read_file_calls += 1
            # 实际遥测为平铺字段；兼容早期嵌套元数据，但绝不以请求行范围替代交付证据。
            raw_read_meta = ev.get("read_meta")
            rm: dict[str, Any] = raw_read_meta if isinstance(raw_read_meta, dict) else ev
            ev_paths = event_paths(ev, call_args_by_id)
            r_start, r_end = rm.get("range_start"), rm.get("range_end")
            version = rm.get("read_content_digest")
            if status == "dedup_hit" or ev.get("dedup_hit") is True:
                read_evidence_calls += 1
                duplicate_read_calls += 1
                read_dedup_hits += 1
            elif (
                status == "ok"
                and rm.get("complete_lines") is True
                and isinstance(version, str)
                and bool(version)
                and isinstance(r_start, int)
                and isinstance(r_end, int)
                and 1 <= r_start <= r_end
                and ev_paths
            ):
                read_evidence_calls += 1
                is_dup = False
                for path in ev_paths:
                    prev_version, spans = read_spans_by_path.get(path, ("", []))
                    if prev_version != version:
                        spans = []
                    if any(start <= r_start <= r_end <= end for start, end in spans):
                        is_dup = True
                    spans.append((r_start, r_end))
                    read_spans_by_path[path] = (version, spans)
                if is_dup:
                    duplicate_read_calls += 1

        if name in EDIT_TOOLS and status in ("ok", "failed", "timeout", "denied", "blocked"):
            edit_paths = event_paths(ev, call_args_by_id)
            if edit_paths:
                # 同一用户回合、同一目标文件组合内的失败后重试是一个编辑回合。
                # 这是执行摩擦的近似指标，不代表语义正确或通过验收。
                edit_key = (str(ev.get("turn_id") or ""), tuple(sorted(edit_paths)))
                if edit_key not in edit_in_retry:
                    edit_attempts_first += 1
                    if status == "ok":
                        edit_first_successes += 1
                    else:
                        edit_in_retry.add(edit_key)
                elif status == "ok":
                    edit_in_retry.discard(edit_key)

        if name in EDIT_TOOLS and status == "ok":
            total_edits += 1
            for p in event_paths(ev, call_args_by_id):
                edits_by_path[p] += 1
                read_spans_by_path.pop(p, None)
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
                "failed": 0,
                "errors": 0,
                "timeouts": 0,
                "denied": 0,
                "blocked": 0,
                "cancelled": 0,
                "output_chars": 0,
                "max_output_chars": 0,
                "large_output_calls": 0,
                "args_bytes_total": 0,
                "repeat_calls": 0,
                "escalated": 0,
                "spill_refs": 0,
                "pre_hook_ms_total": 0,
                "post_hook_ms_total": 0,
                "error_kinds": Counter(),
                "durations_ms": [],
            },
        )
        row["calls"] += 1
        row["output_chars"] += out_chars
        if out_chars > 12_000:
            row["large_output_calls"] += 1
        row["max_output_chars"] = max(row["max_output_chars"], out_chars)
        if isinstance(ab, int | float) and ab >= 0:
            row["args_bytes_total"] += int(ab)
        if isinstance(rep_cnt, int | float) and rep_cnt > 1:
            row["repeat_calls"] += 1
        if ev.get("escalated"):
            row["escalated"] += 1
        if ev.get("spill_ref") or cmd_raw.get("spill_ref"):
            row["spill_refs"] += 1
        if isinstance(pre_hm, int | float) and pre_hm >= 0:
            row["pre_hook_ms_total"] += int(pre_hm)
        if isinstance(post_hm, int | float) and post_hm >= 0:
            row["post_hook_ms_total"] += int(post_hm)
        if isinstance(err_kind, str) and err_kind.strip():
            row["error_kinds"][err_kind.strip()] += 1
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
        elif status == "cancelled":
            row["cancelled"] += 1
        else:
            row["failed"] += 1
            row["errors"] += 1
        if isinstance(exec_ms, int | float):
            row["durations_ms"].append(exec_ms)

        src = str(ev.get("source") or "")
        srv = src.removeprefix("mcp:") if src.startswith("mcp:") else mcp_server_from_tool(name)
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

        cmd = ev.get("cmd")
        if name == "run_command" and isinstance(cmd, dict):
            preview_text = str(cmd.get("command_preview") or "")
            prefix = normalize_command_prefix(cmd.get("command_prefix"), preview_text) or "cmd"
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
            if defer_builtin_enabled and is_deferred_builtin_bypass(prefix, preview_text):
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
                    "blocked": 0,
                    "cancelled": 0,
                    "durations_ms": [],
                    "exit_codes": Counter(),
                },
            )
            pr["calls"] += 1
            if status in ("ok", "dedup_hit"):
                pr["ok"] += 1
            elif status == "timeout":
                pr["timeout"] += 1
            elif status == "denied":
                pr["denied"] += 1
            elif status == "blocked":
                pr["blocked"] += 1
            elif status == "cancelled":
                pr["cancelled"] += 1
            else:
                pr["failed"] += 1
            if isinstance(exec_ms, int | float):
                pr["durations_ms"].append(exec_ms)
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

    by_tool_rows: list[dict[str, Any]] = []
    for row in sorted(by_tool_map.values(), key=lambda x: (-x["calls"], -x["output_chars"])):
        durs = row.pop("durations_ms")
        ek_cnt = row.pop("error_kinds")
        pct = summarize_percentiles(durs)
        dur_samples = len(durs)
        row["error_kinds"] = dict(ek_cnt)
        row["duration_samples"] = dur_samples
        row["duration_coverage"] = round(dur_samples / row["calls"], 4) if row["calls"] else None
        row["total_ms"] = sum(durs) if dur_samples else None
        row["avg_ms"] = round(sum(durs) / dur_samples, 2) if dur_samples else None
        row["p50_ms"] = pct["p50"] if dur_samples else None
        row["p95_ms"] = pct["p95"] if dur_samples else None
        row["max_ms"] = pct["max"] if dur_samples else None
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

    tool_ok = sum(1 for e in tool_events if e.get("status") in ("ok", "dedup_hit"))
    tool_timeout = sum(1 for e in tool_events if e.get("status") == "timeout")
    tool_denied = sum(1 for e in tool_events if e.get("status") == "denied")
    tool_blocked = sum(1 for e in tool_events if e.get("status") == "blocked")
    tool_cancelled = sum(1 for e in tool_events if e.get("status") == "cancelled")
    tool_failed = (
        len(tool_events) - tool_ok - tool_timeout - tool_denied - tool_blocked - tool_cancelled
    )
    tool_errors = tool_failed + tool_timeout + tool_denied + tool_blocked

    cmd_ok = sum(1 for r in cmd_records if r["status"] in ("ok", "dedup_hit"))
    cmd_timeout = sum(1 for r in cmd_records if r["status"] == "timeout")
    cmd_denied = sum(1 for r in cmd_records if r["status"] == "denied")
    cmd_blocked = sum(1 for r in cmd_records if r["status"] == "blocked")
    cmd_cancelled = sum(1 for r in cmd_records if r["status"] == "cancelled")
    cmd_failed = len(cmd_records) - cmd_ok - cmd_timeout - cmd_denied - cmd_blocked - cmd_cancelled

    pre_hook_pct = summarize_percentiles(pre_hook_durs)
    post_hook_pct = summarize_percentiles(post_hook_durs)

    return {
        "commands": {
            "total": len(cmd_records),
            "ok": cmd_ok,
            "failed": cmd_failed,
            "timeout": cmd_timeout,
            "denied": cmd_denied,
            "blocked": cmd_blocked,
            "cancelled": cmd_cancelled,
            "by_exit_code": dict(cmd_by_exit),
            "by_reason_code": dict(cmd_by_reason),
            "by_prefix": cmd_prefix_rows,
            "verify_vs_exec": {"verify": verify_count, "exec": exec_count},
            "compaction_stats": {
                "compacted_count": total_compacted,
                "recalled_count": total_recalled,
                "spill_recall_rate": (
                    round(total_recalled / total_compacted, 4) if total_compacted else None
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
            "ok": tool_ok,
            "failed": tool_failed,
            "timeout": tool_timeout,
            "denied": tool_denied,
            "blocked": tool_blocked,
            "cancelled": tool_cancelled,
            "errors": tool_errors,
            "by_tool": by_tool_rows,
            "by_reason_code": dict(by_reason),
            "by_error_kind": dict(by_error_kind),
            "by_sandbox_mode": dict(by_sandbox_mode),
            "telemetry_details": {
                "repeat_calls": repeat_calls_count,
                "repeat_count_sum": repeat_count_sum,
                "repeat_count_max": repeat_count_max,
                "pre_hook_ms_total": sum(pre_hook_durs),
                "pre_hook_p50_ms": pre_hook_pct["p50"] if pre_hook_durs else None,
                "pre_hook_p95_ms": pre_hook_pct["p95"] if pre_hook_durs else None,
                "post_hook_ms_total": sum(post_hook_durs),
                "post_hook_p50_ms": post_hook_pct["p50"] if post_hook_durs else None,
                "post_hook_p95_ms": post_hook_pct["p95"] if post_hook_durs else None,
                "args_bytes_total": sum(args_bytes_list),
                "args_bytes_avg": (
                    round(sum(args_bytes_list) / len(args_bytes_list)) if args_bytes_list else None
                ),
                "args_bytes_max": max(args_bytes_list) if args_bytes_list else None,
                "escalated_calls": escalated_calls,
                "spill_ref_calls": spill_ref_calls,
            },
            "dedup_reads": dedup_reads,
            "read_file_calls": read_file_calls,
            "duplicate_read_calls": duplicate_read_calls,
            "read_evidence_calls": read_evidence_calls,
            "read_evidence_coverage": (
                round(read_evidence_calls / read_file_calls, 4) if read_file_calls else None
            ),
            "duplicate_read_rate": (
                round(duplicate_read_calls / read_evidence_calls, 4)
                if read_evidence_calls
                else None
            ),
            "read_dedup_hit_rate": (
                round(read_dedup_hits / duplicate_read_calls, 4) if duplicate_read_calls else None
            ),
            "edit_attempts_first": edit_attempts_first,
            "edit_first_successes": edit_first_successes,
            "first_edit_success_rate": (
                round(edit_first_successes / edit_attempts_first, 4)
                if edit_attempts_first
                else None
            ),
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
        "_meta": {
            "syntax_errors": syntax_errors,
            "verify_count": verify_count,
            "edits_by_path": edits_by_path,
            "total_edits": total_edits,
            "gross_lines_changed": gross_lines_changed,
            "mcp_tool_stats": mcp_tool_stats,
            "mcp_server_calls": mcp_server_calls,
            "mcp_server_errors": mcp_server_errors,
            "mcp_server_ms": mcp_server_ms,
        },
    }


def aggregate_extensions(
    ctx_events: list[dict[str, Any]],
    skill_events: list[dict[str, Any]],
    hook_events: list[dict[str, Any]],
    tc_meta: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """汇总 Skills、MCP 与 Hooks 暴露和使用情况。"""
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
        s_tax = i_tax = 0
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
    skills_doc = {
        "exposed": list(exposed_skills_map.values()),
        "used": skill_used_rows,
        "by_channel": {
            "tool_call": int(skill_by_channel.get("tool_call", 0)),
            "slash_command": int(skill_by_channel.get("slash_command", 0)),
            "expert_auto": int(skill_by_channel.get("expert_auto", 0)),
            "direct_file_read": int(skill_by_channel.get("direct_file_read", 0)),
        },
        "unused_exposed": sorted(set(exposed_skills_map) - set(skill_used_map)),
        "exposed_prompt_tokens_avg": (
            round(sum(skill_tax_samples) / len(skill_tax_samples)) if skill_tax_samples else 0
        ),
    }

    mcp_server_calls: Counter[str] = tc_meta["mcp_server_calls"]
    mcp_server_errors: Counter[str] = tc_meta["mcp_server_errors"]
    mcp_server_ms: Counter[str] = tc_meta["mcp_server_ms"]
    mcp_server_rows: list[dict[str, Any]] = []
    unused_mcp: list[str] = []
    for sname in sorted(set(exposed_mcp_map) | set(mcp_server_calls)):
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
    mcp_doc = {
        "servers": mcp_server_rows,
        "tools_used": sorted(tc_meta["mcp_tool_stats"].values(), key=lambda x: -x["calls"]),
        "unused_servers": unused_mcp,
        "total_schema_tokens_avg": (
            round(sum(mcp_schema_samples) / len(mcp_schema_samples)) if mcp_schema_samples else 0
        ),
        "total_instructions_tokens_avg": (
            round(sum(mcp_inst_samples) / len(mcp_inst_samples)) if mcp_inst_samples else 0
        ),
    }

    hook_by_name: dict[str, dict[str, Any]] = {}
    hook_blocks: list[dict[str, Any]] = []
    hook_total_ms = hook_blocked_count = hook_timeout_count = 0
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
    hooks_doc = {
        "total": len(hook_events),
        "blocked": hook_blocked_count,
        "timed_out": hook_timeout_count,
        "total_ms": hook_total_ms,
        "by_hook": sorted(hook_by_name.values(), key=lambda x: -x["calls"]),
    }
    return skills_doc, mcp_doc, hooks_doc, hook_blocks
