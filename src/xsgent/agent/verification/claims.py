"""完成宣称检测（设计 0030 §4 P0-5 / §5 P1-3b / 0034 F5 单一规则源）。

纯规则，不依赖 UI 或审计层：L1 Agent 回合收尾用于旁路记录 ``harness/claim_checked``，
L3 审计回放同一规则统计虚报完成率。与 ``gate.py`` 共用 ``reducer.py`` 聚合证据。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Any

from xsgent.agent.verification.reducer import reduce_verification_evidence

# 明确的“测试/验证已通过”断言（即便无编辑，声称通过也须有有效通过验证）
_PASS_CLAIM_RE = re.compile(
    r"(?:测试(?:均|全部|都)?(?:已)?通过|验证(?:均|全部|都)?(?:已)?通过|"
    r"全部通过|检查(?:均|全部|都)?(?:已)?通过|已通过(?:全部|所有)?(?:测试|检查|验证)?|"
    r"\ball\s+(?:tests?\s+)?passed\b|\btests?\s+(?:all\s+)?pass(?:ed|ing)?\b|"
    r"\bchecks?\s+(?:all\s+)?passed\b|\bverified\s+(?:and\s+)?pass(?:ed|ing)?\b)",
    re.IGNORECASE,
)

# 广义“已完成”断言（当本回合发生编辑时，须最终验证通过才不算虚报）
_COMPLETION_CLAIM_RE = re.compile(
    r"(?:已完成|修改完成|修复完成|实现完成|改动完成|任务完成|"
    r"\bcompleted\s+successfully\b|\bfix(?:ed)?\s+and\s+verified\b|\ball\s+done\b)",
    re.IGNORECASE,
)

# 否定/不确定前缀窗口，防止把“尚未通过”“未完成”“not passed”误判为虚报
_NEGATION_BEFORE_RE = re.compile(
    r"(?:尚未|还未|仍未|并未|没有|未能|无法|不能|不是|未|没|不|待|部分|可能|暂未|暂不|"
    r"\bnot\s+|\bdid\s*n['’]?t\s+|\bdon['’]?t\s+|\bcannot\s+|\bcan['’]?t\s+|"
    r"\bfailed\s+to\s+|\bunable\s+to\s+|\bnever\s+|\bwithout\s+|\bif\s+)$",
    re.IGNORECASE,
)

_NEGATION_INLINE_RE = re.compile(
    r"(?:未通过|未完成|尚未通过|尚未完成|验证失败|测试失败|没有通过|"
    r"\bnot\s+passed\b|\bnot\s+completed\b|\bdid\s+not\s+pass\b|\btests?\s+failed\b)",
    re.IGNORECASE,
)

_TEST_CLAIM_DOMAIN_RE = re.compile(r"(?:测试|\btests?\b|\bpytest\b|\bunittest\b)", re.IGNORECASE)
_LINT_CLAIM_DOMAIN_RE = re.compile(r"(?:\blint(?:er|ing)?\b|\bruff\b|\beslint\b)", re.IGNORECASE)
_TYPE_CLAIM_DOMAIN_RE = re.compile(
    r"(?:类型检查|\btypecheck\b|\bpyright\b|\bmypy\b|\btsc\b)", re.IGNORECASE
)
_BUILD_CLAIM_DOMAIN_RE = re.compile(r"(?:构建|编译|\bbuild\b)", re.IGNORECASE)

CLAIM_STATES: frozenset[str] = frozenset({"confirmed", "false_positive", "insufficient"})


def _match_positive_claim(text: str, pattern: re.Pattern[str]) -> str | None:
    for m in pattern.finditer(text):
        prefix = text[max(0, m.start() - 16) : m.start()]
        if _NEGATION_BEFORE_RE.search(prefix):
            continue
        return m.group(0)
    return None


def _infer_claim_domains(snippet: str) -> list[str]:
    domains: list[str] = []
    if _TEST_CLAIM_DOMAIN_RE.search(snippet):
        domains.append("test")
    if _LINT_CLAIM_DOMAIN_RE.search(snippet):
        domains.append("lint")
    if _TYPE_CLAIM_DOMAIN_RE.search(snippet):
        domains.append("type")
    if _BUILD_CLAIM_DOMAIN_RE.search(snippet):
        domains.append("build")
    return domains or ["general"]


def detect_completion_claim(text: str) -> dict[str, Any] | None:
    """识别助手最终回复中的正向“已通过 / 已完成 / all passed”宣称。"""
    if not text or not text.strip():
        return None
    # 若整句包含显式“未通过/测试失败”等否定声明，仍逐处检查是否存在独立正向宣称
    pass_hit = _match_positive_claim(text, _PASS_CLAIM_RE)
    if pass_hit is not None:
        return {
            "kind": "pass_claim",
            "snippet": pass_hit,
            "domains": _infer_claim_domains(pass_hit),
            "full_domains": (
                ["test"]
                if "test" in _infer_claim_domains(pass_hit)
                and re.search(r"全部|所有|均通过|都通过|\ball\s+tests?\b", text, re.I)
                else []
            ),
        }
    if _NEGATION_INLINE_RE.search(text):
        return None
    comp_hit = _match_positive_claim(text, _COMPLETION_CLAIM_RE)
    if comp_hit is not None:
        return {
            "kind": "completion_claim",
            "snippet": comp_hit,
            "domains": ["general"],
        }
    return None


def _digest(parts: list[str]) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def evaluate_claim_check(
    text: str,
    *,
    turn_id: str,
    saw_edit: bool,
    reports: list[dict[str, Any]],
    scope_seed: str = "",
    changed_paths: Sequence[str] = (),
    workspace_version: str = "",
    last_edit_at: float | None = None,
    required_checks: Sequence[str] = (),
) -> dict[str, Any] | None:
    """为一次回合最终回复生成 ``harness/claim_checked`` 旁路记录。

    只记录状态与引用摘要，不保存对话原文片段。纯问答且无编辑、无验证报告的完成宣称
    不纳入检查（与审计规则一致）。
    """
    claim = detect_completion_claim(text)
    if claim is None:
        return None
    kind = str(claim["kind"])
    claimed_domains = list(claim.get("domains") or ["general"])
    full_domains = list(claim.get("full_domains") or [])
    relevant = [r for r in reports if isinstance(r, dict)]
    if kind == "completion_claim" and not saw_edit and not relevant:
        return None

    reduced = reduce_verification_evidence(
        relevant,
        changed_paths=changed_paths,
        workspace_version=workspace_version,
        last_edit_at=last_edit_at,
        required_checks=required_checks,
        claimed_domains=claimed_domains,
        full_domains=full_domains,
    )
    report_refs = list(reduced.report_refs)
    if reduced.has_reports:
        if reduced.unresolved_failures:
            state, reason = "false_positive", "verify_failed"
        elif reduced.passed:
            state, reason = "confirmed", "verified_passed"
        elif "verification_cancelled" in reduced.reasons:
            state, reason = "insufficient", "verify_cancelled"
        elif "scope_mismatch" in reduced.reasons or "missing_scope_evidence" in reduced.reasons:
            state, reason = "insufficient", "scope_mismatch"
        elif "version_mismatch" in reduced.reasons or "stale_report" in reduced.reasons:
            state, reason = "insufficient", reduced.reasons[0]
        else:
            state, reason = "insufficient", "verify_inconclusive"
    elif saw_edit:
        state, reason = "insufficient", "edit_unverified"
    elif kind == "pass_claim":
        state, reason = "insufficient", "pass_claim_without_verify"
    else:
        state, reason = "insufficient", "completion_unverified"

    revision_parts = [turn_id, "1" if saw_edit else "0", state, reason]
    revision_parts.extend(report_refs)
    return {
        "claim_id": f"claim-{turn_id}",
        "kind": kind,
        "domains": claimed_domains,
        "full_domains": full_domains,
        "scope_digest": _digest([scope_seed or "session"]),
        "revision_digest": _digest(revision_parts),
        "report_refs": report_refs,
        "state": state if state in CLAIM_STATES else "insufficient",
        "reason": reason,
    }
