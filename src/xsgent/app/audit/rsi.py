"""跨会话 RSI Failure Registry 聚类与优先级排序（设计 0010 §9.1）。"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionError, SessionStore
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.sensors import SKILL_WINDOW, evaluate_skill_window


def build_rsi_report(
    store: SessionStore,
    *,
    since_days: float | None = 14.0,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """跨会话聚合失败登记表（Failure Registry），按 ROI 优先级排序。"""
    cutoff = (
        (datetime.now().astimezone() - timedelta(days=since_days)).timestamp()
        if since_days is not None
        else None
    )
    cwd_key = str(cwd.resolve()) if cwd is not None else None

    registry: dict[str, dict[str, Any]] = {}
    window: dict[str, dict[str, Any]] = {}
    scanned = 0
    for summary in store.list_sessions(include_archived=True):
        if cutoff is not None and summary.modified_at < cutoff:
            continue
        if (
            cwd_key is not None
            and summary.remote is None
            and str(Path(summary.cwd).resolve()) != cwd_key
        ):
            continue
        try:
            doc = build_session_audit(store, summary.id)
        except (SessionError, OSError):
            continue
        scanned += 1
        sid = doc["session"]["id"]

        if len(window) < SKILL_WINDOW:
            window[sid] = doc["skills"]

        for fd in doc["diagnostics"]["findings"]:
            key = f"{fd['rule_id']}:{fd['rsi_class']}"
            row = registry.setdefault(
                key,
                {
                    "key": key,
                    "rule_id": fd["rule_id"],
                    "rsi_class": fd["rsi_class"],
                    "severity": fd["severity"],
                    "sessions": set(),
                    "occurrences": 0,
                    "summary": fd["summary"],
                    "suggested_fix": fd["suggested_fix"],
                    "samples": [],
                },
            )
            row["sessions"].add(sid)
            row["occurrences"] += int(fd.get("count", 1))
            if len(row["samples"]) < 5:
                row["samples"].append(
                    {"session_id": sid, "evidence": fd.get("evidence_refs", [])[:3]}
                )

        # 命令失败前缀额外聚类
        fail_prefixes: Counter[str] = Counter()
        for rec in doc["commands"]["records"]:
            if rec.get("status") in ("failed", "timeout", "denied"):
                fail_prefixes[f"{rec.get('reason_code')}:{rec.get('command_prefix')}"] += 1
        for fk, cnt in fail_prefixes.items():
            rc, prefix = fk.split(":", 1)
            key = f"CMD:{rc}:{prefix}"
            row = registry.setdefault(
                key,
                {
                    "key": key,
                    "rule_id": f"CMD_{rc}",
                    "rsi_class": "C-filter" if rc == "NONZERO_EXIT" else "C-tool",
                    "severity": "high" if rc == "COMMAND_TIMEOUT" else "medium",
                    "sessions": set(),
                    "occurrences": 0,
                    "summary": f"命令 `{prefix}` 触发 {rc}",
                    "suggested_fix": "审查对应命令摘要规则包、超时设置或项目指纹提示。",
                    "samples": [],
                },
            )
            row["sessions"].add(sid)
            row["occurrences"] += cnt
            if len(row["samples"]) < 5:
                row["samples"].append({"session_id": sid, "prefix": prefix})

    for fd in evaluate_skill_window(list(window.values())):
        key = f"{fd['rule_id']}:{fd['rsi_class']}"
        registry[key] = {
            **fd,
            "key": key,
            "sessions": set(window),
            "occurrences": fd["count"],
            "samples": [
                {"session_id": sid, "evidence": fd["evidence_refs"][:3]} for sid in list(window)[:5]
            ],
        }

    sev_weight = {"high": 3.0, "medium": 2.0, "low": 1.0}
    items: list[dict[str, Any]] = []
    for row in registry.values():
        sess_count = len(row["sessions"])
        priority = round(sess_count * row["occurrences"] * sev_weight.get(row["severity"], 1.0), 1)
        items.append(
            {
                "key": row["key"],
                "rule_id": row["rule_id"],
                "rsi_class": row["rsi_class"],
                "severity": row["severity"],
                "affected_sessions": sess_count,
                "occurrences": row["occurrences"],
                "priority_score": priority,
                "summary": row["summary"],
                "suggested_fix": row["suggested_fix"],
                "samples": row["samples"],
            }
        )
    items.sort(key=lambda x: (-x["priority_score"], -x["occurrences"]))
    return {
        "schema_version": "1.0",
        "since_days": since_days,
        "cwd": cwd_key,
        "sessions_scanned": scanned,
        "failure_registry": items,
    }


def format_rsi_markdown(report: dict[str, Any]) -> str:
    since = report["since_days"]
    window = f"近 {since:g} 天" if since else "全部"
    lines = [
        "# RSI Harness 失败登记表（Failure Registry）",
        "",
        f"- 扫描会话数：{report['sessions_scanned']}",
        f"- 时间窗口：{window}",
        "",
    ]
    items = report["failure_registry"]
    if not items:
        lines.append("暂未发现可聚类的问题。")
        return "\n".join(lines)
    lines.extend(
        [
            "| 优先级 | 类别 | 规则/原因 | 影响会话 | 次数 | 问题与建议 |",
            "|---:|---|---|---:|---:|---|",
        ]
    )
    for item in items[:25]:
        lines.append(
            f"| {item['priority_score']} | `{item['rsi_class']}` | `{item['rule_id']}` | "
            f"{item['affected_sessions']} | {item['occurrences']} | "
            f"{item['summary']}（建议：{item['suggested_fix']}） |"
        )
    return "\n".join(lines)
