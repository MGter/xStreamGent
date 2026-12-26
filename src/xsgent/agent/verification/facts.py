"""验证事实、功能地图与护栏候选（设计 0028 §5.4、§9–§10）。"""

from __future__ import annotations

import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xsgent.agent.verification.models import (
    FAILURE_STATUSES,
    GuardCandidate,
    VerificationReport,
    VerificationStatus,
)

MODULE_MAP_RELATIVE = "docs/harness/module-map.toml"
VALID_MODULE_LAYERS = frozenset({"L0", "L1", "L2", "L3", "L4"})
MAX_GUARD_SUMMARY_CHARS = 400


@dataclass(frozen=True)
class ModuleMapEntry:
    """功能地图中的单个高风险共享模块条目（只做推荐，不替代真实依赖分析）。"""

    name: str
    path: str
    layer: str
    shared_core: bool = False
    entrypoints: tuple[str, ...] = ()
    downstream: tuple[str, ...] = ()
    guards: tuple[str, ...] = ()
    verify: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "layer": self.layer,
            "shared_core": self.shared_core,
            "entrypoints": list(self.entrypoints),
            "downstream": list(self.downstream),
            "guards": list(self.guards),
            "verify": list(self.verify),
        }


def load_module_map(root: Path) -> dict[str, ModuleMapEntry]:
    """读取 ``docs/harness/module-map.toml``；文件不存在或非法时返回空字典由调用方另查。"""
    path = root / MODULE_MAP_RELATIVE
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    modules = data.get("module")
    if not isinstance(modules, dict):
        return {}
    entries: dict[str, ModuleMapEntry] = {}
    for name, raw in modules.items():
        if not isinstance(raw, dict):
            continue
        def _strings(key: str, source: dict[str, Any] = raw) -> tuple[str, ...]:
            value = source.get(key) or []
            if isinstance(value, str):
                value = [value]
            return tuple(str(item) for item in value) if isinstance(value, list) else ()

        entries[str(name)] = ModuleMapEntry(
            name=str(name),
            path=str(raw.get("path") or ""),
            layer=str(raw.get("layer") or ""),
            shared_core=bool(raw.get("shared_core", False)),
            entrypoints=_strings("entrypoints"),
            downstream=_strings("downstream"),
            guards=_strings("guards"),
            verify=_strings("verify"),
            extra={k: v for k, v in raw.items() if k not in _KNOWN_KEYS},
        )
    return entries


_KNOWN_KEYS = frozenset(
    {"path", "layer", "shared_core", "entrypoints", "downstream", "guards", "verify"}
)


def validate_module_map(root: Path) -> list[str]:
    """校验功能地图：路径/层级/守卫测试真实存在，且不含绝对路径。失败返回错误列表。"""
    path = root / MODULE_MAP_RELATIVE
    if not path.is_file():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [f"{MODULE_MAP_RELATIVE} 无法解析：{exc}"]
    modules = data.get("module")
    if not isinstance(modules, dict) or not modules:
        return [f"{MODULE_MAP_RELATIVE} 缺少 [module.<name>] 条目"]
    errors: list[str] = []
    for name, raw in modules.items():
        if not isinstance(raw, dict):
            errors.append(f"module.{name} 必须是表")
            continue
        raw_path = str(raw.get("path") or "")
        if not raw_path:
            errors.append(f"module.{name} 缺少 path")
            continue
        if Path(raw_path).is_absolute():
            errors.append(f"module.{name}.path 不能是绝对路径：{raw_path}")
        if not (root / raw_path).exists():
            errors.append(f"module.{name}.path 不存在：{raw_path}")
        layer = str(raw.get("layer") or "")
        if layer not in VALID_MODULE_LAYERS:
            errors.append(f"module.{name}.layer 不合法：{layer!r}")
        for key in ("entrypoints", "guards"):
            values = raw.get(key) or []
            if not isinstance(values, list):
                errors.append(f"module.{name}.{key} 必须是列表")
                continue
            for rel in values:
                rel_str = str(rel)
                if Path(rel_str).is_absolute():
                    errors.append(f"module.{name}.{key} 不能是绝对路径：{rel_str}")
                elif not (root / raw_path / rel_str).exists() and not (root / rel_str).exists():
                    errors.append(f"module.{name}.{key} 指向不存在的路径：{rel_str}")
        verify = raw.get("verify") or []
        if not isinstance(verify, list) or not verify:
            errors.append(f"module.{name}.verify 必须是非空命令列表")
        else:
            for cmd in verify:
                if not str(cmd).strip():
                    errors.append(f"module.{name}.verify 含空命令")
        text = path.read_text(encoding="utf-8")
        lowered = text.lower()
        for marker in ("api_key", "secret=", "password=", "/home/", "c:\\users\\"):
            if marker in lowered:
                errors.append(f"{MODULE_MAP_RELATIVE} 不能包含凭据或个人路径片段：{marker}")
                break
    return errors


def collect_verification_facts(
    reports: list[VerificationReport] | tuple[VerificationReport, ...],
) -> dict[str, Any]:
    """把一组验证报告归约为任务级事实（确定性、可审计）。"""
    counts: Counter[str] = Counter(r.status.value for r in reports)
    has_failure = any(r.status in FAILURE_STATUSES for r in reports)
    has_pass = counts.get(VerificationStatus.PASSED.value, 0) > 0
    if not reports:
        overall = "unknown"
    elif has_failure:
        overall = "failed"
    elif has_pass:
        overall = "passed"
    elif counts.get(VerificationStatus.SKIPPED.value, 0) == len(reports):
        overall = "skipped"
    else:
        overall = "unknown"
    evidence_refs: list[str] = []
    for report in reports:
        for ref in report.raw_evidence_refs:
            if ref not in evidence_refs:
                evidence_refs.append(ref)
    failing_tools = [r.tool for r in reports if r.status in FAILURE_STATUSES]
    return {
        "overall": overall,
        "reports": len(reports),
        "passed": counts.get(VerificationStatus.PASSED.value, 0),
        "failed": counts.get(VerificationStatus.FAILED.value, 0),
        "statuses": dict(counts),
        "failing_tools": failing_tools,
        "failure_count": sum(len(r.failures) for r in reports),
        "diagnostic_count": sum(len(r.diagnostics) for r in reports),
        "evidence_refs": evidence_refs[:50],
        "ok": overall in ("passed", "skipped") and not has_failure,
    }


def _category_for_report(report: VerificationReport) -> str:
    if report.status in (
        VerificationStatus.PARSE_FAILED,
        VerificationStatus.TIMED_OUT,
        VerificationStatus.TOOL_MISSING,
        VerificationStatus.DENIED,
        VerificationStatus.CANCELLED,
    ):
        return "runtime_guard"
    if report.tool == "pytest":
        return "test"
    return "static_guard"


def _proposed_guard_for_category(category: str) -> str:
    if category == "test":
        return "test"
    if category == "static_guard":
        return "lint"
    if category == "schema":
        return "schema"
    return "runtime"


def guard_candidate_from_report(
    report: VerificationReport,
    *,
    owner_module: str = "",
    task_id: str | None = None,
    recurrence: str = "single",
) -> GuardCandidate | None:
    """从失败的验证报告生成护栏候选；通过的/跳过的报告不产生候选。"""
    if report.status not in FAILURE_STATUSES:
        return None
    category = _category_for_report(report)
    source = "test" if report.tool == "pytest" else "tool"
    return GuardCandidate(
        task_id=task_id or report.task_id,
        source=source,  # type: ignore[arg-type]
        category=category,  # type: ignore[arg-type]
        reason=report.status.value,
        recurrence=recurrence,
        summary=f"{report.tool} {report.status.value}: {report.summary}"[:MAX_GUARD_SUMMARY_CHARS],
        evidence_refs=tuple(report.raw_evidence_refs),
        proposed_guard=_proposed_guard_for_category(category),
        owner_module=owner_module,
    )


def verify_commands_for_modules(root: Path, modules: list[str] | tuple[str, ...]) -> list[str]:
    """把共享模块名映射为功能地图里的验证命令（去重保序；未知模块忽略）。"""
    entries = load_module_map(root)
    commands: list[str] = []
    for name in modules:
        entry = entries.get(name)
        if entry is None:
            continue
        for command in entry.verify:
            if command not in commands:
                commands.append(command)
    return commands


def aggregate_guard_candidates(events: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合 ``harness/guard_candidate`` 事件：按来源/分类/原因统计并列出高频原因。"""
    candidates: list[dict[str, Any]] = []
    by_source: Counter[str] = Counter()
    by_category: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    repeated = 0
    for event in events:
        if not isinstance(event, dict) or event.get("type") != "harness/guard_candidate":
            continue
        source = str(event.get("source") or "unknown")
        category = str(event.get("category") or "unknown")
        reason = str(event.get("reason") or "unknown")
        by_source[source] += 1
        by_category[category] += 1
        by_reason[reason] += 1
        if event.get("recurrence") == "repeated":
            repeated += 1
        candidates.append(
            {
                "task_id": event.get("task_id"),
                "source": source,
                "category": category,
                "reason": reason,
                "recurrence": str(event.get("recurrence") or "single"),
                "summary": str(event.get("summary") or "")[:400],
                "evidence_refs": list(event.get("evidence_refs") or []),
                "owner_module": str(event.get("owner_module") or ""),
                "at": event.get("at"),
            }
        )
    top_reasons = [
        {"reason": reason, "count": count}
        for reason, count in sorted(by_reason.items(), key=lambda item: (-item[1], item[0]))
    ]
    return {
        "total": len(candidates),
        "repeated": repeated,
        "by_source": dict(by_source),
        "by_category": dict(by_category),
        "by_reason": dict(by_reason),
        "top_reasons": top_reasons,
        "candidates": candidates[:50],
    }


def guard_candidate_from_review(
    *,
    task_id: str | None,
    reason_class: str | None,
    feedback: str,
    evidence_refs: list[str] | tuple[str, ...] = (),
    recurrence: str = "repeated",
    round_num: int = 1,
    owner_module: str = "agent.branch",
) -> GuardCandidate:
    """从 verifier 退回生成护栏候选（只提出，不自动改规则）。"""
    reason = reason_class or "missing_item"
    return GuardCandidate(
        task_id=task_id,
        source="verifier",
        category="verifier",
        reason=reason,
        recurrence=recurrence,
        summary=(
            f"第 {round_num} 轮 verifier 退回（{reason}）：{feedback.strip()}"
        )[:MAX_GUARD_SUMMARY_CHARS],
        evidence_refs=tuple(evidence_refs),
        proposed_guard="test",
        owner_module=owner_module,
    )
