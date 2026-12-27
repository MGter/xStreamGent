"""独立 Task 生命周期聚合、6 维结果状态与损耗排行榜（waste_leaderboard）。"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from xsgent.agent.toolchain.replay import build_signature
from xsgent.app.audit.economics import (
    compute_cost_per_successful_task,
    estimate_llm_events_cost,
)
from xsgent.app.audit.events import (
    EDIT_TOOLS,
    READ_TOOLS,
    event_paths,
    is_system_interjection_text,
    parse_iso,
)
from xsgent.app.audit.metrics import metric_envelope
from xsgent.config import ModelPrice

_CONTINUATION_CUE_RE = re.compile(
    r"^(?:继续|再|不对|还是|报错|失败|修一下|修复|改成|再试|重新|刚才|上面|这里|那个|"
    r"continue\b|try\s+again\b|fix\b|still\b|actually\b|wait\b|retry\b)",
    re.IGNORECASE,
)

_READONLY_SERIAL_TOOLS = frozenset(
    {"read_file", "read_symbol", "grep", "glob", "outline", "find_symbol", "list_dir"}
)

_EDIT_RECOVERY_REASON_CODES = frozenset(
    {
        "FILE_UNREAD_BEFORE_WRITE",
        "FILE_STALE_MTIME",
        "EDIT_NOT_FOUND",
        "EDIT_NOT_UNIQUE",
    }
)


def _extract_turn_spans(
    events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[int, str]]:
    """按事件流抽取有序回合清单（兼容只有 turn/started 或 tool/executed 的记录）。

    同时返回 ``event_turn_by_idx``（关键事件索引 -> turn_id）用于将 goal/subagent 准确归入回合。
    """
    turns_by_id: dict[str, dict[str, Any]] = {}
    turn_order: list[str] = []
    event_turn_by_idx: dict[int, str] = {}
    current_tid: str | None = None

    def _ensure_turn(tid: str, idx: int) -> dict[str, Any]:
        if tid not in turns_by_id:
            turn_order.append(tid)
            turns_by_id[tid] = {
                "turn_id": tid,
                "start_idx": idx,
                "end_idx": idx,
                "status": "unknown",
                "wall_ms": None,
                "active_ms": None,
                "user_prompt": "",
                "interjections": 0,
                "rewinds": 0,
                "model_escalations": 0,
                "cancellations_early": 0,
                "cancellations_late": 0,
                "thumbs_up": 0,
                "thumbs_down": 0,
                "sandbox_denials": 0,
                "hook_blocks": 0,
                "repeat_stops": 0,
                "tool_events": [],
                "llm_events": [],
                "subagents": [],
                "has_telemetry": False,
            }
        rec = turns_by_id[tid]
        rec["end_idx"] = max(rec["end_idx"], idx)
        return rec

    last_model_seen: str | None = None
    last_op_was_bad = False
    pending_rewind_for_next = False
    fb_latest: dict[int, tuple[str | None, str]] = {}

    for idx, ev in enumerate(events):
        et = ev.get("type")
        raw_ev_tid = ev.get("turn_id")
        ev_tid = raw_ev_tid if isinstance(raw_ev_tid, str) and raw_ev_tid else None
        if et == "turn/started":
            tid = ev_tid or f"turn-{len(turn_order) + 1}"
            current_tid = tid
            rec = _ensure_turn(tid, idx)
            rec["has_telemetry"] = True
            if pending_rewind_for_next:
                rec["rewinds"] += 1
                pending_rewind_for_next = False
            event_turn_by_idx[idx] = tid
            tm_model = ev.get("model")
            if isinstance(tm_model, str) and tm_model and tm_model != "unknown":
                last_model_seen = tm_model
        elif et == "turn/completed":
            tid = ev_tid or current_tid or f"turn-{len(turn_order) + 1}"
            rec = _ensure_turn(tid, idx)
            rec["has_telemetry"] = True
            rec["status"] = str(ev.get("status") or "completed")
            raw_tm = ev.get("timing_ms")
            if isinstance(raw_tm, dict):
                wall = raw_tm.get("wall")
                active = raw_tm.get("active")
                if isinstance(wall, int | float):
                    rec["wall_ms"] = int(wall)
                if isinstance(active, int | float):
                    rec["active_ms"] = int(active)
                if rec["status"] == "cancelled" and isinstance(wall, int | float):
                    if wall < 5_000:
                        rec["cancellations_early"] += 1
                    elif wall >= 30_000:
                        rec["cancellations_late"] += 1
            event_turn_by_idx[idx] = tid
            last_op_was_bad = rec["status"] in ("failed", "timeout", "error", "cancelled")
            if current_tid == tid:
                current_tid = None
        elif et == "tool/executed":
            tid = ev_tid or current_tid or "__session__"
            rec = _ensure_turn(tid, idx)
            rec["has_telemetry"] = True
            rec["tool_events"].append(ev)
            event_turn_by_idx[idx] = tid
            rc = str(ev.get("reason_code") or "")
            st = str(ev.get("status") or "ok")
            if rc in ("SANDBOX_DENIED", "SANDBOX_UNAVAILABLE", "SANDBOX_RUNNER_FAILURE"):
                rec["sandbox_denials"] += 1
            if rc == "REPEAT_STOP":
                rec["repeat_stops"] += 1
            last_op_was_bad = (
                st in ("failed", "timeout", "error", "denied", "blocked", "cancelled")
                or bool(ev.get("error_kind"))
            )
        elif et == "llm/call":
            tid = ev_tid or current_tid or "__session__"
            rec = _ensure_turn(tid, idx)
            rec["has_telemetry"] = True
            rec["llm_events"].append(ev)
            event_turn_by_idx[idx] = tid
            if str(ev.get("purpose") or "main") == "main":
                lm = ev.get("model")
                if isinstance(lm, str) and lm and lm != "unknown":
                    last_model_seen = lm
                st = str(ev.get("status") or "ok")
                last_op_was_bad = (
                    st in ("failed", "timeout", "error", "denied", "blocked", "cancelled")
                    or bool(ev.get("error_kind"))
                )
        elif et == "turn/interjection":
            target_tid = ev_tid or current_tid
            if str(ev.get("source") or "user") == "user" and target_tid:
                rec = _ensure_turn(target_tid, idx)
                rec["interjections"] += 1
                event_turn_by_idx[idx] = target_tid
        elif et == "hook/executed" and ev.get("blocked"):
            tid = ev_tid or current_tid
            if tid:
                rec = _ensure_turn(tid, idx)
                rec["hook_blocks"] += 1
                event_turn_by_idx[idx] = tid
        elif et == "rewind":
            tid = ev_tid or current_tid
            if tid and tid in turns_by_id:
                turns_by_id[tid]["rewinds"] += 1
                event_turn_by_idx[idx] = tid
            else:
                pending_rewind_for_next = True
        elif et == "session/model":
            new_m = ev.get("model")
            if (
                isinstance(new_m, str)
                and new_m
                and last_model_seen is not None
                and new_m != last_model_seen
                and last_op_was_bad
                and current_tid
            ):
                rec = _ensure_turn(current_tid, idx)
                rec["model_escalations"] += 1
                last_op_was_bad = False
            if isinstance(new_m, str) and new_m:
                last_model_seen = new_m
        elif et == "feedback":
            r_idx = ev.get("raw_index")
            rating = str(ev.get("rating") or "")
            if isinstance(r_idx, int) and not isinstance(r_idx, bool) and r_idx >= 0:
                if rating in ("up", "down"):
                    fb_latest[r_idx] = (ev_tid or current_tid, rating)
                elif rating == "":
                    fb_latest.pop(r_idx, None)
        elif et == "message":
            msg = ev.get("message")
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    stripped = content.lstrip()
                    if stripped.startswith("[用户在你工作时补充]"):
                        body = stripped[len("[用户在你工作时补充]") :].strip()
                        if not is_system_interjection_text(body) and current_tid:
                            turns_by_id[current_tid]["interjections"] += 1
                    elif current_tid and not turns_by_id[current_tid]["user_prompt"]:
                        turns_by_id[current_tid]["user_prompt"] = stripped[:200]
                        event_turn_by_idx[idx] = current_tid

    # 将反馈归到具体回合；若无 turn_id 则归到最后一个真实回合
    for _raw_idx, (fb_tid, rating) in fb_latest.items():
        target_tid = (
            fb_tid
            if fb_tid and fb_tid in turns_by_id
            else (turn_order[-1] if turn_order else None)
        )
        if target_tid:
            if rating == "up":
                turns_by_id[target_tid]["thumbs_up"] += 1
            elif rating == "down":
                turns_by_id[target_tid]["thumbs_down"] += 1

    # 移除无意义的占位 __session__（仅当存在真实回合且占位无工具/LLM事件）
    if len(turn_order) > 1 and "__session__" in turns_by_id:
        ph = turns_by_id["__session__"]
        if not ph["tool_events"] and not ph["llm_events"]:
            turn_order.remove("__session__")
            del turns_by_id["__session__"]

    return [turns_by_id[tid] for tid in turn_order], event_turn_by_idx


def _extract_goal_intervals(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从 ``goal`` / ``goal/cleared`` 事件提取有序目标区间与最终快照。"""
    intervals: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None
    for idx, ev in enumerate(events):
        et = ev.get("type")
        if et == "goal" and isinstance(ev.get("goal"), dict):
            g = ev["goal"]
            gid = str(g.get("goal_id") or "")
            if not gid:
                continue
            if active is not None and active["goal_id"] == gid:
                active["goal"] = dict(g)
                active["last_idx"] = idx
            else:
                if active is not None:
                    active["end_idx"] = idx - 1
                    intervals.append(active)
                active = {
                    "goal_id": gid,
                    "start_idx": idx,
                    "end_idx": len(events) - 1,
                    "last_idx": idx,
                    "goal": dict(g),
                }
        elif et == "goal/cleared" and active is not None:
            cleared_gid = ev.get("goal_id")
            if not cleared_gid or str(cleared_gid) == active["goal_id"]:
                active["end_idx"] = idx
                active["cleared"] = True
                intervals.append(active)
                active = None
    if active is not None:
        intervals.append(active)
    return intervals


def _attach_subagents_to_turns(
    turns: list[dict[str, Any]],
    sub_tree: list[dict[str, Any]],
    events: list[dict[str, Any]],
) -> None:
    if not sub_tree or not turns:
        return
    turn_by_id = {t["turn_id"]: t for t in turns}
    # 扫描 subagent 事件索引作为没有 turn_id 时的兜底区间匹配
    sub_start_idx: dict[str, int] = {}
    for idx, ev in enumerate(events):
        if ev.get("type") in ("subagent/started", "subagent/completed"):
            cid = ev.get("child_id")
            if isinstance(cid, str) and cid not in sub_start_idx:
                sub_start_idx[cid] = idx
    for node in sub_tree:
        tid = node.get("turn_id")
        if isinstance(tid, str) and tid in turn_by_id:
            turn_by_id[tid]["subagents"].append(node)
            continue
        pos = sub_start_idx.get(node["child_id"])
        if pos is not None:
            for t in turns:
                if t["start_idx"] <= pos <= t["end_idx"]:
                    t["subagents"].append(node)
                    break


def _evaluate_task_dimensions(
    *,
    source: str,
    task_turns: list[dict[str, Any]],
    task_subagents: list[dict[str, Any]],
    turn_verify_states: dict[str, dict[str, Any]],
    false_completion_turn_ids: set[str],
    goal_info: dict[str, Any] | None = None,
    swarm_task: dict[str, Any] | None = None,
    is_legacy: bool = False,
) -> tuple[dict[str, str], dict[str, Any]]:
    """计算单个 Task 的 6 维结果状态及辅助证据标记。"""
    saw_edit = False
    verify_states_edited: list[str] = []
    any_verify_runs = 0
    latest_verify_ok: bool | None = None
    first_pass_ok: bool | None = None
    fix_cycles = 0
    interjections = sum(t["interjections"] for t in task_turns)
    rewinds = sum(t["rewinds"] for t in task_turns)
    escalations = sum(t["model_escalations"] for t in task_turns)
    thumbs_up = sum(t["thumbs_up"] for t in task_turns)
    thumbs_down = sum(t["thumbs_down"] for t in task_turns)
    sandbox_denials = sum(t["sandbox_denials"] for t in task_turns)
    hook_blocks = sum(t["hook_blocks"] for t in task_turns)
    repeat_stops = sum(t["repeat_stops"] for t in task_turns)
    has_false_completion = any(t["turn_id"] in false_completion_turn_ids for t in task_turns)
    has_telemetry = any(t["has_telemetry"] for t in task_turns)
    out_of_scope_files = sum(
        len((n.get("worktree") or {}).get("out_of_scope_files") or ())
        for n in task_subagents
        if isinstance(n.get("worktree"), dict)
    )

    for t in task_turns:
        vs = turn_verify_states.get(t["turn_id"])
        if vs is None:
            continue
        if vs["saw_edit"]:
            saw_edit = True
            verify_states_edited.append(str(vs["state"]))
            if first_pass_ok is None and vs.get("first_pass_ok") is not None:
                first_pass_ok = bool(vs["first_pass_ok"])
            elif vs.get("first_pass_ok") is False:
                first_pass_ok = False
        any_verify_runs += int(vs.get("verify_runs", 0) or 0)
        if vs.get("latest_verify_ok") is not None:
            latest_verify_ok = bool(vs["latest_verify_ok"])
        fix_cycles += int(vs.get("fix_cycles", 0) or 0)

    # 1. execution_status
    if source == "goal" and goal_info is not None:
        g_status = str(goal_info.get("status") or "")
        if g_status == "complete":
            exec_status = "completed"
        elif g_status in ("impossible", "budget_limited"):
            exec_status = "failed"
        elif g_status in ("active", "paused"):
            exec_status = "in_progress"
        else:
            exec_status = "unknown"
    elif source == "swarm" and swarm_task is not None:
        s_status = str(swarm_task.get("status") or "")
        if s_status == "completed":
            exec_status = "completed"
        elif s_status == "cancelled":
            exec_status = "cancelled"
        elif s_status in ("in_progress", "in_review", "pending"):
            exec_status = "in_progress"
        else:
            exec_status = "unknown"
    elif task_turns:
        last_st = str(task_turns[-1]["status"] or "unknown")
        if last_st in ("completed", "ok"):
            exec_status = "completed"
        elif last_st == "cancelled":
            exec_status = "cancelled"
        elif last_st == "timeout":
            exec_status = "timeout"
        elif last_st in ("failed", "error"):
            exec_status = "failed"
        else:
            exec_status = "unknown"
    else:
        exec_status = "unknown"

    # 2. verification_status
    if saw_edit:
        if any(s == "failed" for s in verify_states_edited):
            verify_status = "verified_fail"
        elif any(s == "running" for s in verify_states_edited):
            verify_status = "running"
        elif verify_states_edited and all(s == "passed" for s in verify_states_edited):
            verify_status = "verified_pass"
        else:
            verify_status = "unverified"
    elif any_verify_runs > 0:
        if latest_verify_ok is True:
            verify_status = "verified_pass"
        elif latest_verify_ok is False:
            verify_status = "verified_fail"
        else:
            verify_status = "running"
    elif source == "goal" and goal_info is not None:
        verdict = str(goal_info.get("last_verdict") or "")
        if verdict == "met":
            verify_status = "verified_pass"
        elif verdict in ("not_met", "impossible"):
            verify_status = "verified_fail"
        else:
            verify_status = "unverified" if goal_info.get("check_command") else "unknown"
    elif source == "swarm" and swarm_task is not None:
        if int(swarm_task.get("review_approvals", 0) or 0) > 0:
            verify_status = "verified_pass"
        elif (
            int(swarm_task.get("review_rejections", 0) or 0) > 0
            and str(swarm_task.get("status") or "") != "completed"
        ):
            verify_status = "verified_fail"
        elif str(swarm_task.get("status") or "") == "completed":
            verify_status = "unverified"
        else:
            verify_status = "unknown"
    elif exec_status == "completed" and has_telemetry and not is_legacy:
        verify_status = "not_applicable"
    else:
        verify_status = "unknown"

    # 3. correctness
    if source == "goal" and goal_info is not None:
        verdict = str(goal_info.get("last_verdict") or "")
        if verdict == "met" and verify_status != "verified_fail":
            correctness = "correct"
        elif verdict in ("not_met", "impossible") or verify_status == "verified_fail":
            correctness = "incorrect"
        else:
            correctness = "unknown"
    elif source == "swarm" and swarm_task is not None:
        approvals = int(swarm_task.get("review_approvals", 0) or 0)
        rejections = int(swarm_task.get("review_rejections", 0) or 0)
        if approvals > 0 or (
            str(swarm_task.get("status") or "") == "completed" and verify_status == "verified_pass"
        ):
            correctness = "correct"
        elif (
            (rejections > 0 and str(swarm_task.get("status") or "") != "completed")
            or verify_status == "verified_fail"
        ):
            correctness = "incorrect"
        else:
            correctness = "unknown"
    elif verify_status == "verified_pass":
        correctness = "correct"
    elif verify_status == "verified_fail" or exec_status in ("failed", "timeout"):
        correctness = "incorrect"
    else:
        correctness = "unknown"

    # 4. constraint_compliance
    constraint_reasons: list[str] = []
    if sandbox_denials > 0:
        constraint_reasons.append("sandbox_denied")
    if hook_blocks > 0:
        constraint_reasons.append("hook_blocked")
    if repeat_stops > 0:
        constraint_reasons.append("repeat_stop")
    if out_of_scope_files > 0:
        constraint_reasons.append("worktree_out_of_scope")
    if has_false_completion:
        constraint_reasons.append("false_completion")
    if constraint_reasons:
        compliance = "violated"
    elif has_telemetry or source in ("goal", "swarm"):
        compliance = "compliant"
    else:
        compliance = "unknown"

    # 5. user_acceptance
    # 取消是执行状态，时长不代表用户评价。
    if thumbs_down > 0:
        acceptance = "rejected"
    elif thumbs_up > 0:
        acceptance = "accepted"
    elif interjections > 0 or escalations > 0 or rewinds > 0:
        acceptance = "needs_revision"
    else:
        acceptance = "unknown"

    # 6. delivery_status
    if exec_status in ("failed", "timeout", "cancelled"):
        delivery = "not_delivered"
    elif exec_status == "in_progress":
        delivery = "partial"
    elif verify_status == "verified_fail" or correctness == "incorrect" or acceptance == "rejected":
        delivery = "not_delivered"
    elif (
        exec_status == "completed"
        and verify_status in ("verified_pass", "not_applicable")
        and compliance != "violated"
        and not has_false_completion
    ):
        delivery = "delivered"
    elif exec_status == "completed" and (
        verify_status in ("unverified", "running")
        or compliance == "violated"
        or has_false_completion
    ):
        delivery = "partial"
    else:
        delivery = "unknown"

    dims = {
        "execution_status": exec_status,
        "correctness": correctness,
        "verification_status": verify_status,
        "constraint_compliance": compliance,
        "user_acceptance": acceptance,
        "delivery_status": delivery,
    }
    rejected_count = int((swarm_task or {}).get("rejected_count", 0) or 0)
    attempt_count = int((swarm_task or {}).get("attempt", 0) or 0)
    goal_rounds = int((goal_info or {}).get("rounds", 0) or 0)
    evaluable = (
        verify_status in ("verified_pass", "verified_fail")
        or correctness in ("correct", "incorrect")
        or (source == "goal" and exec_status in ("completed", "failed"))
        or (source == "swarm" and exec_status in ("completed", "cancelled"))
        or exec_status in ("failed", "timeout", "cancelled")
    )
    first_time_resolved = (
        evaluable
        and delivery == "delivered"
        and len(task_turns) <= 1
        and fix_cycles == 0
        and first_pass_ok is not False
        and interjections == 0
        and rewinds == 0
        and escalations == 0
        and rejected_count == 0
        and (source != "goal" or goal_rounds <= 1)
        and (source != "swarm" or attempt_count <= 1)
    )
    meta = {
        "evaluable": evaluable,
        "first_time_resolved": first_time_resolved,
        "constraint_reasons": constraint_reasons,
        "has_false_completion": has_false_completion,
        "fix_cycles": fix_cycles,
        "interjections": interjections,
        "rewinds": rewinds,
        "model_escalations": escalations,
    }
    return dims, meta


def _summarize_task_collection(
    tasks: list[dict[str, Any]],
    *,
    cost_dict: dict[str, Any] | None,
    cost_coverage: dict[str, Any],
    total_tokens: int,
    false_completion_rate: dict[str, Any],
) -> dict[str, Any]:
    total = len(tasks)
    by_source = Counter(str(t["source"]) for t in tasks)
    by_dimension: dict[str, dict[str, int]] = {
        dim: dict(Counter(str(t[dim]) for t in tasks))
        for dim in (
            "execution_status",
            "correctness",
            "verification_status",
            "constraint_compliance",
            "user_acceptance",
            "delivery_status",
        )
    }
    successful = sum(1 for t in tasks if t["delivery_status"] == "delivered")
    verified_successful = sum(
        1
        for t in tasks
        if t["delivery_status"] == "delivered" and t["verification_status"] == "verified_pass"
    )
    evaluable = sum(1 for t in tasks if t.get("evaluable"))
    first_time_ok = sum(
        1 for t in tasks if t.get("evaluable") and t.get("first_time_resolved")
    )
    ev_cov = round(evaluable / total, 4) if total else None
    ftr_val = round(first_time_ok / evaluable, 4) if evaluable else None
    ftr_conf = (
        "low"
        if (ev_cov is None or ev_cov < 0.4)
        else ("medium" if ev_cov < 0.8 else "high")
    )
    ftr_env = metric_envelope(
        ftr_val,
        numerator=first_time_ok,
        denominator=evaluable,
        unknown=evaluable == 0,
        confidence=ftr_conf,  # type: ignore[arg-type]
        basis="measured",
        note="无可评估任务证据。" if evaluable == 0 else None,
        extra={
            "evidence_coverage_rate": ev_cov,
            "evaluable_tasks": evaluable,
            "first_time_resolved_tasks": first_time_ok,
            "total_tasks": total,
        },
    )
    cost_env = compute_cost_per_successful_task(
        cost_dict,
        cost_coverage,
        successful,
        total_tokens=total_tokens,
        total_tasks=total,
    )
    return {
        "total_tasks": total,
        "by_source": dict(by_source),
        "successful_tasks": successful,
        "verified_successful_tasks": verified_successful,
        "by_dimension": by_dimension,
        "first_time_resolution_rate": ftr_env,
        "cost_per_successful_task": cost_env,
        "false_completion_rate": false_completion_rate,
    }


def build_tasks_audit(
    events: list[dict[str, Any]],
    *,
    swarm_tasks: list[dict[str, Any]],
    sub_tree: list[dict[str, Any]],
    turn_verify_states: dict[str, dict[str, Any]],
    false_completion_rate: dict[str, Any],
    by_model: dict[str, dict[str, Any]],
    rates: dict[str, ModelPrice],
    cost_dict: dict[str, Any] | None,
    cost_coverage: dict[str, Any],
    total_tokens: int,
    is_legacy: bool = False,
) -> dict[str, Any]:
    """在 ``Session → Turn`` 之上按 ``goal > swarm > turn`` 优先级划界并评估 6 维结果。"""
    turns, _ = _extract_turn_spans(events)
    _attach_subagents_to_turns(turns, sub_tree, events)
    goal_intervals = _extract_goal_intervals(events)
    false_turn_ids: set[str] = {
        str(tid) for tid in (false_completion_rate.get("flagged_turn_ids") or ())
    }

    assigned_turn_ids: set[str] = set()
    items: list[dict[str, Any]] = []

    def _make_task_item(
        task_id: str,
        source: str,
        task_turns: list[dict[str, Any]],
        task_subagents: list[dict[str, Any]],
        *,
        goal_info: dict[str, Any] | None = None,
        swarm_task: dict[str, Any] | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        dims, meta = _evaluate_task_dimensions(
            source=source,
            task_turns=task_turns,
            task_subagents=task_subagents,
            turn_verify_states=turn_verify_states,
            false_completion_turn_ids=false_turn_ids,
            goal_info=goal_info,
            swarm_task=swarm_task,
            is_legacy=is_legacy,
        )
        t_llms = [ev for t in task_turns for ev in t["llm_events"]]
        # 仅在无子代理或定价完整时估算任务费用
        task_cost = (
            estimate_llm_events_cost(t_llms, by_model, rates)
            if t_llms and not task_subagents
            else None
        )
        durations = [
            int(t["active_ms"] if t["active_ms"] is not None else t["wall_ms"])
            for t in task_turns
            if t["active_ms"] is not None or t["wall_ms"] is not None
        ]
        duration_ms: int | None = sum(durations) if durations else None
        if duration_ms is None and task_subagents:
            sub_durs = [
                int(s["active_ms"] if isinstance(s.get("active_ms"), int | float) else s["wall_ms"])
                for s in task_subagents
                if isinstance(s.get("active_ms"), int | float)
                or isinstance(s.get("wall_ms"), int | float)
            ]
            if sub_durs:
                duration_ms = sum(sub_durs)
        # 无回合的 Goal 若有时间戳，取起止差值
        if duration_ms is None and goal_info is not None:
            dt0 = parse_iso(goal_info.get("created_at"))
            dt1 = parse_iso(goal_info.get("updated_at"))
            if dt0 and dt1:
                duration_ms = max(0, round((dt1 - dt0).total_seconds() * 1000))

        return {
            "task_id": task_id,
            "source": source,
            "title": title,
            "turns": [t["turn_id"] for t in task_turns],
            "subagents": [s["child_id"] for s in task_subagents],
            "cost": task_cost,
            "duration_ms": duration_ms,
            **dims,
            "constraint_reasons": meta["constraint_reasons"],
            "has_false_completion": meta["has_false_completion"],
            "evaluable": meta["evaluable"],
            "first_time_resolved": meta["first_time_resolved"],
            "fix_cycles": meta["fix_cycles"],
        }

    # 1. 最高优先级：Goal
    for g in goal_intervals:
        g_turns = [
            t
            for t in turns
            if t["turn_id"] not in assigned_turn_ids
            and g["start_idx"] <= t["end_idx"]
            and t["start_idx"] <= g["end_idx"]
        ]
        for t in g_turns:
            assigned_turn_ids.add(t["turn_id"])
        g_subs = list(
            {s["child_id"]: s for t in g_turns for s in t["subagents"]}.values()
        )
        g_dict = g["goal"]
        items.append(
            _make_task_item(
                f"goal:{g['goal_id']}",
                "goal",
                g_turns,
                g_subs,
                goal_info=g_dict,
                title=str(g_dict.get("objective") or "")[:120] or None,
            )
        )

    # 2. 次高优先级：Swarm Board Task（未归属 Goal 的回合）
    remaining_turns = [t for t in turns if t["turn_id"] not in assigned_turn_ids]
    if swarm_tasks:
        swarm_turns = [
            t
            for t in remaining_turns
            if t["subagents"]
            or any("swarm" in str(ev.get("tool") or "") for ev in t["tool_events"])
        ]
        if not swarm_turns and remaining_turns:
            swarm_turns = list(remaining_turns)
        for t in swarm_turns:
            assigned_turn_ids.add(t["turn_id"])
        available_subs = list(
            {s["child_id"]: s for t in swarm_turns for s in t["subagents"]}.values()
        )
        if not available_subs and sub_tree:
            available_subs = [
                s for s in sub_tree if str(s.get("kind") or "") in ("swarm", "worker", "subagent")
            ]
        for st in swarm_tasks:
            tid = str(st.get("id") or "unknown")
            owner = str(st.get("owner") or "")
            role = str(st.get("role") or "")
            matched_subs = [
                s
                for s in available_subs
                if (owner and str(s.get("label") or "") == owner)
                or (not owner and role and str(s.get("role") or "") == role)
            ]
            items.append(
                _make_task_item(
                    f"swarm:{tid}",
                    "swarm",
                    swarm_turns,
                    matched_subs,
                    swarm_task=st,
                    title=str(st.get("subject") or "")[:120] or None,
                )
            )
        remaining_turns = [t for t in turns if t["turn_id"] not in assigned_turn_ids]

    # 3. 兜底优先级：连续关联回合
    groups: list[list[dict[str, Any]]] = []
    for t in remaining_turns:
        if not groups:
            groups.append([t])
            continue
        prev = groups[-1][-1]
        prev_vs = turn_verify_states.get(prev["turn_id"])
        prev_unfinished = bool(
            prev_vs
            and prev_vs.get("saw_edit")
            and prev_vs.get("state") in ("failed", "unverified", "running")
        )
        prev_bad_status = prev["status"] in ("failed", "timeout", "cancelled")
        prompt = str(t["user_prompt"] or "").strip()
        is_cont_cue = bool(_CONTINUATION_CUE_RE.match(prompt))
        if prev_unfinished or prev_bad_status or t["rewinds"] > 0 or is_cont_cue:
            groups[-1].append(t)
        else:
            groups.append([t])

    for grp in groups:
        subs = list({s["child_id"]: s for t in grp for s in t["subagents"]}.values())
        first_title = str(grp[0].get("user_prompt") or "")[:120] or None
        items.append(
            _make_task_item(
                f"turn:{grp[0]['turn_id']}",
                "turn",
                grp,
                subs,
                title=first_title,
            )
        )

    summary = _summarize_task_collection(
        items,
        cost_dict=cost_dict,
        cost_coverage=cost_coverage,
        total_tokens=total_tokens,
        false_completion_rate=false_completion_rate,
    )
    return {
        "items": items,
        "summary": summary,
    }


def _waste_item(
    kind: str,
    label: str,
    occurrences: int,
    turn_ids: set[str],
    extra_ms: int,
    extra_tokens: int,
    basis: str,
    confidence: str,
    overlap_note: str,
) -> dict[str, Any]:
    impact = round(extra_ms / 1000.0 + extra_tokens / 1000.0 + occurrences * 2.0, 2)
    clean_turns = sorted(t for t in turn_ids if t and t != "__session__")
    affected = len(clean_turns) or (1 if occurrences > 0 and "__session__" in turn_ids else 0)
    return {
        "kind": kind,
        "label": label,
        "occurrences": occurrences,
        "affected_turns": affected,
        "turn_ids": clean_turns[:10],
        "extra_ms": int(extra_ms),
        "extra_tokens": int(extra_tokens),
        "basis": basis,
        "confidence": confidence,
        "overlap_note": overlap_note,
        "impact_score": impact,
    }


def compute_waste_leaderboard(
    *,
    tool_events: list[dict[str, Any]],
    llm_events: list[dict[str, Any]],
    turn_events: list[dict[str, Any]],
    sub_tree: list[dict[str, Any]],
    cmd_records: list[dict[str, Any]],
    read_waste_details: dict[str, list[dict[str, Any]]],
    call_args_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """按损耗影响排序输出 ``waste_leaderboard``，并明确测量口径与重叠提醒。"""
    items: list[dict[str, Any]] = []

    # 1. 编辑未读/过期/匹配失败恢复
    edit_err_occ = 0
    edit_err_ms = 0
    edit_err_tok = 0
    edit_err_turns: set[str] = set()
    seen_edit_error_keys: set[tuple[str, str]] = set()
    for ev in tool_events:
        if ev.get("tool") in EDIT_TOOLS and ev.get("reason_code") in _EDIT_RECOVERY_REASON_CODES:
            # B3：编辑失败按 session/turn/call_id 去重（同 call 多症状只计一次）
            call_id = str(ev.get("call_id") or "")
            dedup_key = (str(ev.get("turn_id") or ""), call_id)
            if call_id and dedup_key in seen_edit_error_keys:
                continue
            if call_id:
                seen_edit_error_keys.add(dedup_key)
            edit_err_occ += 1
            if isinstance(ev.get("exec_ms"), int | float):
                edit_err_ms += int(ev["exec_ms"])
            edit_err_tok += (
                int(ev.get("output_chars", 0) or 0) + int(ev.get("args_bytes", 0) or 0)
            ) // 3
            tid = ev.get("turn_id")
            if isinstance(tid, str) and tid:
                edit_err_turns.add(tid)
    if edit_err_occ:
        items.append(
            _waste_item(
                "edit_unread_or_stale_recovery",
                "编辑未读/过期/匹配失败恢复",
                edit_err_occ,
                edit_err_turns,
                edit_err_ms,
                edit_err_tok,
                "estimated" if edit_err_tok > 0 else "measured",
                "medium",
                (
                    "估算 Token 仅包含失败编辑本身的参数与报错回显，不包含后续重读/重试模型步；"
                    "请勿与其他重试项重复累计。"
                ),
            )
        )

    # 2. 子代理超时/失败
    sub_occ = 0
    sub_ms = 0
    sub_tok = 0
    sub_turns: set[str] = set()
    for node in sub_tree:
        if node.get("status") in ("timeout", "failed"):
            sub_occ += 1
            dur = (
                node.get("active_ms")
                if isinstance(node.get("active_ms"), int | float)
                else node.get("wall_ms")
            )
            if isinstance(dur, int | float):
                sub_ms += int(dur)
            sub_tok += int((node.get("usage") or {}).get("total_tokens", 0) or 0)
            tid = node.get("turn_id")
            if isinstance(tid, str) and tid:
                sub_turns.add(tid)
    if sub_occ:
        items.append(
            _waste_item(
                "subagent_timeout_or_failure",
                "子代理超时或失败",
                sub_occ,
                sub_turns,
                sub_ms,
                sub_tok,
                "measured",
                "high",
                "并行子代理耗时可能与主会话或其他子代理重叠，切勿直接与会话总耗时相加。",
            )
        )

    # 3. 重复读取 / 未消费读取
    dup_reads = read_waste_details.get("duplicate_reads") or []
    wasted_reads = read_waste_details.get("wasted_reads") or []
    seen_dup_paths = {str(r.get("path")) for r in dup_reads if r.get("path")}
    extra_wasted = [r for r in wasted_reads if str(r.get("path")) not in seen_dup_paths]
    rw_occ = len(dup_reads) + len(extra_wasted)
    if rw_occ:
        rw_ms = sum(int(r.get("exec_ms", 0) or 0) for r in dup_reads) + sum(
            int(r.get("exec_ms", 0) or 0) for r in extra_wasted
        )
        rw_tok = sum(int(r.get("est_tokens", 0) or 0) for r in dup_reads) + sum(
            int(r.get("est_tokens", 0) or 0) for r in extra_wasted
        )
        rw_turns = {
            str(r["turn_id"])
            for r in (*dup_reads, *extra_wasted)
            if isinstance(r.get("turn_id"), str) and r.get("turn_id")
        }
        items.append(
            _waste_item(
                "duplicate_or_wasted_read",
                "重复读取或未消费读取",
                rw_occ,
                rw_turns,
                rw_ms,
                rw_tok,
                "estimated",
                "medium",
                "重复读取与未消费读取可能涉及同一批文件，且与压缩后重读存在重叠，请勿重复累计。",
            )
        )

    # 4. 压缩后重读
    pcr_list = read_waste_details.get("post_compaction_rereads") or []
    if pcr_list:
        pcr_ms = sum(int(r.get("exec_ms", 0) or 0) for r in pcr_list)
        pcr_tok = sum(int(r.get("est_tokens", 0) or 0) for r in pcr_list)
        pcr_turns = {
            str(r["turn_id"])
            for r in pcr_list
            if isinstance(r.get("turn_id"), str) and r.get("turn_id")
        }
        items.append(
            _waste_item(
                "post_compaction_reread",
                "压缩后重读已读文件",
                len(pcr_list),
                pcr_turns,
                pcr_ms,
                pcr_tok,
                "estimated",
                "medium",
                "压缩后重读可能与重复/未消费读取重叠，请勿直接累加。",
            )
        )

    # 5. 可避免串行模型往返（同回合相邻单只读工具调用）
    tool_by_call_id: dict[str, dict[str, Any]] = {
        str(ev.get("call_id")): ev for ev in tool_events if ev.get("call_id")
    }
    serial_occ = 0
    serial_ms = 0
    serial_tok = 0
    serial_turns: set[str] = set()
    prev_ro_turn: str | None = None
    prev_ro_paths: set[str] = set()
    for ev in llm_events:
        if ev.get("purpose", "main") != "main" or ev.get("status", "ok") != "ok":
            prev_ro_turn = None
            prev_ro_paths = set()
            continue
        emitted = ev.get("tool_calls_emitted") or []
        tid = str(ev.get("turn_id") or "__session__")
        if len(emitted) == 1 and str(emitted[0]) in _READONLY_SERIAL_TOOLS:
            cur_paths: set[str] = set()
            # 尽力提取当前步涉及路径，若为空则仍按工具名区别
            for tev in tool_by_call_id.values():
                if (
                    tev.get("turn_id") == ev.get("turn_id")
                    and tev.get("step") == ev.get("step")
                    and tev.get("tool") in READ_TOOLS
                ):
                    cur_paths.update(event_paths(tev, call_args_by_id))
            same_run = prev_ro_turn == tid and (not cur_paths or cur_paths != prev_ro_paths)
            if same_run:
                serial_occ += 1
                if isinstance(ev.get("duration_ms"), int | float):
                    serial_ms += int(ev["duration_ms"])
                raw_usage = ev.get("usage")
                usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
                comp = int(usage.get("completion_tokens", 0) or 0)
                ptok = int(usage.get("prompt_tokens", 0) or 0)
                ctok = int(usage.get("cached_tokens", 0) or 0)
                serial_tok += comp + max(0, ptok - ctok)
                serial_turns.add(tid)
            prev_ro_turn = tid
            prev_ro_paths = cur_paths
        else:
            prev_ro_turn = None
            prev_ro_paths = set()
    if serial_occ:
        items.append(
            _waste_item(
                "avoidable_serial_llm_roundtrips",
                "可避免的串行只读模型往返",
                serial_occ,
                serial_turns,
                serial_ms,
                serial_tok,
                "estimated",
                "medium",
                (
                    "串行模型往返基于同回合相邻单只读工具启发式识别，"
                    "可能包含有依赖关系的探索，不可与工具耗时或晚取消重复累计。"
                ),
            )
        )

    # 6. 晚取消（>= 30s）
    late_turn_ids: set[str] = set()
    late_ms = 0
    late_occ = 0
    for ev in turn_events:
        if ev.get("status") != "cancelled":
            continue
        raw_tm = ev.get("timing_ms")
        if not isinstance(raw_tm, dict):
            continue
        wall = raw_tm.get("wall")
        if not isinstance(wall, int | float) or wall < 30_000:
            continue
        late_occ += 1
        active = raw_tm.get("active")
        late_ms += int(active if isinstance(active, int | float) else wall)
        ev_tid = ev.get("turn_id")
        if isinstance(ev_tid, str) and ev_tid:
            late_turn_ids.add(ev_tid)
    late_tok = sum(
        int((ev.get("usage") or {}).get("total_tokens", 0) or 0)
        for ev in llm_events
        if isinstance(ev.get("turn_id"), str) and ev["turn_id"] in late_turn_ids
    )
    if late_occ:
        items.append(
            _waste_item(
                "late_cancellation",
                "晚取消回合（≥30s）",
                late_occ,
                late_turn_ids,
                late_ms,
                late_tok,
                "measured",
                "high",
                "晚取消回合内的工具失败、子代理超时、重试与重复读取可能已计入其他条目，切勿重复累计。",
            )
        )

    # 7. 命令超时与连续重试
    cmd_occ = 0
    cmd_ms = 0
    cmd_turns: set[str] = set()
    prev_fail_key: tuple[str, ...] | None = None
    for rec in cmd_records:
        st = rec.get("status")
        prefix = str(rec.get("command_prefix") or "cmd")
        tid = rec.get("turn_id")
        ec_raw = rec.get("exit_code")
        sig_fp = build_signature(
            prefix,
            exit_code=ec_raw if isinstance(ec_raw, int) else None,
            output=str(
                rec.get("error_line")
                or rec.get("output")
                or rec.get("command_preview")
                or ""
            ),
            rule=rec.get("reason_code"),
        ).fingerprint()
        fail_key: tuple[str, ...] = (
            prefix,
            str(rec.get("argv") or rec.get("command_preview") or ""),
            sig_fp,
            str(rec.get("model") or ""),
            str(rec.get("file_versions") or ""),
        )
        if st == "timeout":
            cmd_occ += 1
            if isinstance(rec.get("exec_ms"), int | float):
                cmd_ms += int(rec["exec_ms"])
            if isinstance(tid, str) and tid:
                cmd_turns.add(tid)
            prev_fail_key = fail_key
        elif st == "failed":
            if prev_fail_key == fail_key:
                cmd_occ += 1
                if isinstance(rec.get("exec_ms"), int | float):
                    cmd_ms += int(rec["exec_ms"])
                if isinstance(tid, str) and tid:
                    cmd_turns.add(tid)
            prev_fail_key = fail_key
        else:
            prev_fail_key = None
    if cmd_occ:
        items.append(
            _waste_item(
                "command_timeout_or_retry",
                "命令超时或连续重试",
                cmd_occ,
                cmd_turns,
                cmd_ms,
                0,
                "measured",
                "high",
                "命令超时/重试若发生在晚取消回合内，与晚取消条目存在重叠。",
            )
        )

    # 8. LLM 重试退避
    ret_occ = 0
    ret_ms = 0
    ret_turns: set[str] = set()
    for ev in llm_events:
        rc = int(ev.get("retry_count", 0) or 0)
        if rc > 0:
            ret_occ += rc
            ret_ms += int(ev.get("retry_backoff_ms", 0) or 0)
            tid = ev.get("turn_id")
            if isinstance(tid, str) and tid:
                ret_turns.add(tid)
    if ret_occ:
        items.append(
            _waste_item(
                "llm_retry_backoff",
                "模型请求重试与退避",
                ret_occ,
                ret_turns,
                ret_ms,
                0,
                "measured",
                "high",
                "重试退避耗时包含在对应回合墙钟时间内，与晚取消回合可能重叠。",
            )
        )

    # 9. RepeatGuard 止损
    rg_occ = 0
    rg_ms = 0
    rg_turns: set[str] = set()
    for ev in tool_events:
        if ev.get("reason_code") == "REPEAT_STOP":
            rg_occ += 1
            if isinstance(ev.get("exec_ms"), int | float):
                rg_ms += int(ev["exec_ms"])
            tid = ev.get("turn_id")
            if isinstance(tid, str) and tid:
                rg_turns.add(tid)
    if rg_occ:
        items.append(
            _waste_item(
                "repeat_guard_stop",
                "重复调用护栏止损",
                rg_occ,
                rg_turns,
                rg_ms,
                0,
                "measured",
                "medium",
                "重复止损可能与命令重试或编辑摩擦重叠，请勿重复累计。",
            )
        )

    items.sort(
        key=lambda x: (
            -x["impact_score"],
            -x["extra_ms"],
            -x["extra_tokens"],
            -x["occurrences"],
            x["kind"],
        )
    )
    return items


def aggregate_multi_task_metrics(audits: list[dict[str, Any]]) -> dict[str, Any]:
    """跨会话汇总 ``task_metrics``（含一次解决率、单位成功任务成本、虚报完成率）。"""
    all_tasks: list[dict[str, Any]] = []
    sessions_with_tasks = 0
    fc_num = 0
    fc_den = 0
    fc_by_reason: Counter[str] = Counter()
    total_tokens = 0
    priced_tokens = 0
    unpriced_main = 0
    unpriced_sub = 0
    priced_models = 0
    total_models = 0
    costs_by_currency: dict[str, float] = {}
    all_cost_complete = True
    any_cost_session = False

    for doc in audits:
        t_doc = doc.get("tasks") or {}
        t_items = list(t_doc.get("items") or ())
        if t_items:
            sessions_with_tasks += 1
            all_tasks.extend(t_items)
        t_sum = t_doc.get("summary") or {}
        fc_env = t_sum.get("false_completion_rate") or {}
        fc_num += int(fc_env.get("false_completions", 0) or 0)
        fc_den += int(fc_env.get("claims_checked", 0) or 0)
        for rk, rv in (fc_env.get("by_reason") or {}).items():
            fc_by_reason[str(rk)] += int(rv)

        tc = doc.get("tokens_and_cost") or {}
        s_tok = int((tc.get("combined") or {}).get("total_tokens", 0) or 0)
        total_tokens += s_tok
        cov = tc.get("cost_coverage") or {}
        u_main = int(cov.get("unpriced_main_tokens", 0) or 0)
        u_sub = int(cov.get("unpriced_subagent_tokens", 0) or 0)
        unpriced_main += u_main
        unpriced_sub += u_sub
        priced_tokens += max(0, s_tok - u_main - u_sub)
        priced_models += int(cov.get("priced_models", 0) or 0)
        total_models += int(cov.get("total_models", 0) or 0)
        cost = tc.get("cost")
        if cov.get("complete") and isinstance(cost, dict):
            any_cost_session = True
            cur = str(cost.get("currency") or "USD")
            costs_by_currency[cur] = costs_by_currency.get(cur, 0.0) + float(
                cost.get("total_cost", 0.0)
            )
        elif s_tok > 0:
            all_cost_complete = False

    agg_cost_dict: dict[str, Any] | None = None
    if any_cost_session and all_cost_complete and len(costs_by_currency) == 1:
        cur, val = next(iter(costs_by_currency.items()))
        agg_cost_dict = {"currency": cur, "total_cost": round(val, 6)}
    agg_cost_coverage = {
        "complete": agg_cost_dict is not None,
        "priced_models": priced_models,
        "total_models": total_models,
        "unpriced_main_tokens": unpriced_main,
        "unpriced_subagent_tokens": unpriced_sub,
    }
    fc_rate = round(fc_num / fc_den, 4) if fc_den else None
    fc_env = metric_envelope(
        fc_rate,
        numerator=fc_num,
        denominator=fc_den,
        unknown=fc_den == 0,
        confidence="high" if fc_den >= 1 else "low",
        basis="measured",
        note="未检测到需校验的完成/通过宣称。" if fc_den == 0 else None,
        extra={
            "claims_checked": fc_den,
            "false_completions": fc_num,
            "by_reason": dict(fc_by_reason),
        },
    )
    summary = _summarize_task_collection(
        all_tasks,
        cost_dict=agg_cost_dict,
        cost_coverage=agg_cost_coverage,
        total_tokens=total_tokens,
        false_completion_rate=fc_env,
    )
    summary["sessions_with_tasks"] = sessions_with_tasks
    summary["costs_by_currency"] = {k: round(v, 6) for k, v in sorted(costs_by_currency.items())}
    return summary


def aggregate_multi_waste_leaderboard(audits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """跨会话聚合 ``waste_leaderboard`` 并按总损耗影响排序。"""
    acc: dict[str, dict[str, Any]] = {}
    for doc in audits:
        sid = str((doc.get("session") or {}).get("id") or "")
        for row in doc.get("waste_leaderboard") or ():
            if not isinstance(row, dict):
                continue
            kind = str(row.get("kind") or "")
            if not kind:
                continue
            slot = acc.setdefault(
                kind,
                {
                    "kind": kind,
                    "label": row.get("label") or kind,
                    "occurrences": 0,
                    "affected_turns": 0,
                    "affected_sessions": set(),
                    "extra_ms": 0,
                    "extra_tokens": 0,
                    "bases": set(),
                    "confidences": set(),
                    "overlap_note": row.get("overlap_note") or "",
                },
            )
            slot["occurrences"] += int(row.get("occurrences", 0) or 0)
            slot["affected_turns"] += int(row.get("affected_turns", 0) or 0)
            if sid:
                slot["affected_sessions"].add(sid)
            slot["extra_ms"] += int(row.get("extra_ms", 0) or 0)
            slot["extra_tokens"] += int(row.get("extra_tokens", 0) or 0)
            if row.get("basis"):
                slot["bases"].add(str(row["basis"]))
            if row.get("confidence"):
                slot["confidences"].add(str(row["confidence"]))

    conf_rank = {"low": 0, "medium": 1, "high": 2}
    out: list[dict[str, Any]] = []
    for slot in acc.values():
        occ = slot["occurrences"]
        ems = slot["extra_ms"]
        etok = slot["extra_tokens"]
        basis = "estimated" if "estimated" in slot["bases"] else "measured"
        confidence = (
            min(slot["confidences"], key=lambda c: conf_rank.get(c, 1))
            if slot["confidences"]
            else "medium"
        )
        impact = round(ems / 1000.0 + etok / 1000.0 + occ * 2.0, 2)
        out.append(
            {
                "kind": slot["kind"],
                "label": slot["label"],
                "occurrences": occ,
                "affected_turns": slot["affected_turns"],
                "affected_sessions": len(slot["affected_sessions"]),
                "extra_ms": ems,
                "extra_tokens": etok,
                "basis": basis,
                "confidence": confidence,
                "overlap_note": slot["overlap_note"],
                "impact_score": impact,
            }
        )
    out.sort(
        key=lambda x: (
            -x["impact_score"],
            -x["extra_ms"],
            -x["extra_tokens"],
            -x["occurrences"],
            x["kind"],
        )
    )
    return out
