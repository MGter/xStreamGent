"""设计 0030 §5 P1-3b / 0034 F5：交付验证门禁纯规则（L1）。

与 ``claims.py`` 共用 ``reducer.py`` 聚合规则：
校验最后有效修改后的报告、检查域、作用域、工作树版本和必跑项；
明确宣称通过但存在未解决失败（即使后续其他域通过）、仍在运行、旧版报告或范围不符时
阻止发布成功状态，并允许诚实交付“未验证/失败及原因”。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from xsgent.agent.verification.reducer import reduce_verification_evidence

DOC_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".rst", ".adoc"})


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
    claimed_domains: Sequence[str] = (),
    full_domains: Sequence[str] = (),
) -> dict[str, Any]:
    """评估交付门禁，返回 decision/state/reasons/honest_message/report_refs。"""
    reduced = reduce_verification_evidence(
        reports,
        changed_paths=changed_paths,
        workspace_version=workspace_version,
        last_edit_at=last_edit_at,
        required_checks=required_checks,
        claimed_domains=claimed_domains,
        full_domains=full_domains,
    )
    report_refs = list(reduced.report_refs)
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

    if not reduced.has_reports:
        return _result(
            "block_success",
            "unverified",
            ["no_verification_report"],
            report_refs,
            honest="未验证：本次修改后没有验证报告，请诚实交付“未验证”及原因。",
        )

    reasons = list(reduced.reasons)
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
