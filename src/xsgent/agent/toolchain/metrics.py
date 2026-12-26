"""设计 0024 §7「如何衡量“减轻模型负担”」的结构化指标计算（纯函数/模型，无 IO）。

对三组实验样本（``control`` 对照组=通用命令原始输出；``adapted`` 适配组=语义入口+分层摘要；
``collaborative`` 协作组=适配组+契约+隔离+合并队列）计算：

- **错误放行**：被系统判为通过、独立验收却失败的次数及占比（占系统判通过数与占全部尝试数）；
- **单位成功成本**：全部尝试消耗的 token/费用 ÷ 独立验收成功数；成功数为 0 时单列失败情况，
  不计算单位成功成本（避免除零或静默 0）；
- **交付时间**：收到任务→独立验收通过的中位数与高分位（默认 p90，nearest-rank 法），另报超时率；
- **重复工作**：重读同一证据、重复探测环境、重复运行相同检查的次数；
- **维护成本**：适配器修复工时、解析失败率、通用命令回退率。

报告附带阈值提示与对照说明，例如：错误放行应先查清；适配组明显获益而协作组只增成本时，
建议保留单 Agent 默认路径，把并行留给确实可以拆分的工作。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

GroupName = Literal["control", "adapted", "collaborative"]
GROUP_LABELS: dict[str, str] = {
    "control": "对照组（通用命令与原始输出）",
    "adapted": "适配组（语义入口与分层摘要）",
    "collaborative": "协作组（适配组 + 任务契约 + 隔离 + 合并队列）",
}


def percentile(values: Sequence[float], p: float) -> float | None:
    """nearest-rank 分位数：排序后取第 ceil(p*n) 个值；空输入返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    if p <= 0:
        return ordered[0]
    if p >= 1:
        return ordered[-1]
    rank = math.ceil(p * len(ordered))
    index = min(max(rank - 1, 0), len(ordered) - 1)
    return ordered[index]


def _rate(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


class DuplicateWorkRecord(BaseModel):
    """单个尝试中的重复工作计数。"""

    evidence_rereads: int = Field(default=0, ge=0, description="重读同一证据次数。")
    env_probes: int = Field(default=0, ge=0, description="重复探测环境次数。")
    duplicate_check_runs: int = Field(default=0, ge=0, description="重复运行相同检查次数。")

    @property
    def total(self) -> int:
        return self.evidence_rereads + self.env_probes + self.duplicate_check_runs


class AttemptSample(BaseModel):
    """一次任务尝试的观测样本。"""

    task_id: str = Field(description="任务标识。")
    group: GroupName = Field(description="实验组：control / adapted / collaborative。")
    system_passed: bool = Field(description="被系统判为是否通过。")
    acceptance_passed: bool = Field(description="独立验收是否通过（事实标准）。")
    duration_seconds: float = Field(ge=0, description="收到任务到独立验收通过的耗时（秒）。")
    timed_out: bool = Field(default=False, description="该次尝试是否超时。")
    tokens: int = Field(default=0, ge=0, description="该次尝试消耗 token。")
    cost: float = Field(default=0.0, ge=0, description="该次尝试消耗费用。")
    duplicate_work: DuplicateWorkRecord = Field(default_factory=DuplicateWorkRecord)
    parse_failed: bool = Field(default=False, description="适配器解析是否失败。")
    raw_command_fallback: bool = Field(
        default=False, description="是否回退到通用命令原始输出。"
    )


class MaintenanceInput(BaseModel):
    """一组的维护投入输入。"""

    group: GroupName
    adapter_fix_hours: float = Field(default=0.0, ge=0, description="适配器修复工时（小时）。")
    notes: list[str] = Field(default_factory=list, description="补充说明。")


class FalseReleaseMetrics(BaseModel):
    """错误放行：系统判通过但独立验收失败。"""

    count: int = 0
    system_passed_count: int = 0
    total_attempts: int = 0
    rate_among_system_passed: float = 0.0
    rate_among_attempts: float = 0.0


class UnitSuccessCostMetrics(BaseModel):
    """单位成功成本：全部尝试成本 ÷ 独立验收成功数。"""

    total_tokens: int = 0
    total_cost: float = 0.0
    success_count: int = 0
    failed_count: int = 0
    unit_success_tokens: float | None = None
    unit_success_cost: float | None = None
    no_successes: bool = False
    failure_note: str = ""


class DeliveryTimeMetrics(BaseModel):
    """交付时间：成功尝试的中位数与高分位，另报超时率。"""

    delivered_count: int = 0
    median_seconds: float | None = None
    p90_seconds: float | None = None
    high_percentile: float = 0.9
    timeout_count: int = 0
    timeout_rate: float = 0.0
    total_attempts: int = 0


class DuplicateWorkMetrics(BaseModel):
    """重复工作汇总。"""

    evidence_rereads: int = 0
    env_probes: int = 0
    duplicate_check_runs: int = 0
    total: int = 0
    mean_per_attempt: float = 0.0


class MaintenanceMetrics(BaseModel):
    """维护成本：修复工时、解析失败率与通用命令回退率。"""

    adapter_fix_hours: float = 0.0
    parse_failed_count: int = 0
    parse_failure_rate: float = 0.0
    raw_command_fallback_count: int = 0
    raw_command_fallback_rate: float = 0.0


class GroupMetrics(BaseModel):
    """单组完整指标。"""

    group: str
    label: str = ""
    attempts: int = 0
    successes: int = 0
    false_release: FalseReleaseMetrics = Field(default_factory=FalseReleaseMetrics)
    unit_success: UnitSuccessCostMetrics = Field(default_factory=UnitSuccessCostMetrics)
    delivery_time: DeliveryTimeMetrics = Field(default_factory=DeliveryTimeMetrics)
    duplicate_work: DuplicateWorkMetrics = Field(default_factory=DuplicateWorkMetrics)
    maintenance: MaintenanceMetrics = Field(default_factory=MaintenanceMetrics)
    warnings: list[str] = Field(default_factory=list)


class MetricsThresholds(BaseModel):
    """阈值配置：用于生成可执行的提示，不自动替用户做决定。"""

    max_false_release_count: int = Field(
        default=0, ge=0, description="允许的错误放行次数阈值；超过此值提示先查清。"
    )
    max_maintenance_hours: float = Field(
        default=8.0, ge=0, description="适配器修复工时上限提示（小时）。"
    )
    min_improvement_pct: float = Field(
        default=10.0, ge=0, description="单位成功成本/交付时间“明显获益”的最小改善百分比。"
    )
    high_percentile: float = Field(
        default=0.9, gt=0.5, lt=1.0, description="交付时间高分位，默认 p90。"
    )


class MetricsReport(BaseModel):
    """三组结构化指标报告与对照/阈值提示。"""

    groups: dict[str, GroupMetrics] = Field(default_factory=dict)
    comparison: dict[str, Any] = Field(default_factory=dict)
    threshold_hints: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


def compute_group_metrics(
    group: GroupName,
    attempts: Sequence[AttemptSample],
    *,
    adapter_fix_hours: float = 0.0,
    high_percentile: float = 0.9,
    thresholds: MetricsThresholds | None = None,
) -> GroupMetrics:
    """计算单组五类指标；纯函数、确定性。"""
    limits = thresholds or MetricsThresholds(high_percentile=high_percentile)
    high_p = high_percentile if thresholds is None else limits.high_percentile
    total_attempts = len(attempts)
    successes = sum(1 for item in attempts if item.acceptance_passed)
    system_passed_count = sum(1 for item in attempts if item.system_passed)
    false_releases = sum(
        1 for item in attempts if item.system_passed and not item.acceptance_passed
    )
    failed_count = total_attempts - successes

    false_release = FalseReleaseMetrics(
        count=false_releases,
        system_passed_count=system_passed_count,
        total_attempts=total_attempts,
        rate_among_system_passed=_rate(false_releases, system_passed_count),
        rate_among_attempts=_rate(false_releases, total_attempts),
    )

    total_tokens = sum(item.tokens for item in attempts)
    total_cost = sum(item.cost for item in attempts)
    unit_success = UnitSuccessCostMetrics(
        total_tokens=total_tokens,
        total_cost=total_cost,
        success_count=successes,
        failed_count=failed_count,
    )
    if successes == 0:
        unit_success.no_successes = True
        unit_success.failure_note = (
            f"独立验收成功数为 0（共 {total_attempts} 次尝试，全部失败；"
            f"其中错误放行 {false_releases} 次）：单列失败情况，不计算单位成功成本。"
        )
    else:
        unit_success.unit_success_tokens = total_tokens / successes
        unit_success.unit_success_cost = total_cost / successes

    delivered_durations = [
        item.duration_seconds
        for item in attempts
        if item.acceptance_passed and not item.timed_out
    ]
    timeout_count = sum(1 for item in attempts if item.timed_out)
    delivery_time = DeliveryTimeMetrics(
        delivered_count=len(delivered_durations),
        median_seconds=percentile(delivered_durations, 0.5),
        p90_seconds=percentile(delivered_durations, high_p),
        high_percentile=high_p,
        timeout_count=timeout_count,
        timeout_rate=_rate(timeout_count, total_attempts),
        total_attempts=total_attempts,
    )

    evidence_rereads = sum(item.duplicate_work.evidence_rereads for item in attempts)
    env_probes = sum(item.duplicate_work.env_probes for item in attempts)
    duplicate_check_runs = sum(item.duplicate_work.duplicate_check_runs for item in attempts)
    duplicate_total = evidence_rereads + env_probes + duplicate_check_runs
    duplicate_work = DuplicateWorkMetrics(
        evidence_rereads=evidence_rereads,
        env_probes=env_probes,
        duplicate_check_runs=duplicate_check_runs,
        total=duplicate_total,
        mean_per_attempt=duplicate_total / total_attempts if total_attempts else 0.0,
    )

    parse_failed_count = sum(1 for item in attempts if item.parse_failed)
    fallback_count = sum(1 for item in attempts if item.raw_command_fallback)
    maintenance = MaintenanceMetrics(
        adapter_fix_hours=adapter_fix_hours,
        parse_failed_count=parse_failed_count,
        parse_failure_rate=_rate(parse_failed_count, total_attempts),
        raw_command_fallback_count=fallback_count,
        raw_command_fallback_rate=_rate(fallback_count, total_attempts),
    )

    warnings: list[str] = []
    if false_release.count > limits.max_false_release_count:
        warnings.append(
            f"错误放行 {false_release.count} 次（占系统判通过 {system_passed_count} 次的 "
            f"{false_release.rate_among_system_passed:.1%}）：应先查清漏报原因，再考虑推广该组。"
        )
    if unit_success.no_successes:
        warnings.append(unit_success.failure_note)
    if adapter_fix_hours > limits.max_maintenance_hours:
        warnings.append(
            f"适配器修复工时 {adapter_fix_hours:g} 小时超过阈值 "
            f"{limits.max_maintenance_hours:g} 小时：需评估维护投入是否超过节省。"
        )
    return GroupMetrics(
        group=group,
        label=GROUP_LABELS.get(group, group),
        attempts=total_attempts,
        successes=successes,
        false_release=false_release,
        unit_success=unit_success,
        delivery_time=delivery_time,
        duplicate_work=duplicate_work,
        maintenance=maintenance,
        warnings=warnings,
    )


def _improvement_pct(base: float | None, candidate: float | None) -> float | None:
    """候选相对基线的改善百分比（越低越好）；无法比较返回 None。"""
    if base is None or candidate is None or base <= 0:
        return None
    return (base - candidate) / base * 100.0


def build_metrics_report(
    samples: Sequence[AttemptSample],
    *,
    maintenance: Sequence[MaintenanceInput] | None = None,
    thresholds: MetricsThresholds | None = None,
) -> MetricsReport:
    """计算三组指标并生成对照说明与阈值提示。"""
    limits = thresholds or MetricsThresholds()
    grouped: dict[str, list[AttemptSample]] = {}
    for sample in samples:
        grouped.setdefault(sample.group, []).append(sample)
    fix_hours: dict[str, float] = {}
    for item in maintenance or ():
        fix_hours[item.group] = fix_hours.get(item.group, 0.0) + item.adapter_fix_hours

    groups: dict[str, GroupMetrics] = {}
    for group in ("control", "adapted", "collaborative"):
        if group not in grouped:
            continue
        groups[group] = compute_group_metrics(
            group,  # type: ignore[arg-type]
            grouped[group],
            adapter_fix_hours=fix_hours.get(group, 0.0),
            thresholds=limits,
        )

    hints: list[str] = []
    notes: list[str] = [
        "指标仅基于提供的样本计算；每组应固定起始提交、模型版本、预算上限和独立验收条件，"
        "并保留失败样本，避免只统计成功样本。",
    ]
    comparison: dict[str, Any] = {}

    for group in ("control", "adapted", "collaborative"):
        metrics = groups.get(group)
        if metrics is None:
            continue
        hints.extend(metrics.warnings)

    control = groups.get("control")
    adapted = groups.get("adapted")
    collab = groups.get("collaborative")
    adapted_benefited = False

    if control is not None and adapted is not None:
        cost_improve = _improvement_pct(
            control.unit_success.unit_success_tokens,
            adapted.unit_success.unit_success_tokens,
        )
        delivery_improve = _improvement_pct(
            control.delivery_time.median_seconds, adapted.delivery_time.median_seconds
        )
        p90_improve = _improvement_pct(
            control.delivery_time.p90_seconds, adapted.delivery_time.p90_seconds
        )
        duplicate_base = control.duplicate_work.mean_per_attempt
        duplicate_candidate = adapted.duplicate_work.mean_per_attempt
        duplicate_improve = (
            (duplicate_base - duplicate_candidate) / duplicate_base * 100.0
            if duplicate_base > 0
            else None
        )
        comparison["adapted_vs_control"] = {
            "false_release_count_delta": (
                adapted.false_release.count - control.false_release.count
            ),
            "unit_success_tokens_improvement_pct": cost_improve,
            "delivery_median_improvement_pct": delivery_improve,
            "delivery_p90_improvement_pct": p90_improve,
            "duplicate_work_improvement_pct": duplicate_improve,
        }
        if adapted.false_release.count > control.false_release.count:
            hints.append(
                "适配组错误放行多于对照组"
                f"（{adapted.false_release.count} > {control.false_release.count}）："
                "应先查清摘要漏报，再考虑推广。"
            )
        if control.unit_success.no_successes or adapted.unit_success.no_successes:
            if adapted.unit_success.no_successes:
                hints.append(
                    "适配组独立验收成功数为 0：无法比较单位成功成本，只单列失败情况。"
                )
        elif cost_improve is not None:
            if cost_improve >= limits.min_improvement_pct and (
                adapted.false_release.count <= control.false_release.count
            ):
                adapted_benefited = True
                hints.append(
                    f"适配组单位成功成本较对照组降低 {cost_improve:.1f}%"
                    f"（达到 {limits.min_improvement_pct:g}% 阈值），且错误放行未增加："
                    "可视为明显获益。"
                )
            elif cost_improve < 0:
                hints.append(
                    f"适配组单位成功成本高于对照组（增加 {-cost_improve:.1f}%）："
                    "需要权衡封装带来的收益与成本。"
                )
        if duplicate_improve is not None and duplicate_improve <= 0:
            hints.append(
                "适配组重复工作未少于对照组（改善 "
                f"{duplicate_improve:.1f}%）：适配器可能没有真正消除重复判断。"
            )

    if adapted is not None and collab is not None:
        cost_improve = _improvement_pct(
            adapted.unit_success.unit_success_tokens,
            collab.unit_success.unit_success_tokens,
        )
        median_improve = _improvement_pct(
            adapted.delivery_time.median_seconds, collab.delivery_time.median_seconds
        )
        p90_improve = _improvement_pct(
            adapted.delivery_time.p90_seconds, collab.delivery_time.p90_seconds
        )
        comparison["collaborative_vs_adapted"] = {
            "false_release_count_delta": (
                collab.false_release.count - adapted.false_release.count
            ),
            "unit_success_tokens_improvement_pct": cost_improve,
            "delivery_median_improvement_pct": median_improve,
            "delivery_p90_improvement_pct": p90_improve,
            "maintenance_hours_delta": (
                collab.maintenance.adapter_fix_hours - adapted.maintenance.adapter_fix_hours
            ),
        }
        if collab.false_release.count > adapted.false_release.count:
            hints.append(
                "协作组错误放行多于适配组"
                f"（{collab.false_release.count} > {adapted.false_release.count}）："
                "应先查清漏报原因再推广。"
            )
        collab_improved = any(
            value is not None and value >= limits.min_improvement_pct
            for value in (median_improve, p90_improve)
        ) or (cost_improve is not None and cost_improve >= limits.min_improvement_pct)
        extra_cost = (
            cost_improve is None or cost_improve <= 0
        ) and (median_improve is None or median_improve <= 0)
        if adapted_benefited and extra_cost and not collab_improved:
            hints.append(
                "适配组已明显获益，而协作组仅增加成本（单位成功成本/交付时间/维护成本未改善）："
                "建议保留单 Agent 默认路径，把并行留给确实可以拆分的工作。"
            )
        elif collab_improved and collab.false_release.count <= adapted.false_release.count:
            hints.append(
                "协作组在交付时间或单位成功成本上有改善：并行协作可能有效，"
                "但仍需确认维护成本与错误放行可接受。"
            )

    if not hints:
        hints.append("当前样本未触发阈值提示；继续保留失败样本并扩大样本量后再判断。")

    return MetricsReport(groups=groups, comparison=comparison, threshold_hints=hints, notes=notes)


def compute_metrics_report(
    samples: Sequence[AttemptSample] | Sequence[Mapping[str, Any]],
    *,
    maintenance: Sequence[MaintenanceInput | Mapping[str, Any]] | None = None,
    thresholds: MetricsThresholds | Mapping[str, Any] | None = None,
) -> MetricsReport:
    """接受模型/字典输入的便捷入口（供工具调用）。"""
    parsed_samples = [
        item if isinstance(item, AttemptSample) else AttemptSample.model_validate(dict(item))
        for item in samples
    ]
    parsed_maintenance: list[MaintenanceInput] = []
    for item in maintenance or ():
        if isinstance(item, MaintenanceInput):
            parsed_maintenance.append(item)
        else:
            parsed_maintenance.append(MaintenanceInput.model_validate(dict(item)))
    parsed_thresholds: MetricsThresholds | None
    if thresholds is None or isinstance(thresholds, MetricsThresholds):
        parsed_thresholds = thresholds
    else:
        parsed_thresholds = MetricsThresholds.model_validate(dict(thresholds))
    return build_metrics_report(
        parsed_samples, maintenance=parsed_maintenance, thresholds=parsed_thresholds
    )
