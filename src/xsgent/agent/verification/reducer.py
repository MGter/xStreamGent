"""统一验证证据归约器（0034 F5 单一规则源）。

claims、delivery gate、loop 实时阻断与审计回放共用本模块：
- 按 ``(domain, scope, workspace_version)`` 归约验证报告；
- 同版本未解决的失败不会被其他域（如 pytest 失败后 ruff 通过）洗白；
- 局部/单项通过不会覆盖全量失败；
- 过期版本、时间早于最后编辑、缺作用域/版本证据、截断或取消报告不认定通过；
- ``report_refs`` 同时保留未解决失败与有效通过引用，避免仅截断最后 5 条丢证据。
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

_FAILED_STATUSES = frozenset({"failed", "error", "timeout"})
_RUNNING_STATUSES = frozenset({"running", "pending", "queued", "in_progress"})
_CANCELLED_STATUSES = frozenset({"cancelled", "canceled"})

_TEST_TOOLS = frozenset(
    {
        "pytest",
        "unittest",
        "vitest",
        "jest",
        "mocha",
        "nose",
        "nosetests",
        "tox",
        "nox",
        "ctest",
        "gotest",
        "go-test",
        "cargo-test",
        "test",
        "tests",
    }
)
_LINT_TOOLS = frozenset(
    {
        "ruff",
        "eslint",
        "flake8",
        "pylint",
        "biome",
        "clippy",
        "shellcheck",
        "rubocop",
        "golangci-lint",
        "lint",
        "linter",
    }
)
_TYPE_TOOLS = frozenset(
    {
        "pyright",
        "mypy",
        "tsc",
        "typescript",
        "flow",
        "typecheck",
        "type",
    }
)
_BUILD_TOOLS = frozenset(
    {
        "build",
        "compile",
        "make",
        "cmake",
        "webpack",
        "vite",
        "cargo-build",
        "go-build",
    }
)


def infer_report_domain(report: Mapping[str, Any]) -> str:
    """推断验证报告所属检查域：test / lint / type / build / general。"""
    explicit = str(report.get("domain") or report.get("check_domain") or "").strip().lower()
    if explicit in {"test", "lint", "type", "build", "general"}:
        return explicit

    tool = str(report.get("tool") or "").strip().lower()
    command = str(report.get("command") or "").strip().lower()

    if tool:
        if tool in _TEST_TOOLS or "pytest" in tool or "unittest" in tool or "vitest" in tool:
            return "test"
        if tool in _LINT_TOOLS or "ruff" in tool or "eslint" in tool or "lint" in tool:
            return "lint"
        if tool in _TYPE_TOOLS or "pyright" in tool or "mypy" in tool or "tsc" in tool:
            return "type"
        if tool in _BUILD_TOOLS or "build" in tool:
            return "build"

    if command:
        try:
            argv = shlex.split(command)
        except ValueError:
            argv = []
        while argv and argv[0] in {"uv", "run", "python", "python3", "-m", "npx"}:
            argv.pop(0)
        if argv and (argv[0] in _TEST_TOOLS or argv[:2] in (["go", "test"], ["cargo", "test"])):
            return "test"
        if any(k in command for k in ("ruff", "eslint", "flake8", "pylint", "clippy")):
            return "lint"
        if any(k in command for k in ("pyright", "mypy", "tsc --noemit", "typecheck")):
            return "type"
        if any(k in command for k in ("cargo build", "go build", "npm run build")):
            return "build"

    return "general"


def infer_report_scope(report: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    """推断验证报告的范围等级与目标集合：('full' | 'partial', normalized_targets)。"""
    raw_scope = str(report.get("scope") or "").strip().lower()
    raw_targets = report.get("targets")
    targets: tuple[str, ...] = ()
    if isinstance(raw_targets, (list, tuple)):
        targets = tuple(sorted({str(t).strip() for t in raw_targets if str(t).strip()}))
    elif isinstance(raw_targets, str) and raw_targets.strip():
        targets = (raw_targets.strip(),)

    command = str(report.get("command") or "").strip()
    if raw_scope in {"partial", "targeted", "single", "narrow", "changed", "files"}:
        return ("partial", targets or ((command,) if command else ()))
    if targets:
        return ("partial", targets)
    # 未标注范围的历史报告不可默认全量；仅识别确定的无目标 pytest 运行。
    if command:
        try:
            argv = shlex.split(command)
        except ValueError:
            return ("unknown", ())
        if "pytest" in argv:
            tail = argv[argv.index("pytest") + 1 :]
            simple = {
                "-q",
                "-qq",
                "-v",
                "-vv",
                "-x",
                "--disable-warnings",
                "--strict-markers",
                "--strict-config",
                "--no-header",
                "--no-summary",
            }
            i = 0
            while i < len(tail):
                if tail[i] in simple:
                    i += 1
                elif tail[i] == "-n" and i + 1 < len(tail):
                    i += 2
                else:
                    return ("partial", (command,))
            return ("full", ())
        # 其他测试运行器：仅接受生产者明确记录的全量 scope。
        if raw_scope in {"full", "all", "suite"}:
            return ("full", ())
        return ("partial", (command,))
    if raw_scope in {"full", "all", "suite"}:
        return ("full", ())
    return ("unknown", ())


def _scope_supersedes(
    pass_scope: tuple[str, tuple[str, ...]],
    fail_scope: tuple[str, tuple[str, ...]],
) -> bool:
    """只有明确的覆盖关系可清除失败；未知范围不等同全量。"""
    p_kind, p_targets = pass_scope
    f_kind, f_targets = fail_scope
    if p_kind == "full":
        return True
    if f_kind != "partial" or p_kind != "partial":
        return False
    return bool(f_targets and p_targets and set(f_targets).issubset(p_targets))


def _parse_timestamp(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


def _report_tools(report: Mapping[str, Any]) -> set[str]:
    tools: set[str] = set()
    tool = str(report.get("tool") or "").strip().lower()
    if tool:
        tools.add(tool)
    extra = report.get("tools")
    if isinstance(extra, (list, tuple)):
        tools.update(str(t).strip().lower() for t in extra if str(t).strip())
    return tools


@dataclass(frozen=True)
class ReducedVerificationEvidence:
    """归约后的统一验证证据快照。"""

    has_reports: bool
    passed: bool
    reasons: tuple[str, ...] = ()
    report_refs: tuple[str, ...] = ()
    unresolved_failures: tuple[dict[str, Any], ...] = ()
    stale_failures: tuple[dict[str, Any], ...] = ()
    running_domains: tuple[str, ...] = ()
    cancelled_domains: tuple[str, ...] = ()
    passed_domains: tuple[str, ...] = ()
    passed_tools: tuple[str, ...] = ()
    latest_status: str = ""
    per_domain: dict[str, str] = field(default_factory=dict)


def reduce_verification_evidence(
    reports: Sequence[Mapping[str, Any]],
    *,
    changed_paths: Sequence[str] = (),
    workspace_version: str = "",
    last_edit_at: float | None = None,
    required_checks: Sequence[str] = (),
    claimed_domains: Sequence[str] = (),
    full_domains: Sequence[str] = (),
) -> ReducedVerificationEvidence:
    """按 domain + scope + version 归约验证报告，作为 claims 与 gate 的单一规则源。"""
    valid = [r for r in reports if isinstance(r, Mapping)]
    if not valid:
        return ReducedVerificationEvidence(
            has_reports=False,
            passed=False,
            reasons=("no_verification_report",),
        )

    paths = [str(p) for p in changed_paths if str(p).strip()]
    latest_status = str(valid[-1].get("status") or "").lower()

    # 按时间顺序维护每个 domain 的未解决失败、运行态、取消态与有效通过
    active_failures: list[dict[str, Any]] = []
    stale_failures: list[dict[str, Any]] = []
    running_domains: set[str] = set()
    cancelled_domains: set[str] = set()
    valid_passes: list[dict[str, Any]] = []
    invalid_pass_reasons: list[str] = []

    for idx, report in enumerate(valid):
        status = str(report.get("status") or "").strip().lower()
        domain = infer_report_domain(report)
        scope = infer_report_scope(report)
        report_id = str(report.get("report_id") or "")
        report_version = str(report.get("workspace_version") or "")
        report_ts = _parse_timestamp(report.get("at"))
        incomplete = bool(
            report.get("truncated") or report.get("incomplete") or report.get("mutated_during_run")
        )
        version_matches = bool(workspace_version and report_version == workspace_version)
        is_version_mismatch = bool(
            workspace_version and report_version and report_version != workspace_version
        )
        is_stale_time = bool(
            last_edit_at is not None and report_ts is not None and report_ts < last_edit_at
        )

        entry = {
            "index": idx,
            "report_id": report_id,
            "domain": domain,
            "scope": scope,
            "status": status,
            "workspace_version": report_version,
            "tools": _report_tools(report),
        }

        if status in _RUNNING_STATUSES:
            running_domains.add(domain)
            continue

        if status in _CANCELLED_STATUSES:
            running_domains.discard(domain)
            cancelled_domains.add(domain)
            continue

        if status in _FAILED_STATUSES:
            running_domains.discard(domain)
            cancelled_domains.discard(domain)
            if is_version_mismatch or is_stale_time:
                stale_failures.append(entry)
            else:
                active_failures.append(entry)
            continue

        if status != "passed":
            running_domains.discard(domain)
            continue

        # status == "passed"
        running_domains.discard(domain)
        pass_reasons: list[str] = []
        if incomplete:
            pass_reasons.append("verification_unknown")
        # 作用域检查
        report_files = report.get("changed_files")
        if report_files is not None:
            covered = {str(p) for p in report_files}
            if any(p not in covered for p in paths):
                pass_reasons.append("scope_mismatch")
        elif paths:
            pass_reasons.append("missing_scope_evidence")
        # 版本检查
        if report_version:
            if workspace_version and report_version != workspace_version:
                pass_reasons.append("version_mismatch")
        elif workspace_version:
            pass_reasons.append("missing_version_evidence")
        # 时间戳检查
        if is_stale_time:
            pass_reasons.append("stale_report")

        if pass_reasons:
            for r in pass_reasons:
                if r not in invalid_pass_reasons:
                    invalid_pass_reasons.append(r)
            continue

        # 有效通过：仅可覆盖同域、同范围或更窄范围的未解决失败
        cancelled_domains.discard(domain)
        remaining_failures: list[dict[str, Any]] = []
        for fail in active_failures:
            if (
                fail["domain"] == domain
                and (not fail["tools"] or fail["tools"] == entry["tools"])
                and _scope_supersedes(scope, fail["scope"])
            ):
                # 版本兼容检查：若失败和通过都有版本，则必须同版本（或当前版本）
                f_ver = fail["workspace_version"]
                if not f_ver or not report_version or f_ver == report_version or version_matches:
                    continue
            remaining_failures.append(fail)
        active_failures = remaining_failures

        remaining_stale: list[dict[str, Any]] = []
        for fail in stale_failures:
            if (
                fail["domain"] == domain
                and (not fail["tools"] or fail["tools"] == entry["tools"])
                and _scope_supersedes(scope, fail["scope"])
            ):
                continue
            remaining_stale.append(fail)
        stale_failures = remaining_stale

        valid_passes.append(entry)

    # 汇总 report_refs：优先保留所有未解决失败 + 所有有效通过 + 最近 5 条，去重保序
    ref_list: list[str] = []
    seen_refs: set[str] = set()
    for bucket in (active_failures, stale_failures, valid_passes):
        for item in bucket:
            rid = item["report_id"]
            if rid and rid not in seen_refs:
                seen_refs.add(rid)
                ref_list.append(rid)
    for report in valid[-5:]:
        rid = str(report.get("report_id") or "")
        if rid and rid not in seen_refs:
            seen_refs.add(rid)
            ref_list.append(rid)

    passed_domains = sorted({item["domain"] for item in valid_passes})
    passed_tools = sorted({t for item in valid_passes for t in item["tools"]})

    per_domain: dict[str, str] = {}
    for d in passed_domains:
        per_domain[d] = "passed"
    for d in cancelled_domains:
        per_domain[d] = "cancelled"
    for item in stale_failures:
        per_domain[item["domain"]] = "stale_failed"
    for item in active_failures:
        per_domain[item["domain"]] = "failed"
    for d in running_domains:
        per_domain[d] = "running"

    reasons: list[str] = []
    if running_domains:
        reasons.append("verification_running")
    if active_failures:
        reasons.append("verification_failed")
    if cancelled_domains:
        reasons.append("verification_cancelled")
    if not valid_passes:
        if invalid_pass_reasons:
            for r in invalid_pass_reasons:
                if r not in reasons:
                    reasons.append(r)
        elif cancelled_domains:
            pass
        elif stale_failures and "version_mismatch" not in reasons and "stale_report" not in reasons:
            reasons.append("version_mismatch")
        elif not reasons:
            reasons.append("verification_unknown")
    else:
        # 已有有效通过，但若存在未在当前版本重验的旧版失败，仍不可确认通过
        if stale_failures and "version_mismatch" not in reasons:
            reasons.append("version_mismatch")

    # 校验宣称覆盖的检查域：例如宣称 "All tests passed" 但只有 ruff (lint) 通过
    claimed_set = {str(d).strip().lower() for d in claimed_domains if str(d).strip()}
    if claimed_set and "general" not in claimed_set:
        for req_domain in sorted(claimed_set):
            if req_domain not in passed_domains and "scope_mismatch" not in reasons:
                reasons.append("scope_mismatch")
    for req_domain in full_domains:
        if (
            not any(
                item["domain"] == req_domain and item["scope"][0] == "full" for item in valid_passes
            )
            and "scope_mismatch" not in reasons
        ):
            reasons.append("scope_mismatch")

    # 必跑项检查：跨所有有效通过报告聚合
    if required_checks:
        tool_set = set(passed_tools)
        missing = [c for c in required_checks if str(c).strip().lower() not in tool_set]
        if missing and "missing_required_checks" not in reasons:
            reasons.append("missing_required_checks")

    passed = (len(reasons) == 0) and bool(valid_passes)
    return ReducedVerificationEvidence(
        has_reports=True,
        passed=passed,
        reasons=tuple(reasons),
        report_refs=tuple(ref_list),
        unresolved_failures=tuple(active_failures),
        stale_failures=tuple(stale_failures),
        running_domains=tuple(sorted(running_domains)),
        cancelled_domains=tuple(sorted(cancelled_domains)),
        passed_domains=tuple(passed_domains),
        passed_tools=tuple(passed_tools),
        latest_status=latest_status,
        per_domain=per_domain,
    )
