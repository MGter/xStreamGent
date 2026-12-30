"""跨会话 RSI Failure Registry 聚类、优先级排序与回归验收闭环（设计 0010 §9.1）。"""

from __future__ import annotations

import contextlib
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionError, SessionStore
from xsgent.agent.telemetry import BENIGN_NONZERO_PREFIXES, normalize_command_prefix
from xsgent.agent.toolchain.replay import build_signature
from xsgent.app.audit.cancellations import attribute_cancellations, summarize_cancellations
from xsgent.app.audit.economics import effective_model_prices
from xsgent.app.audit.events import window_events
from xsgent.app.audit.metrics import metric_envelope
from xsgent.app.audit.root_cause import (
    DEFINITION_VERSION,
    TREND_BREAK_POLICY,
    build_cost_leaderboard,
    build_root_cause_board,
    compare_definition_versions,
    extract_logical_requests,
)
from xsgent.app.audit.sensors import skill_window_progress
from xsgent.config import ModelPrice

_SEV_WEIGHT = {"high": 3.0, "medium": 2.0, "low": 1.0, "info": 0.25}
_EDIT_REASON_CODES = (
    "EDIT_NOT_FOUND",
    "EDIT_NOT_UNIQUE",
    "FILE_UNREAD_BEFORE_WRITE",
    "FILE_STALE_MTIME",
)


def _normalize_cmd_prefix(raw: object) -> str:
    """清洗历史日志里残存的异常命令前缀（如 `-o`、`BatchMode=yes`、`python3 -`）。"""
    return normalize_command_prefix(raw)


def _priority_score(severity: str, affected_sessions: int, occurrences: int) -> float:
    """用 sqrt(sessions) * log2(1 + occurrences) * severity_weight 避免平方放大高频低伤项。"""
    if affected_sessions <= 0 or occurrences <= 0:
        return 0.0
    w = _SEV_WEIGHT.get(severity, 1.0)
    return round(w * math.sqrt(affected_sessions) * math.log2(1.0 + occurrences) * 10.0, 1)


def _top_breakdown_text(counter: Counter[str], limit: int = 4) -> str:
    if not counter:
        return ""
    return "、".join(f"{name}×{cnt}" for name, cnt in counter.most_common(limit))


def _summarize_rule(
    rule_id: str,
    sess_count: int,
    occurrences: int,
    fallback: str,
    breakdown: Counter[str],
) -> str:
    """按跨会话汇总指标动态生成摘要，避免冻结在首个命中的会话文案上。"""
    detail = _top_breakdown_text(breakdown)
    if rule_id == "R01_CMD_TIMEOUT":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话共 {occurrences} 次命令超时或接近超时上限{suffix}。"
    if rule_id == "R02_CMD_RETRY_LOOP":
        suffix = f"：{detail}" if detail else ""
        return f"{sess_count} 个会话出现 {occurrences} 次同命令连续失败 ≥3 次{suffix}。"
    if rule_id == "R03_REPEAT_GUARD":
        return f"{sess_count} 个会话触发重复调用警告/止损共 {occurrences} 次。"
    if rule_id == "R04_EDIT_FRICTION":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话发生编辑摩擦共 {occurrences} 次{suffix}。"
    if rule_id == "R05_SANDBOX_FRICTION":
        return f"{sess_count} 个会话触发沙箱拦截/异常共 {occurrences} 次。"
    if rule_id == "R06_CACHE_THRASHING":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话出现前缀缓存抖动/冷启动共 {occurrences} 次{suffix}。"
    if rule_id == "R07_SPILL_RECALL_HIGH":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话精简日志回读率过高共 {occurrences} 次{suffix}。"
    if rule_id == "R08_COMPACTION_CHURN":
        return f"{sess_count} 个会话发生上下文压缩震荡/空转共 {occurrences} 次。"
    if rule_id == "R09_DEAD_CONTEXT_TAX":
        suffix = f"：{detail}" if detail else ""
        return f"{sess_count} 个会话存在未使用暴露上下文税（{occurrences} 项次{suffix}）。"
    if rule_id == "R10_SUBAGENT_NEG_ROI":
        return f"{sess_count} 个会话子代理失败/超时共 {occurrences} 次。"
    if rule_id == "R11_TOOL_OUTPUT_BLOAT":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话非命令工具输出超 12K 共 {occurrences} 次{suffix}。"
    if rule_id == "R12_APPROVAL_BOTTLENECK":
        return f"{sess_count} 个会话审批等待占比偏高（共 {occurrences} 次）。"
    if rule_id == "R13_SILENT_CONTEXT_TRIM":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话触发静默上下文裁剪共 {occurrences} 处{suffix}。"
    if rule_id == "R14_COMPACTION_AMNESIA":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话压缩后重读已读文件共 {occurrences} 文件次{suffix}。"
    if rule_id == "R15_OUTPUT_TRUNCATION":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话模型输出被长度上限截断共 {occurrences} 次{suffix}。"
    if rule_id == "R16_UNVERIFIED_OR_CHURNING_EDITS":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话存在未验证编辑或高频返工共 {occurrences} 次{suffix}。"
    if rule_id == "R17_FILTER_UNDERREPORT_SUSPECT":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话出现输出精简漏报重试/回退共 {occurrences} 次{suffix}。"
    if rule_id == "R18_USER_STEERING_FRICTION":
        suffix = f"（{detail}）" if detail else ""
        return f"{sess_count} 个会话出现用户纠偏摩擦共 {occurrences} 次{suffix}。"
    return fallback


def _normalize_eval_results(
    eval_results: dict[str, Any] | list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """将 ``eval_results`` 归一化为 ``task_name -> {passed, commit, run_id, at}``。"""
    normalized: dict[str, dict[str, Any]] = {}
    if not eval_results:
        return normalized
    if isinstance(eval_results, dict):
        for task_name, raw in eval_results.items():
            key = str(task_name)
            if isinstance(raw, bool):
                normalized[key] = {"passed": raw, "eval_task": key}
            elif isinstance(raw, dict):
                passed = raw.get("passed")
                if passed is None and isinstance(raw.get("status"), str):
                    st = raw["status"].strip().lower()
                    passed = st in ("passed", "pass", "ok", "verified")
                normalized[key] = {
                    **raw,
                    "passed": bool(passed) if passed is not None else None,
                    "eval_task": key,
                }
    elif isinstance(eval_results, list):
        for raw in eval_results:
            if not isinstance(raw, dict):
                continue
            key = str(
                raw.get("eval_task")
                or raw.get("task_name")
                or raw.get("task")
                or raw.get("id")
                or ""
            )
            if not key:
                continue
            passed = raw.get("passed")
            if passed is None and isinstance(raw.get("status"), str):
                st = raw["status"].strip().lower()
                passed = st in ("passed", "pass", "ok", "verified")
            normalized[key] = {
                **raw,
                "passed": bool(passed) if passed is not None else None,
                "eval_task": key,
            }
    return normalized


def _commit_matches(ver_commit: object, commits: set[str]) -> bool:
    if not isinstance(ver_commit, str) or not ver_commit.strip():
        return True
    vc = ver_commit.strip().lower()
    return any(c.lower().startswith(vc) or vc.startswith(c.lower()) for c in commits)


def _extract_eval_passed(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, dict):
        if isinstance(raw.get("passed"), bool):
            return raw["passed"]
        st = raw.get("status")
        if isinstance(st, str):
            norm = st.strip().lower()
            if norm in ("passed", "pass", "ok", "verified", "verified_pass"):
                return True
            if norm in ("failed", "fail", "error", "verified_fail", "reopened"):
                return False
    return None


def _parse_iso_ts(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _review_state_for_sessions(
    reviews: list[dict[str, Any]],
    *,
    eval_results: dict[str, Any] | list[dict[str, Any]] | None = None,
    require_eval_for_resolved: bool = False,
    session_created_at: dict[str, str] | None = None,
) -> dict[str, Any]:
    """聚合聚类审核状态，支持回归评测闭环（``verified_resolved`` / ``reopened``）。

    向后兼容：仅传入 ``linked_commit`` 且无 ``flagged`` 与无强制回归要求时，
    仍返回 ``status="resolved"``，同时通过 ``verification_state="unverified_fix"``
    和 ``verification_note`` 明确提示“仅关联 commit 尚未经回归验证”。
    """
    counts: Counter[str] = Counter()
    eval_tasks: set[str] = set()
    commits: set[str] = set()
    eval_ver_records: list[dict[str, Any]] = []
    explicit_reopened = False
    commit_timestamps: list[float] = []
    commit_session_ids: set[str] = set()

    for rev in reviews:
        status = str(rev.get("status") or "unreviewed")
        counts[status] += 1
        if status == "reopened":
            explicit_reopened = True
        rev_sid = str(rev.get("session_id") or "")
        rev_ev = rev.get("eval_verification")
        if isinstance(rev_ev, dict | bool):
            eval_ver_records.append(
                rev_ev if isinstance(rev_ev, dict) else {"passed": rev_ev}
            )
        for entry in rev.get("entries") or ():
            if not isinstance(entry, dict):
                continue
            if entry.get("verdict") == "reopened" or entry.get("recurred"):
                explicit_reopened = True
            if entry.get("linked_eval_task"):
                eval_tasks.add(str(entry["linked_eval_task"]))
            if entry.get("linked_commit"):
                commits.add(str(entry["linked_commit"]))
                if rev_sid:
                    commit_session_ids.add(rev_sid)
                ts = _parse_iso_ts(entry.get("at") or rev.get("updated_at"))
                if ts is not None:
                    commit_timestamps.append(ts)
            entry_ev = entry.get("eval_verification")
            if isinstance(entry_ev, dict | bool):
                rec: dict[str, Any] = (
                    dict(entry_ev) if isinstance(entry_ev, dict) else {"passed": entry_ev}
                )
                if entry.get("linked_eval_task") and not rec.get("eval_task"):
                    rec["eval_task"] = str(entry["linked_eval_task"])
                if entry.get("linked_commit") and not rec.get("commit"):
                    rec["commit"] = str(entry["linked_commit"])
                eval_ver_records.append(rec)

    # 合并外部传入的 eval_results（按 linked_eval_task 匹配）
    norm_results = _normalize_eval_results(eval_results)
    matched_results: list[dict[str, Any]] = []
    for task_name in sorted(eval_tasks):
        if task_name in norm_results:
            rec = norm_results[task_name]
            matched_results.append(rec)
            eval_ver_records.append(rec)

    eval_passed_count = 0
    eval_failed_count = 0
    for rec in eval_ver_records:
        passed = _extract_eval_passed(rec)
        if passed is None:
            continue
        if commits and not _commit_matches(rec.get("commit"), commits):
            continue
        if passed:
            eval_passed_count += 1
        else:
            eval_failed_count += 1

    # 检测修复 commit 之后的复发会话（仅在显式提供 session_created_at 且晚于修复时间 >60s 时触发）
    recurred_after_commit = False
    if commits and commit_timestamps and session_created_at:
        earliest_fix_ts = min(commit_timestamps)
        for sid, created_iso in session_created_at.items():
            if sid in commit_session_ids:
                continue
            s_ts = _parse_iso_ts(created_iso)
            if s_ts is not None and s_ts > earliest_fix_ts + 60.0:
                recurred_after_commit = True
                break

    has_flag = bool(counts.get("flagged")) or explicit_reopened
    has_eval_fail = eval_failed_count > 0
    has_eval_pass = eval_passed_count > 0 and not has_eval_fail
    prior_resolved = bool(commits) or bool(counts.get("resolved")) or bool(
        counts.get("verified_resolved")
    )

    verification_state: str | None = None
    verification_note: str | None = None

    if has_flag or (prior_resolved and (has_eval_fail or recurred_after_commit)):
        agg_status = "flagged"
        if prior_resolved or has_eval_fail or explicit_reopened:
            verification_state = "reopened"
            if recurred_after_commit:
                verification_note = "已关联修复 commit，但在修复后新会话中复发，已重开。"
            elif has_eval_fail:
                verification_note = "回归评测未通过，已重开。"
            else:
                verification_note = "仍存在未解决标记或复发（reopened）。"
    elif commits and has_eval_pass:
        agg_status = "verified_resolved"
        verification_state = "verified_fix"
        verification_note = "已关联修复 commit 且回归评测通过。"
    elif commits:
        verification_state = "unverified_fix"
        verification_note = "仅关联 commit 尚未经回归验证"
        agg_status = "in_progress" if require_eval_for_resolved else "resolved"
    elif eval_tasks or counts.get("actionable"):
        agg_status = "in_progress"
    elif counts.get("approved") and counts["approved"] == len(reviews) and reviews:
        agg_status = "approved"
    else:
        agg_status = "unreviewed"

    return {
        "status": agg_status,
        "by_status": dict(counts),
        "linked_eval_tasks": sorted(eval_tasks)[:5],
        "linked_commits": sorted(commits)[:5],
        "verification_state": verification_state,
        "verification_note": verification_note,
        "recurred_after_commit": recurred_after_commit,
        "eval_verification": {
            "passed": eval_passed_count,
            "failed": eval_failed_count,
            "matched_results": len(matched_results),
        },
    }


def _compute_lifecycle_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(items)
    with_eval = sum(
        1 for it in items if (it.get("review_summary") or {}).get("linked_eval_tasks")
    )
    verified_fix = sum(
        1 for it in items if it.get("verification_state") == "verified_fix"
    )
    unverified_fix = sum(
        1 for it in items if it.get("verification_state") == "unverified_fix"
    )
    reopened = sum(
        1 for it in items if it.get("verification_state") == "reopened"
    )
    flagged = sum(1 for it in items if it.get("review_status") == "flagged")
    resolved_compat = sum(
        1
        for it in items
        if it.get("review_status") in ("resolved", "verified_resolved")
    )
    fix_clusters = verified_fix + unverified_fix + reopened
    with_eval_rate = round(with_eval / total, 4) if total else None
    verified_rate = round(verified_fix / total, 4) if total else None
    fix_cov_rate = round(verified_fix / fix_clusters, 4) if fix_clusters else None
    return {
        "total_clusters": total,
        "with_eval_task_count": with_eval,
        "with_eval_task_rate": with_eval_rate,
        "verified_fix_count": verified_fix,
        "unverified_fix_count": unverified_fix,
        "resolved_count": resolved_compat,
        "verified_fix_rate": verified_rate,
        "fix_verification_coverage_rate": fix_cov_rate,
        "reopened_count": reopened,
        "flagged_count": flagged,
        "envelopes": {
            "with_eval_task_rate": metric_envelope(
                with_eval_rate,
                numerator=with_eval,
                denominator=total,
                unknown=total == 0,
                confidence="high" if total > 0 else "low",
                basis="measured",
            ),
            "verified_fix_rate": metric_envelope(
                verified_rate,
                numerator=verified_fix,
                denominator=total,
                unknown=total == 0,
                confidence="high" if total > 0 else "low",
                basis="measured",
                extra={"fix_verification_coverage_rate": fix_cov_rate},
            ),
        },
    }


def compute_rsi_from_audits(
    audits: list[dict[str, Any]],
    *,
    since_days: float | None = 14.0,
    cwd: str | None = None,
    include_benign_cmds: bool = False,
    status_filter: str | None = None,
    eval_results: dict[str, Any] | list[dict[str, Any]] | None = None,
    require_eval_for_resolved: bool = False,
    logical_requests: Sequence[Mapping[str, Any]] | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
) -> dict[str, Any]:
    """从已归约的单会话 ``audit`` 列表构建 Failure Registry（纯函数，不重复读盘）。"""
    registry: dict[str, dict[str, Any]] = {}
    reviews_by_sid: dict[str, dict[str, Any]] = {}
    created_by_sid: dict[str, str] = {}
    completeness: Counter[str] = Counter()
    versions: Counter[str] = Counter()
    suppressed_cmds = 0
    suppressed_timeout_dups = 0

    for doc in audits:
        sid = doc["session"]["id"]
        created_at = doc["session"].get("created_at")
        if isinstance(created_at, str) and created_at:
            created_by_sid[sid] = created_at
        completeness[str(doc.get("data_completeness") or "unknown")] += 1
        versions[str(doc["session"].get("xsgent_version") or "unknown")] += 1
        reviews_by_sid[sid] = doc.get("review") or {"status": "unreviewed", "entries": []}
        by_reason = doc.get("tools", {}).get("by_reason_code") or {}
        rule_ids_in_doc = {fd["rule_id"] for fd in doc["diagnostics"]["findings"]}

        for fd in doc["diagnostics"]["findings"]:
            rule_id = fd["rule_id"]
            key = f"{rule_id}:{fd['rsi_class']}"
            row = registry.setdefault(
                key,
                {
                    "key": key,
                    "rule_id": rule_id,
                    "label": rule_id,
                    "prefix": None,
                    "rsi_class": fd["rsi_class"],
                    "severity": fd["severity"],
                    "sessions": set(),
                    "occurrences": 0,
                    "summary": fd["summary"],
                    "suggested_fix": fd["suggested_fix"],
                    "breakdown": Counter(),
                    "samples": [],
                    "is_dynamic": True,
                },
            )
            row["sessions"].add(sid)
            row["occurrences"] += int(fd.get("count", 1))
            if rule_id == "R04_EDIT_FRICTION":
                for rc in _EDIT_REASON_CODES:
                    cnt = int(by_reason.get(rc, 0) or 0)
                    if cnt:
                        row["breakdown"][rc] += cnt
            elif rule_id == "R01_CMD_TIMEOUT":
                for ref in fd.get("evidence_refs") or ():
                    prefix = _normalize_cmd_prefix(str(ref).split(":", 1)[-1])
                    if prefix:
                        row["breakdown"][prefix] += 1
            elif rule_id in ("R02_CMD_RETRY_LOOP", "R07_SPILL_RECALL_HIGH", "R09_DEAD_CONTEXT_TAX"):
                for ref in fd.get("evidence_refs") or ():
                    name = (
                        _normalize_cmd_prefix(ref)
                        if rule_id == "R02_CMD_RETRY_LOOP"
                        else str(ref)
                    )
                    if name:
                        row["breakdown"][name] += 1
            elif rule_id == "R11_TOOL_OUTPUT_BLOAT":
                row["breakdown"].update(
                    fd.get("large_output_by_tool") or fd.get("evidence_refs") or ()
                )
            elif rule_id == "R06_CACHE_THRASHING":
                cold_cnt = sum(
                    1
                    for c in doc.get("context_and_cache", {}).get("same_model_cold_starts") or ()
                    if c.get("cause") != "ttl_expiry"
                )
                within_cnt = sum(
                    1
                    for b in doc.get("context_and_cache", {}).get("prefix_breaks") or ()
                    if b.get("scope") == "within_turn"
                )
                if cold_cnt:
                    row["breakdown"]["跨轮异常冷启动"] += cold_cnt
                if within_cnt:
                    row["breakdown"]["同轮前缀变动"] += within_cnt
            elif rule_id == "R13_SILENT_CONTEXT_TRIM":
                ct = (doc.get("context_and_cache") or {}).get("context_trimmed") or {}
                if ct.get("hard_trim_calls"):
                    row["breakdown"]["硬裁剪调用"] += int(ct["hard_trim_calls"])
                if ct.get("hard_shortened_tools_total"):
                    row["breakdown"]["硬缩短工具"] += int(ct["hard_shortened_tools_total"])
                if ct.get("dropped_turns_total"):
                    row["breakdown"]["丢弃轮次"] += int(ct["dropped_turns_total"])
            elif rule_id == "R14_COMPACTION_AMNESIA":
                for ref in fd.get("evidence_refs") or ():
                    if ref:
                        row["breakdown"][str(ref)] += 1
            elif rule_id == "R15_OUTPUT_TRUNCATION":
                by_m = ((doc.get("llm_reliability") or {}).get("finish_reasons") or {}).get(
                    "by_model"
                ) or {}
                for mname, cnts in by_m.items():
                    if isinstance(cnts, dict) and int(cnts.get("length", 0) or 0) > 0:
                        row["breakdown"][str(mname)] += int(cnts["length"])
            elif rule_id == "R16_UNVERIFIED_OR_CHURNING_EDITS":
                oc = doc.get("outcome_and_rework") or {}
                evl = oc.get("edit_verify_loop") or {}
                churn = oc.get("edit_churn") or {}
                unver = max(
                    0,
                    int(evl.get("turns_with_edits", 0) or 0)
                    - int(evl.get("turns_with_edits_verified", 0) or 0),
                )
                if unver:
                    row["breakdown"]["未验证编辑回合"] += unver
                if evl.get("fix_cycles"):
                    row["breakdown"]["修错循环"] += int(evl["fix_cycles"])
                if (churn.get("churn_ratio") or 0) >= 3.0 and (
                    churn.get("gross_lines_changed") or 0
                ) >= 80:
                    row["breakdown"]["高Churn会话"] += 1
            elif rule_id == "R17_FILTER_UNDERREPORT_SUSPECT":
                cs = (doc.get("commands") or {}).get("compaction_stats") or {}
                if cs.get("unrecalled_retry_suspects"):
                    row["breakdown"]["未回读重试嫌疑"] += int(cs["unrecalled_retry_suspects"])
                for rname, rcnt in (cs.get("by_fallback_reason") or {}).items():
                    row["breakdown"][f"回退:{rname}"] += int(rcnt)
            elif rule_id == "R18_USER_STEERING_FRICTION":
                fr = (doc.get("outcome_and_rework") or {}).get("user_friction") or {}
                if fr.get("interjections"):
                    row["breakdown"]["回合插话"] += int(fr["interjections"])
                if fr.get("model_escalations"):
                    row["breakdown"]["模型升级救场"] += int(fr["model_escalations"])
            if len(row["samples"]) < 5:
                row["samples"].append(
                    {"session_id": sid, "evidence": fd.get("evidence_refs", [])[:3]}
                )

        fail_prefixes: Counter[str] = Counter()
        signatures_by_key: dict[str, set[str]] = {}
        for rec in doc["commands"]["records"]:
            if rec.get("status") not in ("failed", "timeout", "denied"):
                continue
            rc = str(rec.get("reason_code") or "NONZERO_EXIT")
            prefix = _normalize_cmd_prefix(rec.get("command_prefix"))
            if not prefix or prefix == "cmd":
                suppressed_cmds += 1
                continue
            if rc == "COMMAND_TIMEOUT" and "R01_CMD_TIMEOUT" in rule_ids_in_doc:
                suppressed_timeout_dups += 1
                continue
            if (
                not include_benign_cmds
                and rc == "NONZERO_EXIT"
                and prefix in BENIGN_NONZERO_PREFIXES
            ):
                suppressed_cmds += 1
                continue
            fail_prefixes[f"{rc}:{prefix}"] += 1
            # B3：保留失败签名指纹（复用 build_signature）供根因聚类与兼容核验
            ec_raw = rec.get("exit_code")
            sig = build_signature(
                prefix,
                exit_code=ec_raw if isinstance(ec_raw, int) else None,
                output=str(
                    rec.get("error_line")
                    or rec.get("output")
                    or rec.get("command_preview")
                    or ""
                ),
                rule=rc,
            )
            signatures_by_key.setdefault(f"{rc}:{prefix}", set()).add(sig.fingerprint())

        for fk, cnt in fail_prefixes.items():
            rc, prefix = fk.split(":", 1)
            key = f"CMD:{rc}:{prefix}"
            row = registry.setdefault(
                key,
                {
                    "key": key,
                    "rule_id": f"CMD_{rc}",
                    "label": f"CMD_{rc} · {prefix}",
                    "prefix": prefix,
                    "rsi_class": "C-filter" if rc == "NONZERO_EXIT" else "C-tool",
                    "severity": "high" if rc == "COMMAND_TIMEOUT" else "medium",
                    "sessions": set(),
                    "occurrences": 0,
                    "summary": f"命令 `{prefix}` 触发 {rc}",
                    "suggested_fix": "审查对应命令摘要规则包、超时设置或项目指纹提示。",
                    "breakdown": Counter(),
                    "samples": [],
                    "is_dynamic": False,
                },
            )
            row["sessions"].add(sid)
            row["occurrences"] += cnt
            row.setdefault("signature_fingerprints", set()).update(
                signatures_by_key.get(f"{rc}:{prefix}", set())
            )
            if len(row["samples"]) < 5:
                row["samples"].append({"session_id": sid, "prefix": prefix})

        for trow in doc.get("tools", {}).get("by_tool") or ():
            if not isinstance(trow, dict):
                continue
            tname = str(trow.get("tool") or "")
            terrs = int(trow.get("errors", 0) or 0)
            if not tname or tname == "run_command" or terrs <= 0:
                continue
            key = f"TOOL:{tname}"
            row = registry.setdefault(
                key,
                {
                    "key": key,
                    "rule_id": "TOOL_ERROR",
                    "label": f"TOOL_ERROR · {tname}",
                    "prefix": tname,
                    "rsi_class": "C-tool",
                    "severity": "medium",
                    "sessions": set(),
                    "occurrences": 0,
                    "summary": f"工具 `{tname}` 执行失败/报错",
                    "suggested_fix": "检查该工具的输入校验、报错文案或内部异常处理。",
                    "breakdown": Counter(),
                    "samples": [],
                    "is_dynamic": False,
                },
            )
            row["sessions"].add(sid)
            row["occurrences"] += terrs
            if len(row["samples"]) < 5:
                row["samples"].append({"session_id": sid, "tool": tname, "errors": terrs})

    skill_progress = skill_window_progress([doc["skills"] for doc in audits])
    valid_skill_sids = [
        doc["session"]["id"] for doc in audits if doc.get("skills", {}).get("exposed")
    ][: skill_progress["required_sessions"]]
    for fd in skill_progress["findings"]:
        key = f"{fd['rule_id']}:{fd['rsi_class']}"
        registry[key] = {
            **fd,
            "key": key,
            "label": fd["rule_id"],
            "prefix": None,
            "sessions": set(valid_skill_sids),
            "occurrences": fd["count"],
            "breakdown": Counter({name: 1 for name in fd.get("evidence_refs") or ()}),
            "samples": [
                {"session_id": sid, "evidence": fd["evidence_refs"][:3]}
                for sid in valid_skill_sids[:5]
            ],
            "is_dynamic": False,
        }

    items: list[dict[str, Any]] = []
    for row in registry.values():
        sess_ids = sorted(row["sessions"])
        sess_count = len(sess_ids)
        priority = _priority_score(row["severity"], sess_count, row["occurrences"])
        breakdown_dict = dict(row["breakdown"].most_common(8))
        if row["is_dynamic"]:
            summary = _summarize_rule(
                row["rule_id"], sess_count, row["occurrences"], row["summary"], row["breakdown"]
            )
        elif row["rule_id"] == "TOOL_ERROR" and row["prefix"]:
            summary = (
                f"{sess_count} 个会话中工具 `{row['prefix']}` 执行失败/报错"
                f"共 {row['occurrences']} 次"
            )
        elif row["prefix"]:
            summary = (
                f"{sess_count} 个会话中命令 `{row['prefix']}` 触发 "
                f"{row['rule_id'].removeprefix('CMD_')} 共 {row['occurrences']} 次"
            )
        else:
            summary = row["summary"]
        review_state = _review_state_for_sessions(
            [reviews_by_sid[sid] for sid in sess_ids if sid in reviews_by_sid],
            eval_results=eval_results,
            require_eval_for_resolved=require_eval_for_resolved,
            session_created_at={
                sid: created_by_sid[sid] for sid in sess_ids if sid in created_by_sid
            },
        )
        if status_filter and status_filter != "all" and review_state["status"] != status_filter:
            continue
        items.append(
            {
                "key": row["key"],
                "rule_id": row["rule_id"],
                "label": row["label"],
                "prefix": row["prefix"],
                "rsi_class": row["rsi_class"],
                "severity": row["severity"],
                "affected_sessions": sess_count,
                "occurrences": row["occurrences"],
                "priority_score": priority,
                "summary": summary,
                "suggested_fix": row["suggested_fix"],
                "breakdown": breakdown_dict,
                "review_status": review_state["status"],
                "verification_state": review_state["verification_state"],
                "verification_note": review_state["verification_note"],
                "review_summary": review_state,
                "samples": row["samples"],
            }
        )
    items.sort(
        key=lambda x: (
            1 if x.get("severity") == "info" else 0,
            -x["priority_score"],
            -x["affected_sessions"],
            -x["occurrences"],
        )
    )
    root_cause_board = build_root_cause_board(audits)
    cost_leaderboard = build_cost_leaderboard(
        audits,
        logical_requests=logical_requests,
        prices=prices,
        page=1,
        page_size=10,
    )
    lifecycle = {
        **_compute_lifecycle_metrics(items),
        "definition_version": DEFINITION_VERSION,
    }
    return {
        "schema_version": "1.1",
        "definition_version": DEFINITION_VERSION,
        "trend_comparability": {
            "policy": TREND_BREAK_POLICY,
            "definition_version": DEFINITION_VERSION,
            "comparison": compare_definition_versions(
                DEFINITION_VERSION, DEFINITION_VERSION
            ),
        },
        "since_days": since_days,
        "cwd": cwd,
        "sessions_scanned": len(audits),
        "cancellations": summarize_cancellations(audits),
        "cancellation_attribution": attribute_cancellations(audits),
        "completeness": dict(completeness),
        "versions": dict(versions),
        "skill_window": {
            "valid_sessions": skill_progress["valid_sessions"],
            "available_sessions": skill_progress["available_sessions"],
            "required_sessions": skill_progress["required_sessions"],
        },
        "suppressed_commands": suppressed_cmds,
        "suppressed_timeout_dups": suppressed_timeout_dups,
        "include_benign_cmds": include_benign_cmds,
        "rsi_lifecycle_metrics": lifecycle,
        "failure_registry": items,
        "root_cause_board": root_cause_board,
        "cost_leaderboard": cost_leaderboard,
    }


def build_rsi_report(
    store: SessionStore,
    *,
    until: datetime | None = None,
    since_days: float | None = 14.0,
    cwd: Path | None = None,
    include_benign_cmds: bool = False,
    status_filter: str | None = None,
    eval_results: dict[str, Any] | list[dict[str, Any]] | None = None,
    require_eval_for_resolved: bool = False,
    prices: Mapping[str, ModelPrice] | None = None,
) -> dict[str, Any]:
    """跨会话聚合失败登记表（Failure Registry），按降噪后 ROI 优先级排序。"""
    from xsgent.app.audit.aggregator import build_session_audit

    end = (until or datetime.now().astimezone()).timestamp()
    start = (
        end - timedelta(days=since_days).total_seconds()
        if since_days is not None
        else float("-inf")
    )
    window = (start, end) if since_days is not None or until is not None else None
    cwd_key = str(cwd.resolve()) if cwd is not None else None
    prices = effective_model_prices() if prices is None else dict(prices)
    audits: list[dict[str, Any]] = []
    logical_requests: list[dict[str, Any]] = []
    # UI 会话列表隐藏子代理，RSI 按原始会话 ID 独立审计，父端仅用于关联。
    for sid in store.list_ids():
        try:
            source_events = store.read_events(sid)
            doc = build_session_audit(
                store, sid, window=window, prices=prices, source_events=source_events,
                include_sidecars=True,
            )
            session = doc["session"]
            if (
                cwd_key is not None
                and not session.get("remote")
                and str(Path(session["cwd"]).resolve()) != cwd_key
            ):
                continue
            audits.append(doc)
            with contextlib.suppress(SessionError, OSError):
                logical_requests.extend(
                    extract_logical_requests(sid, window_events(source_events, window))
                )
        except (SessionError, OSError):
            continue
    report = compute_rsi_from_audits(
        audits,
        since_days=since_days,
        cwd=cwd_key,
        include_benign_cmds=include_benign_cmds,
        status_filter=status_filter,
        eval_results=eval_results,
        require_eval_for_resolved=require_eval_for_resolved,
        logical_requests=logical_requests,
        prices=prices,
    )
    if window is not None:
        report["window"] = {
            "start": datetime.fromtimestamp(start).astimezone().isoformat()
            if since_days is not None
            else None,
            "end_exclusive": datetime.fromtimestamp(end).astimezone().isoformat(),
        }
    return report


def format_rsi_markdown(report: dict[str, Any]) -> str:
    since = report["since_days"]
    window = f"近 {since:g} 天" if since else "全部"
    comp = report.get("completeness") or {}
    full_n = comp.get("full", 0)
    legacy_n = comp.get("partial (legacy)", 0)
    sw = report.get("skill_window") or {}
    lc = report.get("rsi_lifecycle_metrics") or {}
    lines = [
        "# RSI Harness 失败登记表（Failure Registry）",
        "",
        f"- 扫描会话数：{report['sessions_scanned']}（full: {full_n} / legacy: {legacy_n}）",
        f"- 时间窗口：{window}",
    ]
    if bounds := report.get("window"):
        lines.append(f"- 事件范围：[{bounds['start'] or '不限'}, {bounds['end_exclusive']})")
    if cancels := report.get("cancellations"):
        details = "、".join(f"{k} {v}" for k, v in cancels["by_reason"].items())
        lines.append(f"- 取消回合：{cancels['total']}（{details or '无'}）")
    if sw:
        lines.append(
            f"- Skill 暴露税窗口：{sw.get('valid_sessions', 0)}/"
            f"{sw.get('required_sessions', 30)} 个有效会话"
        )
    if lc:
        eval_rate = lc.get("with_eval_task_rate")
        ver_rate = lc.get("verified_fix_rate")
        lines.append(
            f"- 回归闭环：聚类 {lc.get('total_clusters', 0)}，"
            f"关联 eval 率 {eval_rate if eval_rate is not None else '—'}，"
            f"回归验证通过率 {ver_rate if ver_rate is not None else '—'}，"
            f"reopened={lc.get('reopened_count', 0)}，flagged={lc.get('flagged_count', 0)}"
        )
    sup = report.get("suppressed_commands", 0)
    sup_to = report.get("suppressed_timeout_dups", 0)
    if sup or sup_to:
        lines.append(f"- 已降噪：良性/无效命令 {sup} 次，与 R01 重复的超时记录 {sup_to} 次")
    lines.append("")
    items = report["failure_registry"]
    if not items:
        lines.append("暂未发现可聚类的问题。")
    else:
        lines.extend(
            [
                "| 优先级 | 类别 | 规则/前缀 | 状态 | 影响会话 | 次数 | 问题与建议 |",
                "|---:|---|---|---|---:|---:|---|",
            ]
        )
        for item in items[:25]:
            label = item.get("label") or item["rule_id"]
            status = item.get("review_status") or "unreviewed"
            vnote = item.get("verification_note")
            status_cell = f"`{status}`（{vnote}）" if vnote else f"`{status}`"
            lines.append(
                f"| {item['priority_score']} | `{item['rsi_class']}` | `{label}` | {status_cell} | "
                f"{item['affected_sessions']} | {item['occurrences']} | "
                f"{item['summary']}（建议：{item['suggested_fix']}） |"
            )
    lines.extend(_format_root_cause_and_cost(report))
    return "\n".join(lines)


def _format_root_cause_and_cost(report: dict[str, Any]) -> list[str]:
    """渲染根因频次榜与分页成本榜（新指标带 definition_version）。"""
    lines: list[str] = []
    version = report.get("definition_version") or DEFINITION_VERSION
    root_rows = report.get("root_cause_board") or []
    lines.extend(["", f"## 根因频次榜（definition_version={version}）"])
    if root_rows:
        lines.extend(
            [
                "| 排名 | 根因 | 次数 | 多症状 | 已恢复 | 恢复尝试 | 未归因 |",
                "|---:|---|---:|---:|---:|---:|---:|",
            ]
        )
        for row in root_rows[:15]:
            lines.append(
                f"| {row['rank']} | `{row['label']}` | {row['occurrences']} | "
                f"{row['symptom_count']} | {row['recovered_occurrences']} | "
                f"{row['recovery_attempts']} | {row['unattributed_occurrences']} |"
            )
    else:
        lines.append("暂无根因聚类。")
    cost = report.get("cost_leaderboard") or {}
    cost_items = cost.get("items") or []
    lines.extend(
        [
            "",
            f"## 成本榜（分页 {cost.get('page', 1)}/{cost.get('total_pages', 1)}"
            f"，view={cost.get('view', 'with_subtree')}，"
            f"definition_version={cost.get('definition_version', version)}）",
        ]
    )
    if cost_items:
        lines.extend(
            [
                "| 主因 | 未缓存输入 | 输出 | 累计耗时ms | 影响任务 | 证据质量 | 可复用 | 次因 |",
                "|---|---:|---:|---:|---:|---|---|---|",
            ]
        )
        for row in cost_items:
            secondary = "、".join(
                f"{s['cause']}×{s['requests']}" for s in (row.get("secondary_causes") or [])
            )
            quality = row.get("evidence_quality") or {}
            lines.append(
                f"| `{row['primary_cause']}` | {row['uncached_input_tokens']} | "
                f"{row['output_tokens']} | {row['duration_ms_total']} | "
                f"{row['affected_tasks']} | {quality.get('basis', 'unknown')} | "
                f"{row.get('reuse_status', 'not_reusable')} | {secondary or '—'} |"
            )
    else:
        lines.append("暂无成本样本（字符估算不计入实际 Token）。")
    return lines
