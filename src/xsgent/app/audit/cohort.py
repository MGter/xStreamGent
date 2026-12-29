"""Harness 改动前后 Cohort 对比分析（设计 0013 §2.3(3)）。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionError, SessionStore
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.economics import effective_model_prices
from xsgent.config import ModelPrice

_LOW_SAMPLE_THRESHOLD = 3


def _summarize_cohort(audits: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(audits)
    health_scores: list[float] = []
    active_ms_vals: list[float] = []
    tokens_vals: list[float] = []
    prompt_total = 0
    cached_total = 0
    cmd_total = 0
    cmd_failed = 0
    tool_total = 0
    tool_errors = 0

    turns_edits = 0
    turns_verified = 0
    first_pass_ok = 0
    gross_lines = 0
    net_lines = 0
    has_net = False

    reread_pre = 0
    reread_hits = 0
    files_read = 0
    files_used = 0
    compacted_cnt = 0
    recalled_cnt = 0
    raw_chars = 0
    comp_chars = 0

    retry_sum = 0
    length_trunc_sum = 0
    interjections_sum = 0
    unexpected_cold_sum = 0
    rule_sessions: Counter[str] = Counter()

    for doc in audits:
        raw_hs = (doc.get("diagnostics") or {}).get("health_score")
        if isinstance(raw_hs, int | float) and not isinstance(raw_hs, bool):
            health_scores.append(float(raw_hs))
        am = (doc.get("timing") or {}).get("active_ms")
        if isinstance(am, int | float):
            active_ms_vals.append(float(am))
        tc = doc.get("tokens_and_cost") or {}
        tokens_vals.append(float((tc.get("combined") or {}).get("total_tokens", 0) or 0))
        prompt_total += int((tc.get("main") or {}).get("prompt_tokens", 0) or 0)
        cached_total += int((tc.get("main") or {}).get("cached_tokens", 0) or 0)

        cmds = doc.get("commands") or {}
        cmd_total += int(cmds.get("total", 0) or 0)
        cmd_failed += int(cmds.get("failed", 0) or 0) + int(cmds.get("timeout", 0) or 0)
        tools = doc.get("tools") or {}
        tool_total += int(tools.get("total", 0) or 0)
        tool_errors += int(tools.get("errors", 0) or 0)

        oc = doc.get("outcome_and_rework") or {}
        evl = oc.get("edit_verify_loop") or {}
        turns_edits += int(evl.get("turns_with_edits", 0) or 0)
        turns_verified += int(evl.get("turns_with_edits_verified", 0) or 0)
        first_pass_ok += int(evl.get("first_pass_verify_ok", 0) or 0)
        churn = oc.get("edit_churn") or {}
        gross_lines += int(churn.get("gross_lines_changed", 0) or 0)
        if churn.get("net_lines_changed") is not None:
            has_net = True
            net_lines += int(churn["net_lines_changed"])
        fr = oc.get("user_friction") or {}
        interjections_sum += int(fr.get("interjections", 0) or 0)

        ctx = doc.get("context_and_cache") or {}
        unexpected_cold_sum += int(ctx.get("unexpected_cold_starts_count", 0) or 0)
        pcr = ctx.get("post_compaction_reread") or {}
        reread_pre += int(pcr.get("pre_files", 0) or 0)
        reread_hits += int(pcr.get("reread_files", 0) or 0)
        re_d = ctx.get("read_efficiency") or {}
        files_read += int(re_d.get("files_read", 0) or 0)
        files_used += int(re_d.get("files_used", 0) or 0)

        cs = cmds.get("compaction_stats") or {}
        compacted_cnt += int(cs.get("compacted_count", 0) or 0)
        recalled_cnt += int(cs.get("recalled_count", 0) or 0)
        raw_chars += int(cs.get("raw_chars_total", 0) or 0)
        comp_chars += int(cs.get("compacted_chars_total", 0) or 0)

        lr = doc.get("llm_reliability") or {}
        retry_sum += int((lr.get("retries") or {}).get("total_retry_count", 0) or 0)
        length_trunc_sum += int(
            (lr.get("finish_reasons") or {}).get("length_truncations", 0) or 0
        )

        seen_rules = {
            str(fd.get("rule_id"))
            for fd in (doc.get("diagnostics") or {}).get("findings") or ()
            if isinstance(fd, dict) and fd.get("rule_id")
        }
        for rid in seen_rules:
            rule_sessions[rid] += 1

    wasted_read = max(0, files_read - files_used)
    return {
        "session_count": n,
        "metrics": {
            "health_score_avg": (
                round(sum(health_scores) / len(health_scores), 1) if health_scores else None
            ),
            "avg_active_ms": (
                round(sum(active_ms_vals) / len(active_ms_vals)) if active_ms_vals else None
            ),
            "avg_tokens": (
                round(sum(tokens_vals) / len(tokens_vals)) if tokens_vals else None
            ),
            "cache_hit_rate": round(cached_total / prompt_total, 4) if prompt_total else None,
            "cmd_fail_rate": round(cmd_failed / cmd_total, 4) if cmd_total else None,
            "tool_error_rate": round(tool_errors / tool_total, 4) if tool_total else None,
            "verify_coverage_rate": (
                round(turns_verified / turns_edits, 4) if turns_edits else None
            ),
            "first_pass_verify_rate": (
                round(first_pass_ok / turns_verified, 4) if turns_verified else None
            ),
            "churn_ratio": (
                round(gross_lines / net_lines, 2) if has_net and net_lines > 0 else None
            ),
            "post_compaction_reread_rate": (
                round(reread_hits / reread_pre, 4) if reread_pre else None
            ),
            "wasted_read_rate": round(wasted_read / files_read, 4) if files_read else None,
            "spill_recall_rate": (
                round(recalled_cnt / compacted_cnt, 4) if compacted_cnt else None
            ),
            "compression_ratio": round(comp_chars / raw_chars, 4) if raw_chars else None,
            "retry_count_avg": round(retry_sum / n, 2) if n else None,
            "length_truncations_total": length_trunc_sum if n else None,
            "interjections_avg": round(interjections_sum / n, 2) if n else None,
            "unexpected_cold_starts_avg": round(unexpected_cold_sum / n, 2) if n else None,
        },
        "rule_sessions": dict(rule_sessions),
    }


# (key, label, unit, higher_is_better)
_METRIC_SPECS: tuple[tuple[str, str, str, bool], ...] = (
    ("health_score_avg", "健康评分", "score", True),
    ("avg_active_ms", "平均主动耗时", "ms", False),
    ("avg_tokens", "平均总 Token", "tok", False),
    ("cache_hit_rate", "缓存命中率", "pct", True),
    ("cmd_fail_rate", "命令失败率", "pct", False),
    ("tool_error_rate", "工具错误率", "pct", False),
    ("verify_coverage_rate", "编辑验证覆盖率", "pct", True),
    ("first_pass_verify_rate", "首次验证通过率", "pct", True),
    ("churn_ratio", "返工比 Churn", "ratio", False),
    ("post_compaction_reread_rate", "压缩后重读率", "pct", False),
    ("wasted_read_rate", "未消费读取率", "pct", False),
    ("spill_recall_rate", "精简回读率", "pct", False),
    ("compression_ratio", "日志压缩比", "ratio", False),
    ("retry_count_avg", "平均重试次数", "num", False),
    ("length_truncations_total", "输出截断总数", "int", False),
    ("interjections_avg", "平均插话次数", "num", False),
    ("unexpected_cold_starts_avg", "异常冷启动均值", "num", False),
)


def compare_cohorts(
    before_audits: list[dict[str, Any]],
    after_audits: list[dict[str, Any]],
    *,
    before_label: str = "before",
    after_label: str = "after",
) -> dict[str, Any]:
    """比较前后两组单会话审计文档，返回指标 Delta、样本提醒与 Top Findings 变化。"""
    before = _summarize_cohort(before_audits)
    after = _summarize_cohort(after_audits)

    comparisons: list[dict[str, Any]] = []
    for key, label, unit, higher_better in _METRIC_SPECS:
        bv = before["metrics"].get(key)
        av = after["metrics"].get(key)
        delta: float | None = None
        rel_pct: float | None = None
        direction = "unknown"
        if isinstance(bv, int | float) and isinstance(av, int | float):
            delta = round(float(av) - float(bv), 4)
            if bv != 0:
                rel_pct = round((float(av) - float(bv)) / abs(float(bv)) * 100, 1)
            if delta == 0:
                direction = "flat"
            elif (delta > 0 and higher_better) or (delta < 0 and not higher_better):
                direction = "improved"
            else:
                direction = "regressed"
        comparisons.append(
            {
                "key": key,
                "label": label,
                "unit": unit,
                "higher_is_better": higher_better,
                "before": bv,
                "after": av,
                "delta": delta,
                "rel_pct": rel_pct,
                "direction": direction,
            }
        )

    bn = before["session_count"]
    an = after["session_count"]
    all_rules = sorted(set(before["rule_sessions"]) | set(after["rule_sessions"]))
    findings_delta: list[dict[str, Any]] = []
    for rid in all_rules:
        bs = int(before["rule_sessions"].get(rid, 0))
        a_s = int(after["rule_sessions"].get(rid, 0))
        br: float | None = round(bs / bn, 4) if bn else None
        ar: float | None = round(a_s / an, 4) if an else None
        dr: float | None = round(ar - br, 4) if (br is not None and ar is not None) else None
        findings_delta.append(
            {
                "rule_id": rid,
                "before_sessions": bs,
                "after_sessions": a_s,
                "before_rate": br,
                "after_rate": ar,
                "delta_rate": dr,
            }
        )
    findings_delta.sort(
        key=lambda x: (
            -abs(x["delta_rate"] or 0.0),
            -abs(x["after_sessions"] - x["before_sessions"]),
            x["rule_id"],
        )
    )

    warnings: list[str] = []
    if bn < _LOW_SAMPLE_THRESHOLD:
        warnings.append(f"Before 样本量较少（{bn} < {_LOW_SAMPLE_THRESHOLD}），结论仅供参考。")
    if an < _LOW_SAMPLE_THRESHOLD:
        warnings.append(f"After 样本量较少（{an} < {_LOW_SAMPLE_THRESHOLD}），结论仅供参考。")

    return {
        "schema_version": "1.2",
        "before_label": before_label,
        "after_label": after_label,
        "before_count": bn,
        "after_count": an,
        "low_sample": bn < _LOW_SAMPLE_THRESHOLD or an < _LOW_SAMPLE_THRESHOLD,
        "warnings": warnings,
        "before": before["metrics"],
        "after": after["metrics"],
        "metrics": comparisons,
        "findings_delta": findings_delta,
    }


def _match_commit(sha: str | None, target: str) -> bool:
    if not sha or not target:
        return False
    return sha.lower().startswith(target.lower())


def build_cohort_comparison(
    store: SessionStore,
    *,
    split_date: str | None = None,
    from_commit: str | None = None,
    to_commit: str | None = None,
    from_version: str | None = None,
    to_version: str | None = None,
    since_days: float | None = None,
    cwd: Path | None = None,
    model: str | None = None,
    archetype: str | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
) -> dict[str, Any]:
    """从 SessionStore 筛选并切分前后两个 Cohort，输出对比报告。"""
    if not any([split_date, from_commit, to_commit, from_version, to_version]):
        raise ValueError(
            "至少需要指定 split_date、from_commit/to_commit 或 from_version/to_version 之一"
        )

    cutoff = (
        (datetime.now().astimezone() - timedelta(days=since_days)).timestamp()
        if since_days is not None
        else None
    )
    cwd_key = str(cwd.resolve()) if cwd is not None else None

    prices = effective_model_prices() if prices is None else dict(prices)
    audits: list[dict[str, Any]] = []
    for summary in store.list_sessions(
        include_archived=True, since_mtime=cutoff, include_temp=True
    ):
        if (
            cwd_key is not None
            and summary.remote is None
            and str(Path(summary.cwd).resolve()) != cwd_key
        ):
            continue
        try:
            doc = build_session_audit(store, summary.id, prices=prices)
        except (SessionError, OSError):
            continue
        if archetype and archetype != "all" and doc["session"].get("task_archetype") != archetype:
            continue
        if model and model != "all":
            sess_model = doc["session"].get("model")
            by_m = (doc.get("tokens_and_cost") or {}).get("by_model") or {}
            if sess_model != model and model not in by_m:
                continue
        audits.append(doc)

    before_audits: list[dict[str, Any]] = []
    after_audits: list[dict[str, Any]] = []
    if split_date:
        before_label = f"<{split_date}"
        after_label = f">={split_date}"
        mode = "split_date"
        for doc in audits:
            day = str((doc.get("session") or {}).get("created_at") or "")[:10]
            if not day:
                continue
            if day < split_date:
                before_audits.append(doc)
            else:
                after_audits.append(doc)
    elif from_commit or to_commit:
        mode = "commit"
        before_label = from_commit or f"!= {to_commit}"
        after_label = to_commit or f"!= {from_commit}"
        for doc in audits:
            sha = (doc.get("session") or {}).get("harness_git_sha")
            if from_commit and to_commit:
                if _match_commit(sha, from_commit):
                    before_audits.append(doc)
                elif _match_commit(sha, to_commit):
                    after_audits.append(doc)
            elif to_commit:
                if _match_commit(sha, to_commit):
                    after_audits.append(doc)
                else:
                    before_audits.append(doc)
            elif from_commit:
                if _match_commit(sha, from_commit):
                    before_audits.append(doc)
                else:
                    after_audits.append(doc)
    else:
        mode = "version"
        before_label = from_version or f"!= {to_version}"
        after_label = to_version or f"!= {from_version}"
        for doc in audits:
            ver = str((doc.get("session") or {}).get("xsgent_version") or "")
            if from_version and to_version:
                if ver == from_version:
                    before_audits.append(doc)
                elif ver == to_version:
                    after_audits.append(doc)
            elif to_version:
                if ver == to_version:
                    after_audits.append(doc)
                else:
                    before_audits.append(doc)
            elif from_version:
                if ver == from_version:
                    before_audits.append(doc)
                else:
                    after_audits.append(doc)

    report = compare_cohorts(
        before_audits,
        after_audits,
        before_label=before_label,
        after_label=after_label,
    )
    report["mode"] = mode
    report["scope"] = {
        "since_days": since_days,
        "cwd": cwd_key,
        "model": model,
        "archetype": archetype,
        "split_date": split_date,
        "from_commit": from_commit,
        "to_commit": to_commit,
        "from_version": from_version,
        "to_version": to_version,
        "sessions_scanned": len(audits),
    }
    return report


def _fmt_val(val: float | int | None, unit: str) -> str:
    if val is None:
        return "-"
    if unit == "pct":
        return f"{val * 100:.1f}%"
    if unit == "ms":
        return f"{val / 1000:.1f}s"
    if unit == "tok":
        return f"{val:,.0f}"
    if unit == "ratio":
        return f"{val:.2f}x"
    if unit == "int":
        return f"{int(val)}"
    if unit == "score":
        return f"{val:.1f}"
    return f"{val:.2f}"


def _fmt_delta(item: dict[str, Any]) -> str:
    d = item.get("delta")
    if d is None:
        return "-"
    unit = item["unit"]
    rel = item.get("rel_pct")
    mark = {"improved": "✓", "regressed": "!", "flat": "="}.get(item["direction"], "")
    if unit == "pct":
        base = f"{d * 100:+.1f}pp"
    elif unit == "ms":
        base = f"{d / 1000:+.1f}s"
    elif unit == "tok":
        base = f"{d:+,.0f}"
    elif unit == "ratio":
        base = f"{d:+.2f}x"
    elif unit == "int":
        base = f"{int(d):+d}"
    else:
        base = f"{d:+.2f}"
    rel_s = f" ({rel:+.1f}%)" if rel is not None and unit != "pct" else ""
    return f"{base}{rel_s} {mark}".rstrip()


def format_cohort_text(report: dict[str, Any]) -> str:
    """格式化 Cohort 对比文本表。"""
    lines = [
        f"Cohort 对比：{report['before_label']} (n={report['before_count']})"
        f" → {report['after_label']} (n={report['after_count']})",
    ]
    for w in report.get("warnings") or ():
        lines.append(f"  [提示] {w}")
    lines.append("")
    header = f"{'指标':<18}{'Before':>12}{'After':>12}{'Delta':>22}"
    lines.extend([header, "-" * len(header)])
    for item in report.get("metrics") or ():
        lines.append(
            f"{item['label']:<18}"
            f"{_fmt_val(item['before'], item['unit']):>12}"
            f"{_fmt_val(item['after'], item['unit']):>12}"
            f"{_fmt_delta(item):>22}"
        )
    fdelta = report.get("findings_delta") or ()
    if fdelta:
        lines.extend(["", "Top Findings 命中率变化："])
        for row in fdelta[:10]:
            br_s = f"{row['before_rate'] * 100:.0f}%" if row.get("before_rate") is not None else "—"
            ar_s = f"{row['after_rate'] * 100:.0f}%" if row.get("after_rate") is not None else "—"
            dr_s = (
                f"{row['delta_rate'] * 100:+.0f}pp" if row.get("delta_rate") is not None else "—"
            )
            lines.append(
                f"  - {row['rule_id']:<34} "
                f"{row['before_sessions']}/{report['before_count']} ({br_s}) "
                f"→ {row['after_sessions']}/{report['after_count']} ({ar_s}) "
                f"({dr_s})"
            )
    return "\n".join(lines)
