"""设计 0030 §5 P1-3b：交付验证门禁纯规则（L1）。

校验最后有效修改后的报告、作用域、工作树版本和必跑项；明确宣称通过但失败、仍在运行、
旧版报告或范围不符时阻止发布成功状态，并允许诚实交付“未验证/失败及原因”。
纯问答、无需验证的文档与用户明确不运行的情形单列。规则不依赖自然语言匹配单独阻断。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

DOC_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".rst", ".adoc"})
_FAILED_STATUSES = frozenset({"failed", "error"})
_RUNNING_STATUSES = frozenset({"running", "pending", "queued", "in_progress"})


def _all_docs(paths: Sequence[str]) -> bool:
    return bool(paths) and all(
        any(str(p).lower().endswith(suffix) for suffix in DOC_SUFFIXES) for p in paths
    )


def evaluate_delivery_gate(
    *,
    claim_kind: str | None,
    saw_edit: bool,
    reports: Sequence[Mapping[str, Any]],
    changed_paths: Sequence[str] = (),
    workspace_version: str = "",
    last_edit_at: float | None = None,
    required_checks: Sequence[str] = (),
    explicit_skip_reason: str | None = None,
    pure_qa: bool | None = None,
) -> dict[str, Any]:
    """评估交付门禁，返回 decision/state/reasons/honest_message/report_refs。"""
    report_refs = [
        str(r.get("report_id")) for r in reports if isinstance(r, Mapping) and r.get("report_id")
    ][:5]
    paths = [str(p) for p in changed_paths if str(p).strip()]
    # 单列不适用场景：用户明确不运行、纯问答、仅文档改动
    if explicit_skip_reason:
        return _result("not_applicable", "not_required", ["user_explicit_skip"], report_refs)
    is_pure_qa = (not saw_edit and not paths) if pure_qa is None else pure_qa
    if is_pure_qa:
        return _result("not_applicable", "not_required", ["pure_qa"], report_refs)
    if _all_docs(paths):
        return _result("not_applicable", "not_required", ["docs_only"], report_refs)
    if claim_kind is None:
        return _result("no_claim", "unverified", ["no_claim"], report_refs)

    valid_reports = [r for r in reports if isinstance(r, Mapping)]
    if not valid_reports:
        return _result(
            "block_success",
            "unverified",
            ["no_verification_report"],
            report_refs,
            honest="未验证：本次修改后没有验证报告，请诚实交付“未验证”及原因。",
        )
    latest = valid_reports[-1]
    status = str(latest.get("status") or "").lower()
    reasons: list[str] = []
    if status in _RUNNING_STATUSES:
        reasons.append("verification_running")
    elif status in _FAILED_STATUSES:
        reasons.append("verification_failed")
    elif status != "passed":
        reasons.append("verification_unknown")
    if status == "passed":
        # 作用域：报告记录的改动文件必须覆盖当前改动
        report_files = latest.get("changed_files")
        if report_files is not None:
            covered = {str(p) for p in report_files}
            if any(p not in covered for p in paths):
                reasons.append("scope_mismatch")
        elif paths:
            reasons.append("missing_scope_evidence")
        # 工作树版本：必须与当前版本一致
        report_version = str(latest.get("workspace_version") or "")
        if report_version:
            if workspace_version and report_version != workspace_version:
                reasons.append("version_mismatch")
        elif workspace_version:
            reasons.append("missing_version_evidence")
        # 最后有效修改后的报告：报告时间不得早于最后编辑时间
        report_at = latest.get("at")
        report_ts: float | None = None
        if isinstance(report_at, int | float):
            report_ts = float(report_at)
        elif isinstance(report_at, str) and report_at.strip():
            try:
                from datetime import datetime

                report_ts = datetime.fromisoformat(report_at).timestamp()
            except ValueError:
                report_ts = None
        if last_edit_at is not None and report_ts is not None and report_ts < last_edit_at:
            reasons.append("stale_report")
        # 必跑项：报告工具必须覆盖要求的检查
        report_tool = str(latest.get("tool") or "").lower()
        tool_list = {report_tool} if report_tool else set()
        if isinstance(latest.get("tools"), (list, tuple)):
            tool_list.update(str(t).lower() for t in latest["tools"])
        missing = [c for c in required_checks if str(c).lower() not in tool_list]
        if missing:
            reasons.append("missing_required_checks")
    if reasons:
        state = _state_for(reasons)
        return _result(
            "block_success",
            state,
            reasons,
            report_refs,
            honest=_honest_message(state, reasons),
        )
    return _result("publish", "passed", [], report_refs)


def _state_for(reasons: Sequence[str]) -> str:
    if "verification_running" in reasons:
        return "running"
    if "verification_failed" in reasons:
        return "failed"
    if "stale_report" in reasons:
        return "stale_report"
    if "scope_mismatch" in reasons or "missing_scope_evidence" in reasons:
        return "scope_mismatch"
    if "version_mismatch" in reasons or "missing_version_evidence" in reasons:
        return "version_mismatch"
    if "missing_required_checks" in reasons:
        return "missing_required_checks"
    return "unverified"


def _honest_message(state: str, reasons: Sequence[str]) -> str:
    mapping = {
        "running": "验证仍在运行：不得宣称通过，请交付“仍在运行”及当前证据。",
        "failed": "验证失败：不得宣称通过，请诚实交付失败与原因。",
        "stale_report": "验证报告早于最后有效修改：请重新验证或诚实交付“未验证”。",
        "scope_mismatch": "验证报告作用域与本次改动不符：请按当前改动范围重新验证。",
        "version_mismatch": "验证报告对应的工作树版本已变化：请重跑验证。",
        "missing_required_checks": "验证报告缺少必跑检查项：请补齐后再宣称通过。",
    }
    return mapping.get(state, f"未验证：{', '.join(reasons)}；请诚实交付未验证及原因。")


def _result(
    decision: str,
    state: str,
    reasons: list[str],
    report_refs: list[str],
    *,
    honest: str = "",
) -> dict[str, Any]:
    return {
        "decision": decision,
        "state": state,
        "reasons": list(reasons),
        "report_refs": report_refs,
        "honest_message": honest,
    }
