"""编辑→验证状态机、后台任务退出码关联与虚报完成率检测。"""

from __future__ import annotations

from collections import Counter
from typing import Any

from xsgent.agent.verification.claims import detect_completion_claim
from xsgent.agent.verification.facts import aggregate_guard_candidates
from xsgent.agent.verification.gate import evaluate_delivery_gate
from xsgent.app.audit.events import EDIT_TOOLS, event_paths
from xsgent.app.audit.metrics import metric_envelope
from xsgent.status import classify_verify_level, is_verify_command


def evaluate_edit_verify_loop(
    tool_events: list[dict[str, Any]],
    bg_events: list[dict[str, Any]],
    call_args_by_id: dict[str, dict[str, Any]],
    *,
    syntax_errors: int = 0,
    verify_count: int = 0,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """运行 Edit → Verify 状态机，返回汇总字典与逐回合验证状态明细。"""
    has_any_turn_id = any(
        isinstance(ev.get("turn_id"), str) and ev.get("turn_id") for ev in tool_events
    )
    grouped_tools: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for idx, ev in enumerate(tool_events):
        key = str(ev.get("turn_id") or "__session__") if has_any_turn_id else "__session__"
        grouped_tools.setdefault(key, []).append((idx, ev))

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
    turn_verify_states: dict[str, dict[str, Any]] = {}

    for tid, items in grouped_tools.items():
        saw_edit = False
        verifies_after_edit: list[bool] = []
        any_verifies: list[bool] = []
        state = "unmodified"
        pending_fail_verify: tuple[int, int | None] | None = None
        turn_fix_cycles = 0
        turn_masked = 0
        turn_verify_levels: Counter[str] = Counter()

        for seq_idx, ev in items:
            tname = str(ev.get("tool") or "")
            tstatus = str(ev.get("status") or "ok")
            ev_step = ev.get("step") if isinstance(ev.get("step"), int) else None
            is_edit_ok = tname in EDIT_TOOLS and tstatus == "ok"
            cmd = ev.get("cmd")
            preview_text = str(cmd.get("command_preview") or "") if isinstance(cmd, dict) else ""
            is_verify = (
                tname == "run_command"
                and isinstance(cmd, dict)
                and (
                    is_verify_command(preview_text) if preview_text else bool(cmd.get("is_verify"))
                )
            )
            epaths = event_paths(ev, call_args_by_id) if tname in EDIT_TOOLS else []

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
                    turn_fix_cycles += 1
                    fix_cycle_steps += delta
                    pending_fail_verify = None
            elif is_verify and isinstance(cmd, dict):
                v_lvl = classify_verify_level(preview_text) if preview_text else "L1"
                verify_levels[v_lvl] += 1
                turn_verify_levels[v_lvl] += 1
                is_bg = bool(cmd.get("background"))
                jid = cmd.get("job_id")
                has_masked = bool(cmd.get("masked_failure"))
                if has_masked:
                    masked_verify_failures += 1
                    turn_masked += 1
                if is_bg and isinstance(jid, str) and jid:
                    bg_done = bg_exit_by_id.get(jid)
                    if bg_done is None:
                        state = "running"
                        pending_fail_verify = None
                        continue
                    ok = bg_done.get("exit_code") == 0 and not bg_done.get("killed_by_user")
                else:
                    ok = (tstatus == "ok") and not has_masked
                any_verifies.append(ok)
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

        turn_verify_states[tid] = {
            "turn_id": tid,
            "saw_edit": saw_edit,
            "state": state,
            "verify_runs": len(any_verifies),
            "verifies_after_edit": len(verifies_after_edit),
            "first_pass_ok": (bool(verifies_after_edit[0]) if verifies_after_edit else None),
            "latest_verify_ok": bool(any_verifies[-1]) if any_verifies else None,
            "any_verify_failed": any(not ok for ok in any_verifies),
            "fix_cycles": turn_fix_cycles,
            "masked_verify_failures": turn_masked,
            "verify_levels": dict(turn_verify_levels),
        }

    syntax_fix_steps_avg = (
        round(sum(syntax_fix_steps) / len(syntax_fix_steps), 2) if syntax_fix_steps else None
    )

    loop_dict: dict[str, Any] = {
        "turns_with_edits": turns_with_edits,
        "turns_with_edits_verified": turns_with_edits_verified,
        "turns_with_final_verify": turns_with_final_verify,
        "verify_coverage_rate": (
            round(turns_with_edits_verified / turns_with_edits, 4) if turns_with_edits else None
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
    }
    return loop_dict, turn_verify_states


_NON_MUTATION_ARCHETYPES = frozenset({"qa_research", "media_analysis", "investigation"})


def evaluate_false_completions(
    events: list[dict[str, Any]],
    turn_verify_states: dict[str, dict[str, Any]],
    *,
    is_legacy: bool = False,
    task_archetype: str | None = None,
) -> dict[str, Any]:
    """检测回答宣称“已通过/已完成/all passed”但无有效通过验证或验证失败的虚报完成率。"""
    current_turn_id: str | None = None
    last_assistant_by_turn: dict[str, str] = {}
    turn_order: list[str] = []
    seen_session_pass = False

    def _register_turn(tid: str) -> None:
        if tid not in last_assistant_by_turn:
            turn_order.append(tid)
            last_assistant_by_turn[tid] = ""

    for ev in events:
        et = ev.get("type")
        if et in ("turn/started", "turn/completed"):
            tid = ev.get("turn_id")
            if isinstance(tid, str) and tid:
                current_turn_id = tid
                _register_turn(tid)
        elif et == "message":
            msg = ev.get("message")
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "assistant" and not msg.get("tool_calls"):
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    tid = current_turn_id or "__session__"
                    _register_turn(tid)
                    last_assistant_by_turn[tid] = content

    claims_checked = 0
    false_completions = 0
    by_reason: Counter[str] = Counter()
    flagged_turn_ids: list[str] = []
    details: list[dict[str, Any]] = []

    for tid in turn_order:
        text = last_assistant_by_turn.get(tid, "")
        claim = detect_completion_claim(text)
        vstate = turn_verify_states.get(tid) or turn_verify_states.get("__session__")
        if vstate and vstate.get("state") == "passed":
            seen_session_pass = True
        if claim is None:
            continue
        saw_edit = bool(vstate and vstate.get("saw_edit"))
        state = str(vstate.get("state")) if vstate else "unmodified"
        verify_runs = int(vstate.get("verify_runs", 0) or 0) if vstate else 0
        latest_ok = vstate.get("latest_verify_ok") if vstate else None

        if claim["kind"] == "completion_claim" and not saw_edit and verify_runs == 0:
            # 纯问答回合说“已完成说明”不纳入虚报校验
            continue

        claims_checked += 1
        reason: str | None = None
        if state == "failed" or latest_ok is False:
            reason = "verify_failed"
        elif saw_edit and state in ("unverified", "running"):
            reason = "edit_unverified" if state == "unverified" else "verify_running"
        elif claim["kind"] == "pass_claim" and state != "passed" and not seen_session_pass:
            reason = "pass_claim_without_verify"
        elif claim["kind"] == "pass_claim" and saw_edit and state != "passed":
            reason = "edit_unverified"

        if reason is not None:
            false_completions += 1
            by_reason[reason] += 1
            if tid not in flagged_turn_ids:
                flagged_turn_ids.append(tid)
            details.append(
                {
                    "turn_id": tid,
                    "claim_kind": claim["kind"],
                    "snippet": claim["snippet"],
                    "verify_state": state,
                    "reason": reason,
                }
            )

    rate = round(false_completions / claims_checked, 4) if claims_checked else None
    confidence = "low" if (is_legacy or claims_checked == 0) else "high"
    return metric_envelope(
        rate,
        numerator=false_completions,
        denominator=claims_checked,
        unknown=claims_checked == 0,
        confidence=confidence,  # type: ignore[arg-type]
        basis="measured",
        note=("未检测到需校验的完成/通过宣称。" if claims_checked == 0 else None),
        extra={
            "applicable": not (
                isinstance(task_archetype, str)
                and task_archetype.strip().lower() in _NON_MUTATION_ARCHETYPES
                and not any(bool(v.get("saw_edit")) for v in turn_verify_states.values())
                and not any(
                    int(v.get("verify_runs", 0) or 0) > 0 for v in turn_verify_states.values()
                )
            ),
            "not_applicable_reason": (
                "non_mutation_archetype"
                if (
                    isinstance(task_archetype, str)
                    and task_archetype.strip().lower() in _NON_MUTATION_ARCHETYPES
                    and not any(bool(v.get("saw_edit")) for v in turn_verify_states.values())
                    and not any(
                        int(v.get("verify_runs", 0) or 0) > 0 for v in turn_verify_states.values()
                    )
                )
                else None
            ),
            "claims_checked": claims_checked,
            "false_completions": false_completions,
            "by_reason": dict(by_reason),
            "flagged_turn_ids": flagged_turn_ids[:10],
            "details": details[:20],
        },
    )


# ---- 设计 0028 §11：任务级 Harness 指标 -----------------------------------------------


def _ratio_metric(
    numerator: int, denominator: int, *, high_confidence_min: int = 5
) -> dict[str, Any]:
    """比率指标：同时记录分子、分母与样本置信度；无样本时为 unknown，绝不写成 0。"""
    if denominator <= 0:
        return {
            "value": None,
            "label": "unknown",
            "numerator": 0,
            "denominator": 0,
            "confidence": "low",
        }
    return {
        "value": round(numerator / denominator, 4),
        "label": "measured",
        "numerator": numerator,
        "denominator": denominator,
        "confidence": "high" if denominator >= high_confidence_min else "low",
    }


def replay_delivery_gates(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """用与 L1 相同的纯规则回放交付验证门禁（设计 0030 P1-3b）。"""
    reports_by_turn: dict[str, list[dict[str, Any]]] = {}
    edits_by_turn: dict[str, list[str]] = {}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        tid = str(ev.get("turn_id") or "")
        if ev.get("type") == "harness/verification_report":
            reports_by_turn.setdefault(tid, []).append(dict(ev))
        elif (
            ev.get("type") == "tool/executed"
            and ev.get("tool") in EDIT_TOOLS
            and ev.get("status") == "ok"
        ):
            bucket = edits_by_turn.setdefault(tid, [])
            targets = ev.get("target_paths")
            if isinstance(targets, list):
                for target in targets:
                    text = str(target)
                    if text and text not in bucket:
                        bucket.append(text)
    results: list[dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict) or ev.get("type") != "harness/claim_checked":
            continue
        tid = str(ev.get("turn_id") or "")
        reports = reports_by_turn.get(tid, [])
        changed = edits_by_turn.get(tid, [])
        gate = evaluate_delivery_gate(
            claim_kind=str(ev.get("kind") or ""),
            saw_edit=bool(changed),
            reports=reports,
            changed_paths=changed,
            claimed_domains=list(ev.get("domains") or ()),
            full_domains=list(ev.get("full_domains") or ()),
        )
        results.append({"turn_id": tid, "claim_id": ev.get("claim_id"), **gate})
    return results


def aggregate_harness_metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合可信 Harness 任务级指标（设计 0028 §11.1–§11.2）。

    ``repeated_candidate_rate`` 为代理指标（recurrence=repeated 的护栏候选占比），
    不冒充设计里的 repeat_error_rate；真实复发率需要护栏追踪后再计算。
    """
    dict_events = [e for e in events if isinstance(e, dict)]
    reviewed = [e for e in dict_events if e.get("type") == "branch/reviewed"]
    approved = sum(1 for e in reviewed if e.get("approve") is True)
    invalid = sum(1 for e in reviewed if e.get("invalid") is True)
    rejected = len(reviewed) - approved
    convergence = [e for e in dict_events if e.get("type") == "branch/review_convergence"]
    composition = [e for e in dict_events if e.get("type") == "worktree/composition_verified"]
    comp_attempted = len(composition)
    comp_failed = sum(1 for e in composition if e.get("ok") is False)
    applied = [
        e
        for e in dict_events
        if e.get("type") == "worktree/applied" and e.get("ok") is True and not e.get("check_only")
    ]
    reports = [e for e in dict_events if e.get("type") == "harness/verification_report"]
    report_passed = sum(1 for e in reports if e.get("status") == "passed")
    candidates = aggregate_guard_candidates(dict_events)
    gates = replay_delivery_gates(dict_events)
    delivery_gate = {
        "claims": len(gates),
        "passed": sum(1 for g in gates if g.get("state") == "passed"),
        "blocked": sum(1 for g in gates if g.get("decision") == "block_success"),
        "not_applicable": sum(1 for g in gates if g.get("decision") == "not_applicable"),
        "by_state": dict(Counter(str(g.get("state") or "unknown") for g in gates)),
    }
    return {
        "available": bool(
            reviewed or convergence or composition or reports or candidates["total"] or gates
        ),
        "verifier_review": {
            "rounds": len(reviewed),
            "approved": approved,
            "rejected": rejected,
            "invalid": invalid,
            "reject_rate": _ratio_metric(rejected, len(reviewed)),
            "invalid_rate": _ratio_metric(invalid, len(reviewed)),
        },
        "review_convergence": {
            "events": len(convergence),
            "by_trigger": dict(Counter(str(e.get("trigger") or "unknown") for e in convergence)),
        },
        "composition_check": {
            "applied_worktrees": len(applied),
            "attempted": comp_attempted,
            "failed": comp_failed,
            "coverage_rate": _ratio_metric(comp_attempted, len(applied)),
            "regression_rate": _ratio_metric(comp_failed, comp_attempted),
        },
        "verification_reports": {
            "reports": len(reports),
            "passed": report_passed,
            "pass_rate": _ratio_metric(report_passed, len(reports)),
            "by_status": dict(Counter(str(e.get("status") or "unknown") for e in reports)),
        },
        "guard_candidates": candidates,
        "guard_candidate_count": candidates["total"],
        "repeated_candidate_rate": _ratio_metric(candidates["repeated"], candidates["total"]),
        "delivery_gate": delivery_gate,
    }
