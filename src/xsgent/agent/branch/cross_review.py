"""异构盲审交叉审阅引擎（Cross-Review）。

通过将「任务目标 + Git Diff + 确定性验证摘要」在不传递执行者推理链的前提下
并行发给多个独立审阅视角/模型，再按文件/行区间/类别聚合冲突与共识，
以更低锚定偏差提升缺陷检出率。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

Severity = Literal["high", "medium", "low"]
Verdict = Literal["pass", "block", "needs_arbitration"]


@dataclass(frozen=True)
class ReviewerSpec:
    name: str
    model: str | None = None
    perspective: str = "correctness"


@dataclass(frozen=True)
class CrossReviewFinding:
    reviewer: str
    severity: Severity
    file: str
    line: int | None
    category: str
    claim: str
    evidence: str = ""


@dataclass(frozen=True)
class MergedFinding:
    severity: Severity
    file: str
    line: int | None
    category: str
    claim: str
    reviewers: tuple[str, ...]
    consensus: bool
    needs_arbitration: bool
    evidence: str = ""


@dataclass(frozen=True)
class CrossReviewReport:
    goal: str
    reviewers: tuple[str, ...]
    findings: tuple[MergedFinding, ...]
    blocking_count: int
    arbitration_count: int
    verdict: Verdict
    parse_errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "reviewers": list(self.reviewers),
            "verdict": self.verdict,
            "blocking_count": self.blocking_count,
            "arbitration_count": self.arbitration_count,
            "parse_errors": list(self.parse_errors),
            "findings": [
                {
                    "severity": f.severity,
                    "file": f.file,
                    "line": f.line,
                    "category": f.category,
                    "claim": f.claim,
                    "reviewers": list(f.reviewers),
                    "consensus": f.consensus,
                    "needs_arbitration": f.needs_arbitration,
                    "evidence": f.evidence,
                }
                for f in self.findings
            ],
        }


_SEVERITY_RANK: dict[Severity, int] = {"high": 3, "medium": 2, "low": 1}
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def build_blind_review_prompt(
    goal: str,
    diff_text: str,
    verification_summary: str,
    *,
    perspective: str = "correctness",
) -> str:
    """构造盲审提示词：仅提供目标、diff 与确定性验证事实，刻意不传执行者推理过程。"""
    return (
        f"你是一名独立代码审阅者，审阅视角：{perspective}。\n"
        "请只依据下方的任务目标、Git Diff 与确定性验证摘要进行独立审查，"
        "不要猜测未展示的上下文。\n"
        "请严格输出 JSON 数组，每项包含字段：\n"
        '  {"severity": "high|medium|low", "file": "相对路径", '
        '"line": 行号或null, "category": "缺陷类别", "claim": "问题描述", "evidence": "依据"}\n'
        "若未发现问题，请输出空数组 `[]`。\n\n"
        f"## 任务目标\n{goal.strip()}\n\n"
        f"## 确定性验证摘要\n{verification_summary.strip() or '（无）'}\n\n"
        f"## Git Diff\n```diff\n{diff_text.strip()}\n```\n"
    )


def parse_reviewer_findings(
    reviewer_name: str,
    raw_text: str,
) -> tuple[list[CrossReviewFinding], str | None]:
    """解析单个审阅者输出；解析失败时返回错误原因（fail-closed，绝不静默当无问题）。"""
    text = raw_text.strip()
    m = _JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return [], f"{reviewer_name}: 审阅输出不是合法 JSON（{exc.msg}）"

    if isinstance(data, dict) and isinstance(data.get("findings"), list):
        data = data["findings"]
    if not isinstance(data, list):
        return [], f"{reviewer_name}: 审阅输出顶层必须是 JSON 数组"

    findings: list[CrossReviewFinding] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_sev = str(item.get("severity", "medium")).strip().lower()
        sev: Severity = (
            raw_sev if raw_sev in ("high", "medium", "low") else "medium"  # type: ignore[assignment]
        )
        file_path = str(item.get("file") or "").strip() or "<unknown>"
        raw_line = item.get("line")
        line = (
            int(raw_line) if isinstance(raw_line, int) and not isinstance(raw_line, bool) else None
        )
        category = str(item.get("category") or "general").strip().lower()
        claim = str(item.get("claim") or "").strip()
        if not claim:
            continue
        evidence = str(item.get("evidence") or "").strip()
        findings.append(
            CrossReviewFinding(
                reviewer=reviewer_name,
                severity=sev,
                file=file_path,
                line=line,
                category=category,
                claim=claim,
                evidence=evidence,
            )
        )
    return findings, None


def _finding_key(f: CrossReviewFinding) -> tuple[str, int, str]:
    # 同文件 5 行桶内同类别归并为同一问题，容忍不同模型报行号轻微偏差
    bucket = (f.line // 5) if f.line is not None else -1
    return (f.file, bucket, f.category)


def aggregate_cross_reviews(
    goal: str,
    reviewer_names: list[str],
    findings_by_reviewer: dict[str, list[CrossReviewFinding]],
    parse_errors: list[str] | None = None,
) -> CrossReviewReport:
    """按共识/分歧聚合多审阅者结论并给出最终裁决。"""
    grouped: dict[tuple[str, int, str], list[CrossReviewFinding]] = {}
    for items in findings_by_reviewer.values():
        for f in items:
            grouped.setdefault(_finding_key(f), []).append(f)

    merged: list[MergedFinding] = []
    blocking_count = 0
    arbitration_count = 0
    multi_reviewer = len(reviewer_names) >= 2

    for bucket_items in grouped.values():
        reviewers = tuple(dict.fromkeys(f.reviewer for f in bucket_items))
        top = max(bucket_items, key=lambda x: _SEVERITY_RANK[x.severity])
        consensus = len(reviewers) >= 2
        is_blocking = top.severity == "high" and (consensus or not multi_reviewer)
        needs_arb = (
            (not is_blocking)
            and top.severity in ("high", "medium")
            and not consensus
            and multi_reviewer
        )
        if is_blocking:
            blocking_count += 1
        elif needs_arb:
            arbitration_count += 1
        merged.append(
            MergedFinding(
                severity=top.severity,
                file=top.file,
                line=top.line,
                category=top.category,
                claim=top.claim,
                reviewers=reviewers,
                consensus=consensus,
                needs_arbitration=needs_arb,
                evidence=top.evidence,
            )
        )

    merged.sort(key=lambda x: (-_SEVERITY_RANK[x.severity], not x.consensus, x.file, x.line or 0))
    errors = tuple(parse_errors or [])
    if blocking_count > 0:
        verdict: Verdict = "block"
    elif arbitration_count > 0 or errors:
        verdict = "needs_arbitration"
    else:
        verdict = "pass"

    return CrossReviewReport(
        goal=goal,
        reviewers=tuple(reviewer_names),
        findings=tuple(merged),
        blocking_count=blocking_count,
        arbitration_count=arbitration_count,
        verdict=verdict,
        parse_errors=errors,
    )


async def run_cross_review(
    *,
    goal: str,
    diff_text: str,
    verification_summary: str,
    specs: list[ReviewerSpec],
    invoke_reviewer: Callable[[ReviewerSpec, str], Awaitable[str]],
) -> CrossReviewReport:
    """并行执行多位盲审审阅者并汇总结构化报告。"""
    if not specs:
        raise ValueError("交叉审阅至少需要 1 个审阅者配置")

    async def _one(spec: ReviewerSpec) -> tuple[str, list[CrossReviewFinding], str | None]:
        prompt = build_blind_review_prompt(
            goal, diff_text, verification_summary, perspective=spec.perspective
        )
        try:
            raw = await invoke_reviewer(spec, prompt)
        except Exception as exc:
            return spec.name, [], f"{spec.name}: 审阅调用异常（{exc}）"
        findings, err = parse_reviewer_findings(spec.name, raw)
        return spec.name, findings, err

    results = await asyncio.gather(*(_one(spec) for spec in specs))
    findings_map: dict[str, list[CrossReviewFinding]] = {}
    errors: list[str] = []
    for name, items, err in results:
        findings_map[name] = items
        if err:
            errors.append(err)

    return aggregate_cross_reviews(
        goal=goal,
        reviewer_names=[s.name for s in specs],
        findings_by_reviewer=findings_map,
        parse_errors=errors,
    )
