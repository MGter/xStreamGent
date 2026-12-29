"""单 Agent / 多 Agent / Swarm 配对对照评测框架。

在固定任务集合、重复次数、模型、思考强度、权限模式与 Harness 指纹下，
配对评估 4 种执行策略并输出可复现的统计与置信区间：

- ``single``：单 Agent 直接执行；
- ``subagent_readonly``：主 Agent + 只读调查子代理；
- ``subagent_worktree``：主 Agent + 独立 Worktree 写入子代理；
- ``swarm_verified``：Swarm + 独立 verifier 验收。

用法示例（在仓库根目录）::

    # 离线自检（无需真实模型费用，全流程跑通并输出 Markdown + JSON）
    uv run python evals/paired_benchmark.py --fake --repeat 3 --output /tmp/bench.json

    # 指定策略与任务子集
    uv run python evals/paired_benchmark.py --fake --strategies single,swarm_verified \\
        --filter py- --repeat 2 --output /tmp/bench_sub.json

    # 跨两次实验结果文件进行配对比较（自动检测不可比较告警）
    uv run python evals/paired_benchmark.py --compare /tmp/a.json /tmp/b.json
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent
RESULTS_DIR = EVALS_DIR / "results"
MAX_CHECK_OUTPUT = 2000
WILSON_Z_95 = 1.959963984540054


@dataclass(frozen=True)
class StrategySpec:
    """一种对照策略的元信息与提示词附加指令。"""

    name: str
    title: str
    description: str
    instruction: str
    uses_subagent: bool = False
    uses_worktree: bool = False
    uses_swarm: bool = False
    uses_verifier: bool = False


STRATEGIES: dict[str, StrategySpec] = {
    "single": StrategySpec(
        name="single",
        title="单 Agent",
        description="单 Agent 顺序执行读取、修改与验证。",
        instruction=(
            "[benchmark strategy: single] Do not delegate to subagents or start a swarm. "
            "Complete the task directly in this single agent session."
        ),
    ),
    "subagent_readonly": StrategySpec(
        name="subagent_readonly",
        title="主 Agent + 只读子代理",
        description="主 Agent 负责修改与验证，只读子代理隔离调查与取证。",
        instruction=(
            "[benchmark strategy: subagent_readonly] Delegate read-only investigation, "
            "file tracing, or hypothesis checks to read-only subagent(s), then perform "
            "edits and final verification in the main agent."
        ),
        uses_subagent=True,
    ),
    "subagent_worktree": StrategySpec(
        name="subagent_worktree",
        title="主 Agent + Worktree 子代理",
        description='主 Agent 将写入任务派发到独立 isolation="worktree" 子代理，审阅后合并验证。',
        instruction=(
            "[benchmark strategy: subagent_worktree] Delegate file edits to subagent(s) "
            'with isolation="worktree", review the diff, apply cleanly, and verify in '
            "the main workspace."
        ),
        uses_subagent=True,
        uses_worktree=True,
    ),
    "swarm_verified": StrategySpec(
        name="swarm_verified",
        title="分支协作 + 独立验收",
        description="使用 branch_spawn 派发 worker，并配置独立 verifier 通过 branch_review 验收。",
        instruction=(
            "[benchmark strategy: swarm_verified] Use branch_spawn with worker(s) and an "
            "independent verifier role that runs checks and approves/rejects via "
            "branch_review before finalizing."
        ),
        uses_swarm=True,
        uses_verifier=True,
    ),
}

OBSERVER_SCHEMA_VERSION = 2
STRATEGY_SCHEMA_VERSION = 2

DEFAULT_STRATEGIES: tuple[str, ...] = (
    "single",
    "subagent_readonly",
    "subagent_worktree",
    "swarm_verified",
)

# 跨报告对比时用于判定“是否可比较”的核心指纹字段
STRICT_COMPARABILITY_FIELDS: tuple[str, ...] = (
    "task_set_hash",
    "repeat",
    "model",
    "reasoning_effort",
    "harness_dirty",
)
SECONDARY_COMPARABILITY_FIELDS: tuple[str, ...] = (
    "harness_git_sha",
    "permission_mode",
    "prompt_hash",
    "tools_hash",
)


def _load_eval_runner() -> Any:
    """动态加载 evals/run.py，复用任务发现、工作区准备、检查与会话统计。"""
    mod_name = "xsgent_evals_run_shared"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, EVALS_DIR / "run.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载评测运行器：{EVALS_DIR / 'run.py'}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _sha256_text(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _sha256_json(data: Any, length: int = 16) -> str:
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _sha256_text(payload, length=length)


# ---------------- 实验指纹 ----------------


def compute_task_set_hash(tasks: Sequence[Any]) -> str:
    """对任务集合（ID、task.toml 原文与 files/ 文件内容哈希）计算稳定指纹。"""
    h = hashlib.sha256()
    for task in sorted(tasks, key=lambda t: t.id):
        h.update(f"TASK:{task.id}\n".encode())
        toml_path = Path(task.dir) / "task.toml"
        if toml_path.is_file():
            h.update(toml_path.read_bytes())
        files_dir = Path(task.files_dir)
        if files_dir.is_dir():
            for fp in sorted(p for p in files_dir.rglob("*") if p.is_file()):
                rel = fp.relative_to(files_dir).as_posix()
                h.update(f"FILE:{rel}\n".encode())
                h.update(fp.read_bytes())
    return h.hexdigest()[:16]


def compute_prompt_hash(tasks: Sequence[Any]) -> str:
    """对基准任务提示词集合计算稳定指纹。"""
    pairs = [[t.id, t.prompt] for t in sorted(tasks, key=lambda t: t.id)]
    return _sha256_json(pairs, length=16)


def compute_tools_hash() -> str:
    """对内置默认工具 Schema 计算稳定指纹。"""
    try:
        from xsgent.agent.tools import build_default_registry

        with tempfile.TemporaryDirectory(prefix="xsgent-tools-hash-") as tmp:
            schemas = build_default_registry(Path(tmp)).schemas()
        return _sha256_json(schemas, length=16)
    except Exception:
        return "unavailable"


def _read_harness_git_info() -> dict[str, Any]:
    """读取 Harness 版本指纹（优先复用 xsgent.agent.telemetry.harness_fingerprint）。"""
    try:
        from xsgent.agent.telemetry import harness_fingerprint

        fp = harness_fingerprint()
        return {
            "harness_git_sha": fp.get("harness_git_sha"),
            "harness_dirty": bool(fp.get("harness_dirty", False)),
            "harness_source_hash": fp.get("harness_source_hash"),
        }
    except Exception:
        return {
            "harness_git_sha": None,
            "harness_dirty": False,
            "harness_source_hash": None,
        }


def build_experiment_fingerprint(
    tasks: Sequence[Any],
    *,
    model: str | None,
    reasoning_effort: str | None,
    permission_mode: str,
    repeat: int,
    tools_hash: str | None = None,
    prompt_hash: str | None = None,
    task_set_hash: str | None = None,
    harness_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成完整实验指纹，用于严格控制实验变量与可比性校验。"""
    hinfo = dict(harness_info) if harness_info is not None else _read_harness_git_info()
    return {
        "harness_git_sha": hinfo.get("harness_git_sha"),
        "harness_dirty": bool(hinfo.get("harness_dirty", False)),
        "harness_source_hash": hinfo.get("harness_source_hash"),
        "model": model or "unknown",
        "reasoning_effort": reasoning_effort or "default",
        "permission_mode": permission_mode,
        "repeat": int(repeat),
        "task_set_hash": task_set_hash or compute_task_set_hash(tasks),
        "prompt_hash": prompt_hash or compute_prompt_hash(tasks),
        "tools_hash": tools_hash or compute_tools_hash(),
    }


def _split_comparability(
    fp_a: dict[str, Any],
    fp_b: dict[str, Any],
    *,
    allow_commit_diff: bool = False,
) -> tuple[list[str], list[str]]:
    """检查两组实验指纹的可比性，返回 (不可比较原因列表, 实验自变量说明列表)。

    ``allow_commit_diff=True`` 时，将 ``harness_git_sha``（及双方均干净时的
    ``harness_source_hash``）视为跨提交实验自变量而非混杂因素。
    """
    reasons: list[str] = []
    independent_vars: list[str] = []
    for key in STRICT_COMPARABILITY_FIELDS:
        va = fp_a.get(key)
        vb = fp_b.get(key)
        if va != vb:
            reasons.append(f"{key} 不一致：{va!r} vs {vb!r}")
    either_dirty = bool(fp_a.get("harness_dirty") or fp_b.get("harness_dirty"))
    if fp_a.get("harness_source_hash") != fp_b.get("harness_source_hash"):
        if either_dirty:
            reasons.append(
                "harness_source_hash 不一致："
                f"{fp_a.get('harness_source_hash')!r} vs {fp_b.get('harness_source_hash')!r}"
            )
        elif allow_commit_diff:
            independent_vars.append(
                "harness_source_hash（实验自变量）："
                f"{fp_a.get('harness_source_hash')!r} vs {fp_b.get('harness_source_hash')!r}"
            )
    for key in SECONDARY_COMPARABILITY_FIELDS:
        va = fp_a.get(key)
        vb = fp_b.get(key)
        if va is not None and vb is not None and va != vb:
            if key == "harness_git_sha" and allow_commit_diff:
                independent_vars.append(f"harness_git_sha（实验自变量）：{va!r} vs {vb!r}")
            else:
                reasons.append(f"{key} 不一致：{va!r} vs {vb!r}")
    return reasons, independent_vars


def check_comparability(
    fp_a: dict[str, Any],
    fp_b: dict[str, Any],
    *,
    allow_commit_diff: bool = False,
) -> list[str]:
    """检查两组实验指纹是否可公平比较，返回全部不可比较原因。"""
    reasons, _ = _split_comparability(fp_a, fp_b, allow_commit_diff=allow_commit_diff)
    return reasons


# ---------------- 统计与置信区间 ----------------


def _percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(max(0.0, float(v)) for v in values)
    n = len(ordered)
    if n == 1:
        return round(ordered[0], 4)
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 4)


def _mean(values: Sequence[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def wilson_ci_95(wins: int, total: int, z: float = WILSON_Z_95) -> dict[str, float] | None:
    """二项比例的 Wilson 95% 置信区间；total<=0 返回 None。"""
    if total <= 0:
        return None
    p = wins / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    return {
        "low": round(max(0.0, center - margin), 4),
        "high": round(min(1.0, center + margin), 4),
    }


def paired_bootstrap_ci_95(
    diffs: Sequence[float],
    *,
    iterations: int = 2000,
    seed: int = 42,
) -> dict[str, Any] | None:
    """配对差值的确定性 Bootstrap 95% 置信区间；空列表返回 None。"""
    n = len(diffs)
    if n == 0:
        return None
    if n == 1:
        val = round(float(diffs[0]), 4)
        return {"low": val, "high": val, "iterations": 0, "seed": seed}
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(iterations):
        sample_sum = 0.0
        for _ in range(n):
            sample_sum += float(diffs[rng.randrange(n)])
        means.append(sample_sum / n)
    means.sort()
    lo_idx = int(0.025 * (iterations - 1))
    hi_idx = int(0.975 * (iterations - 1))
    return {
        "low": round(means[lo_idx], 4),
        "high": round(means[hi_idx], 4),
        "iterations": iterations,
        "seed": seed,
    }


def summarize_strategy(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """按策略汇总通过率、pass@k、pass^k、成功任务成本、费用覆盖率、耗时分位与审批率。"""
    if not records:
        return {
            "runs": 0,
            "tasks": 0,
            "passed_runs": 0,
            "pass_rate": None,
            "pass_at_k": None,
            "pass_pow_k": None,
            "cost_per_successful_task": None,
            "cost_coverage": 0.0,
            "total_cost_usd": None,
            "duration_p50_s": None,
            "duration_p90_s": None,
            "duration_p95_s": None,
            "tokens_mean": None,
            "usage_coverage": 0.0,
            "human_intervention_rate": 0.0,
            "approval_denied_rate": 0.0,
            "telemetry_known": 0,
            "telemetry_unknown": 0,
            "telemetry_coverage": 0.0,
            "strategy_adherence_rate": None,
        }

    by_task: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_task.setdefault(str(rec["task"]), []).append(rec)

    total_runs = len(records)
    passed_runs = sum(1 for r in records if r.get("passed"))
    pass_at_k_vals = [1.0 if any(r.get("passed") for r in rs) else 0.0 for rs in by_task.values()]
    pass_pow_k_vals = [1.0 if all(r.get("passed") for r in rs) else 0.0 for rs in by_task.values()]

    cost_records = [r for r in records if isinstance(r.get("cost_usd"), int | float)]
    cost_coverage = len(cost_records) / total_runs
    total_cost = sum(float(r["cost_usd"]) for r in cost_records) if cost_records else None
    passed_with_cost = sum(1 for r in cost_records if r.get("passed"))
    cost_per_success = (
        round(total_cost / passed_with_cost, 6)
        if total_cost is not None and passed_with_cost > 0
        else None
    )

    durations = [
        float(r["duration_s"]) for r in records if isinstance(r.get("duration_s"), int | float)
    ]
    tok_vals = [
        float(r["tokens"]["total_tokens"])
        for r in records
        if isinstance(r.get("tokens"), dict)
        and isinstance(r["tokens"].get("total_tokens"), int | float)
    ]

    intervened = sum(
        1
        for r in records
        if (r.get("approvals_asked") or 0) > 0 or (r.get("approvals_denied") or 0) > 0
    )
    denied = sum(1 for r in records if (r.get("approvals_denied") or 0) > 0)
    adherence_flags = [
        bool(r["strategy_adhered"]) for r in records if isinstance(r.get("strategy_adhered"), bool)
    ]

    return {
        "runs": total_runs,
        "tasks": len(by_task),
        "passed_runs": passed_runs,
        "pass_rate": round(passed_runs / total_runs, 4),
        "pass_at_k": round(sum(pass_at_k_vals) / len(pass_at_k_vals), 4),
        "pass_pow_k": round(sum(pass_pow_k_vals) / len(pass_pow_k_vals), 4),
        "cost_per_successful_task": cost_per_success,
        "cost_coverage": round(cost_coverage, 4),
        "total_cost_usd": round(total_cost, 6) if total_cost is not None else None,
        "duration_p50_s": _percentile(durations, 0.50),
        "duration_p90_s": _percentile(durations, 0.90),
        "duration_p95_s": _percentile(durations, 0.95),
        "tokens_mean": round(sum(tok_vals) / len(tok_vals), 1) if tok_vals else None,
        "usage_coverage": round(len(tok_vals) / total_runs, 4),
        "human_intervention_rate": round(intervened / total_runs, 4),
        "approval_denied_rate": round(denied / total_runs, 4),
        "telemetry_known": len(adherence_flags),
        "telemetry_unknown": total_runs - len(adherence_flags),
        "telemetry_coverage": round(len(adherence_flags) / total_runs, 4),
        "strategy_adherence_rate": (
            round(sum(1 for f in adherence_flags if f) / len(adherence_flags), 4)
            if adherence_flags
            else None
        ),
    }


def compare_paired(
    strategy_a: str,
    records_a: Sequence[dict[str, Any]],
    strategy_b: str,
    records_b: Sequence[dict[str, Any]],
    *,
    fingerprint_a: dict[str, Any] | None = None,
    fingerprint_b: dict[str, Any] | None = None,
    allow_commit_diff: bool = False,
    seed: int = 42,
    bootstrap_iterations: int = 2000,
) -> dict[str, Any]:
    """仅在共同任务集合上对两种策略做配对比较，输出胜负平、置信区间与不可比较告警。"""
    tasks_a = {str(r["task"]) for r in records_a}
    tasks_b = {str(r["task"]) for r in records_b}
    common_tasks = sorted(tasks_a & tasks_b)
    only_a = sorted(tasks_a - tasks_b)
    only_b = sorted(tasks_b - tasks_a)

    map_a = {
        (str(r["task"]), int(r.get("attempt", 1))): r
        for r in records_a
        if str(r["task"]) in common_tasks
    }
    map_b = {
        (str(r["task"]), int(r.get("attempt", 1))): r
        for r in records_b
        if str(r["task"]) in common_tasks
    }
    common_keys = sorted(set(map_a) & set(map_b))
    unmatched_pairs = len(set(map_a) ^ set(map_b))

    wins = losses = tie_both_pass = tie_both_fail = 0
    diffs: list[float] = []
    for key in common_keys:
        pa = bool(map_a[key].get("passed"))
        pb = bool(map_b[key].get("passed"))
        diffs.append((1.0 if pa else 0.0) - (1.0 if pb else 0.0))
        if pa and not pb:
            wins += 1
        elif pb and not pa:
            losses += 1
        elif pa and pb:
            tie_both_pass += 1
        else:
            tie_both_fail += 1

    ties = tie_both_pass + tie_both_fail
    decisive = wins + losses
    total_pairs = len(common_keys)
    win_rate = round(wins / decisive, 4) if decisive > 0 else None
    overall_win_rate = round(wins / total_pairs, 4) if total_pairs > 0 else None
    pass_rate_a = (
        round(sum(1 for k in common_keys if map_a[k].get("passed")) / total_pairs, 4)
        if total_pairs > 0
        else None
    )
    pass_rate_b = (
        round(sum(1 for k in common_keys if map_b[k].get("passed")) / total_pairs, 4)
        if total_pairs > 0
        else None
    )
    pass_rate_diff = _mean(diffs)

    incomparable_reasons: list[str] = []
    independent_variables: list[str] = []
    if fingerprint_a is not None and fingerprint_b is not None:
        reasons, ind_vars = _split_comparability(
            fingerprint_a, fingerprint_b, allow_commit_diff=allow_commit_diff
        )
        incomparable_reasons.extend(reasons)
        independent_variables.extend(ind_vars)
    if only_a or only_b:
        incomparable_reasons.append(
            f"任务集合存在非共同任务：仅 {strategy_a} 含 {only_a}，仅 {strategy_b} 含 {only_b}"
        )
    if unmatched_pairs > 0:
        incomparable_reasons.append(f"存在 {unmatched_pairs} 个未配对的 (task, attempt) 样本")

    return {
        "strategy_a": strategy_a,
        "strategy_b": strategy_b,
        "common_tasks": common_tasks,
        "common_task_count": len(common_tasks),
        "only_in_a_tasks": only_a,
        "only_in_b_tasks": only_b,
        "total_pairs": total_pairs,
        "unmatched_pairs": unmatched_pairs,
        "wins": wins,
        "ties": ties,
        "tie_both_pass": tie_both_pass,
        "tie_both_fail": tie_both_fail,
        "losses": losses,
        "decisive_pairs": decisive,
        "win_rate": win_rate,
        "overall_win_rate": overall_win_rate,
        "win_rate_ci95_wilson": wilson_ci_95(wins, decisive),
        "pass_rate_a": pass_rate_a,
        "pass_rate_b": pass_rate_b,
        "pass_rate_diff": round(pass_rate_diff, 4) if pass_rate_diff is not None else None,
        "pass_rate_diff_ci95_bootstrap": paired_bootstrap_ci_95(
            diffs, iterations=bootstrap_iterations, seed=seed
        ),
        "comparable": len(incomparable_reasons) == 0,
        "incomparable_reasons": incomparable_reasons,
        "independent_variables": independent_variables,
    }


def compare_reports(
    report_a: dict[str, Any],
    report_b: dict[str, Any],
    *,
    strategy_a: str | None = None,
    strategy_b: str | None = None,
    allow_commit_diff: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    """比较两份已保存的 benchmark JSON 报告。"""
    results_a = report_a.get("results_by_strategy") or {}
    results_b = report_b.get("results_by_strategy") or {}
    if not isinstance(results_a, dict) or not isinstance(results_b, dict):
        raise ValueError("报告缺少 results_by_strategy 字典")
    if strategy_a is None:
        strategy_a = next(iter(results_a), "")
    if strategy_b is None:
        strategy_b = strategy_a if strategy_a in results_b else next(iter(results_b), "")
    if strategy_a not in results_a:
        raise ValueError(f"报告 A 中不存在策略 {strategy_a!r}")
    if strategy_b not in results_b:
        raise ValueError(f"报告 B 中不存在策略 {strategy_b!r}")
    return compare_paired(
        f"A:{strategy_a}",
        results_a[strategy_a],
        f"B:{strategy_b}",
        results_b[strategy_b],
        fingerprint_a=report_a.get("fingerprint"),
        fingerprint_b=report_b.get("fingerprint"),
        allow_commit_diff=allow_commit_diff,
        seed=seed,
    )


# ---------------- 运行器（真实与离线自检） ----------------


def _strategy_adherence(observed: dict[str, Any], spec: StrategySpec) -> bool | None:
    """判定执行策略是否符合目标策略；遥测缺失/损坏时返回 None（unknown），不伪造合规。"""
    if observed.get("telemetry_status") == "unknown" or observed.get("subagents_spawned") is None:
        return None
    sub_count = int(observed.get("subagents_spawned") or 0)
    wt_used = bool(observed.get("worktree_used"))
    swarm_used = bool(observed.get("swarm_used"))
    verifier_used = bool(observed.get("verifier_used"))
    if spec.uses_swarm:
        if spec.uses_verifier:
            return (swarm_used or sub_count > 0) and verifier_used
        return swarm_used
    if spec.uses_worktree:
        return sub_count > 0 and wt_used
    if spec.uses_subagent:
        return sub_count > 0 and not wt_used and not swarm_used and not verifier_used
    return sub_count == 0 and not swarm_used and not wt_used and not verifier_used


def _unknown_observed(reason: str) -> dict[str, Any]:
    return {
        "telemetry_status": "unknown",
        "telemetry_reason": reason,
        "observer_version": OBSERVER_SCHEMA_VERSION,
        "subagents_spawned": None,
        "worktree_used": None,
        "swarm_used": None,
        "verifier_used": None,
    }


def _observe_strategy_from_session(
    session_id: str | None, *, sessions_dir: Path | None = None
) -> dict[str, Any]:
    """从会话日志与审计结构提取实际观测到的执行策略指标。

    统一解析当前 ``branch/*`` 事件并保留旧 ``swarm/*``、``subagent/*`` 显式兼容；
    会话缺失、空文件、JSONL 损坏或无有效事件时返回 ``telemetry_status="unknown"``，
    绝不补造 0/False 作为策略合规证据。
    """
    if not session_id:
        return _unknown_observed("missing_session_id")
    try:
        from xsgent.agent.session import SessionStore
        from xsgent.app.audit import build_session_audit

        store = SessionStore(sessions_dir)
        path = store.path_for(session_id)
        if not path.is_file():
            return _unknown_observed("session_file_missing")
        raw_lines = [
            line
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        if not raw_lines:
            return _unknown_observed("session_file_empty")

        parsed_events = 0
        corrupt_lines = 0
        spawned_ids: set[str] = set()
        reviewer_targets: dict[str, str] = {}
        review_events: list[dict[str, Any]] = []
        execution_seen = False
        legacy_sub_started = 0
        worktree_used = False
        swarm_used = False
        verifier_used = False

        for line in raw_lines:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                corrupt_lines += 1
                continue
            if not isinstance(ev, dict):
                corrupt_lines += 1
                continue
            parsed_events += 1
            ev_type = str(ev.get("type") or "")
            if ev_type in {
                "turn/completed",
                "tool/executed",
                "branch/spawned",
                "subagent/started",
                "subagent/completed",
            } or ev_type.startswith("swarm/"):
                execution_seen = True
            if ev_type == "branch/spawned":
                bid = str(ev.get("branch_id") or ev.get("child_id") or f"anon-{parsed_events}")
                spawned_ids.add(bid)
                if ev.get("role") == "verifier" and ev.get("reviewer_of"):
                    reviewer_targets[bid] = str(ev["reviewer_of"])
                if ev.get("worktree_id") or ev.get("isolation") == "worktree":
                    worktree_used = True
            elif ev_type == "branch/reviewed":
                review_events.append(ev)
            elif ev_type == "worktree/applied":
                if not bool(ev.get("check_only", False)):
                    worktree_used = True
            elif ev_type == "subagent/started":
                bid = str(ev.get("branch_id") or ev.get("child_id") or ev.get("id") or "")
                if bid:
                    spawned_ids.add(bid)
                else:
                    legacy_sub_started += 1
                if ev.get("isolation") == "worktree" or ev.get("worktree_id"):
                    worktree_used = True
            elif ev_type == "subagent/completed":
                if ev.get("isolation") == "worktree" or isinstance(ev.get("worktree"), dict):
                    worktree_used = True
            elif ev_type.startswith("swarm/"):
                swarm_used = True
                if "review" in ev_type:
                    review_events.append(ev)
            elif ev_type == "tool/executed":
                tool = str(ev.get("tool") or "")
                if tool.startswith("swarm_"):
                    swarm_used = True
            elif ev_type == "message":
                msg = ev.get("message")
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    for tc in msg.get("tool_calls") or ():
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        tname = str((fn or {}).get("name") or "") if isinstance(fn, dict) else ""
                        if tname.startswith("swarm_"):
                            swarm_used = True

        if not execution_seen or corrupt_lines > 0:
            return _unknown_observed(
                "corrupt_jsonl" if corrupt_lines > 0 else "no_execution_events"
            )
        verifier_used = any(
            bool(ev.get("reviewer"))
            and reviewer_targets.get(str(ev["reviewer"])) == str(ev.get("branch_id"))
            and str(ev["reviewer"]) != str(ev.get("branch_id"))
            and ev.get("invalid") is False
            and ev.get("reran_checks") is True
            and isinstance(ev.get("approve"), bool)
            and not ev.get("review_items_waived")
            for ev in review_events
        )

        sub_count = len(spawned_ids) + legacy_sub_started
        try:
            audit = build_session_audit(store, session_id)
            sub_doc = audit.get("subagents") or {}
            sub_summary = sub_doc.get("summary") or {}
            sub_count = max(sub_count, int(sub_summary.get("count") or 0))
            if int(sub_summary.get("worktree_used") or 0) > 0:
                worktree_used = True
            swarm_doc = sub_doc.get("swarm") or {}
            if isinstance(swarm_doc, dict) and any(
                int(swarm_doc.get(k) or 0) > 0
                for k in ("total_tasks", "tasks_total", "agents", "members")
                if isinstance(swarm_doc.get(k), int | float)
            ):
                swarm_used = True
        except Exception:
            pass

        return {
            "telemetry_status": "known",
            "observer_version": OBSERVER_SCHEMA_VERSION,
            "subagents_spawned": sub_count,
            "worktree_used": worktree_used,
            "swarm_used": swarm_used,
            "verifier_used": verifier_used,
        }
    except Exception:
        return _unknown_observed("observer_error")


def _approval_counts_from_session(
    session_id: str | None, *, sessions_dir: Path | None = None
) -> tuple[int, int]:
    """从会话日志提取 (approvals_asked, approvals_denied)。"""
    if not session_id:
        return 0, 0
    try:
        from xsgent.agent.session import SessionStore

        store = SessionStore(sessions_dir)
        path = store.path_for(session_id)
        if not path.is_file():
            return 0, 0
        asked = denied = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "turn/completed":
                counts = ev.get("counts") or {}
                asked += int(counts.get("approvals_asked") or 0)
                denied += int(counts.get("approvals_denied") or 0)
        return asked, denied
    except Exception:
        return 0, 0


def _fake_run_task(
    task: Any,
    strategy: StrategySpec,
    *,
    attempt: int,
    seed: int,
) -> dict[str, Any]:
    """离线自检模式：确定性模拟策略差异，零模型调用、零费用。"""
    digest = hashlib.sha256(f"{seed}:{strategy.name}:{task.id}:{attempt}".encode()).digest()
    roll = int.from_bytes(digest[:2], "big") / 65535.0
    # 模拟不同策略在复杂任务上的合理分布差异
    base_prob = {
        "single": 0.62,
        "subagent_readonly": 0.72,
        "subagent_worktree": 0.78,
        "swarm_verified": 0.86,
    }.get(strategy.name, 0.65)
    passed = roll < base_prob
    tok_mult = {
        "single": 1.0,
        "subagent_readonly": 1.25,
        "subagent_worktree": 1.5,
        "swarm_verified": 1.85,
    }.get(strategy.name, 1.0)
    dur_base = {
        "single": 4.0,
        "subagent_readonly": 5.2,
        "subagent_worktree": 7.0,
        "swarm_verified": 8.5,
    }.get(strategy.name, 5.0)
    total_tokens = int((900 + (digest[2] * 7)) * tok_mult)
    prompt_tokens = int(total_tokens * 0.78)
    completion_tokens = total_tokens - prompt_tokens
    duration_s = round(dur_base + (digest[3] / 255.0) * 4.5, 2)
    cost_usd = round(total_tokens * 0.000012, 6)
    asked = 1 if (digest[4] % 5 == 0) else 0
    denied = 1 if (asked and digest[5] % 3 == 0) else 0
    observed = {
        "telemetry_status": "known",
        "synthetic": True,
        "observer_version": OBSERVER_SCHEMA_VERSION,
        "subagents_spawned": (1 if (strategy.uses_subagent or strategy.uses_swarm) else 0),
        "worktree_used": strategy.uses_worktree,
        "swarm_used": strategy.uses_swarm,
        "verifier_used": strategy.uses_verifier,
    }
    return {
        "strategy": strategy.name,
        "task": task.id,
        "attempt": attempt,
        "exit_code": 0,
        "execution_ok": True,
        "verification_ok": passed,
        "passed": passed,
        "duration_s": duration_s,
        "tokens": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        },
        "cost_usd": cost_usd,
        "turns": 2 + (digest[6] % 4),
        "tool_calls": 4 + (digest[7] % 6),
        "approvals_asked": asked,
        "approvals_denied": denied,
        "strategy_observed": observed,
        "strategy_adhered": _strategy_adherence(observed, strategy),
        "fake": True,
        "check_output": "fake-pass" if passed else "fake-fail",
    }


def _real_run_task(
    runner: Any,
    task: Any,
    strategy: StrategySpec,
    *,
    attempt: int,
    model: str | None,
    reasoning_effort: str | None,
    permission: str,
) -> dict[str, Any]:
    """真实执行一次 xsgent run，复用 evals/run.py 的工作区准备、检查与会话统计。"""
    tmp = Path(tempfile.mkdtemp(prefix=f"xsgent-paired-{strategy.name}-{task.id}-"))
    workspace = tmp / "work"
    home = tmp / "home"  # 隔离评测会话，避免污染真实 ~/.xsgent/sessions
    home.mkdir(parents=True, exist_ok=True)
    runner.prepare_workspace(task, workspace)
    prompt = f"{strategy.instruction}\n\n{task.prompt}"
    command = [
        *runner.xsgent_command(),
        "run",
        "--output-format",
        "json",
        "--permission",
        permission,
        "--cwd",
        str(workspace),
        prompt,
    ]
    env = dict(os.environ)
    env["XSGENT_HOME"] = str(home)
    if model:
        env["XSGENT_MODEL"] = model
    if reasoning_effort:
        env["XSGENT_REASONING_EFFORT"] = reasoning_effort

    record: dict[str, Any] = {
        "strategy": strategy.name,
        "task": task.id,
        "attempt": attempt,
        "fake": False,
    }
    started = time.monotonic()
    payload: dict[str, Any] = {}
    try:
        proc = subprocess.run(
            command,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=task.timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        record["exit_code"] = proc.returncode
        try:
            payload = (
                json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
            )
        except json.JSONDecodeError:
            payload = {}
        if not payload:
            record["error"] = (proc.stderr.strip() or "没有 JSON 输出")[-MAX_CHECK_OUTPUT:]
        elif payload.get("is_error"):
            record["error"] = payload.get("error")
    except subprocess.TimeoutExpired:
        record["exit_code"] = None
        record["error"] = f"超时（{task.timeout}s）"

    record["duration_s"] = round(time.monotonic() - started, 2)
    raw_usage = payload.get("usage")
    if isinstance(raw_usage, dict) and any(
        isinstance(raw_usage.get(k), int | float)
        for k in ("prompt_tokens", "completion_tokens", "total_tokens")
    ):
        record["tokens"] = {
            k: int(raw_usage.get(k, 0))
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
        }
    else:
        record["tokens"] = None

    session_id = payload.get("session_id")
    sessions_dir = home / "sessions"
    s_stats = dict(runner.session_stats(session_id, sessions_dir=sessions_dir))
    combined_tokens = s_stats.pop("combined_tokens", None)
    main_tokens = s_stats.pop("main_tokens", None)
    subagent_tokens = s_stats.pop("subagent_tokens", None)
    if isinstance(combined_tokens, dict) and combined_tokens.get("total_tokens", 0) > 0:
        record["tokens"] = combined_tokens
    record["main_tokens"] = main_tokens
    record["subagent_tokens"] = subagent_tokens
    record.update(s_stats)
    asked, denied = _approval_counts_from_session(session_id, sessions_dir=sessions_dir)
    record["approvals_asked"] = asked
    record["approvals_denied"] = denied
    observed = _observe_strategy_from_session(session_id, sessions_dir=sessions_dir)
    record["strategy_observed"] = observed
    record["strategy_adhered"] = _strategy_adherence(observed, strategy)

    answer = payload.get("result") or ""
    check = runner.run_check(task, workspace, answer)
    execution_ok = record.get("exit_code") == 0 and not record.get("error")
    record["execution_ok"] = execution_ok
    record["verification_ok"] = check.passed
    record["passed"] = bool(execution_ok and check.passed)
    record["check_output"] = check.output
    shutil.rmtree(tmp, ignore_errors=True)
    return record


# ---------------- 报告生成与渲染 ----------------


def run_benchmark(
    tasks: Sequence[Any],
    *,
    strategies: Sequence[str] = DEFAULT_STRATEGIES,
    repeat: int = 1,
    model: str | None = None,
    reasoning_effort: str | None = None,
    permission: str = "workspace-write",
    baseline: str | None = None,
    fake: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    """执行配对对照评测并返回完整报告字典。"""
    if repeat <= 0:
        raise ValueError("repeat 必须为正整数")
    unknown = [s for s in strategies if s not in STRATEGIES]
    if unknown:
        raise ValueError(f"未知策略：{unknown}；可选：{list(STRATEGIES)}")
    if not strategies:
        raise ValueError("至少需要指定一个策略")
    runner = _load_eval_runner()

    effective_model = model or os.environ.get("XSGENT_MODEL") or ("fake-model" if fake else None)
    fingerprint = build_experiment_fingerprint(
        tasks,
        model=effective_model,
        reasoning_effort=reasoning_effort,
        permission_mode=permission,
        repeat=repeat,
    )

    results_by_strategy: dict[str, list[dict[str, Any]]] = {name: [] for name in strategies}
    summary_by_strategy: dict[str, dict[str, Any]] = {}
    strategy_configs: dict[str, dict[str, Any]] = {}
    for name in strategies:
        spec = STRATEGIES[name]
        strategy_configs[name] = {
            "title": spec.title,
            "description": spec.description,
            "strategy_prompt_hash": _sha256_text(spec.instruction),
            "uses_subagent": spec.uses_subagent,
            "uses_worktree": spec.uses_worktree,
            "uses_swarm": spec.uses_swarm,
            "uses_verifier": spec.uses_verifier,
        }

    # 按 (attempt, task, strategy) 交错执行各策略，降低时间漂移偏差
    active_tasks = [t for t in tasks if fake or not t.missing_requirements()]
    for attempt in range(1, repeat + 1):
        for task in active_tasks:
            for name in strategies:
                spec = STRATEGIES[name]
                if fake:
                    rec = _fake_run_task(task, spec, attempt=attempt, seed=seed)
                else:
                    rec = _real_run_task(
                        runner,
                        task,
                        spec,
                        attempt=attempt,
                        model=effective_model,
                        reasoning_effort=reasoning_effort,
                        permission=permission,
                    )
                results_by_strategy[name].append(rec)

    for name in strategies:
        summary_by_strategy[name] = summarize_strategy(results_by_strategy[name])

    base = (
        baseline
        if baseline in results_by_strategy
        else ("single" if "single" in results_by_strategy else strategies[0])
    )
    comparisons: list[dict[str, Any]] = []
    for name in strategies:
        if name == base:
            continue
        comparisons.append(
            compare_paired(
                name,
                results_by_strategy[name],
                base,
                results_by_strategy[base],
                fingerprint_a=fingerprint,
                fingerprint_b=fingerprint,
                seed=seed,
            )
        )

    return {
        "schema_version": 1,
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "fake" if fake else "live",
        "baseline": base,
        "seed": seed,
        "fingerprint": fingerprint,
        "strategy_configs": strategy_configs,
        "results_by_strategy": results_by_strategy,
        "summary_by_strategy": summary_by_strategy,
        "comparisons": comparisons,
    }


def _fmt_pct(val: float | None) -> str:
    return "-" if val is None else f"{val * 100:.1f}%"


def _fmt_num(val: float | None, digits: int = 2) -> str:
    return "-" if val is None else f"{val:.{digits}f}"


def _fmt_ci(ci: dict[str, Any] | None, *, pct: bool = False) -> str:
    if ci is None:
        return "-"
    if pct:
        return f"[{ci['low'] * 100:.1f}%, {ci['high'] * 100:.1f}%]"
    return f"[{ci['low']:+.3f}, {ci['high']:+.3f}]"


def format_report_markdown(report: dict[str, Any]) -> str:
    """将评测报告渲染为 Markdown 摘要与表格。"""
    fp = report.get("fingerprint") or {}
    lines = [
        "# 配对对照评测报告",
        "",
        f"- 模式：`{report.get('mode')}` · 基线策略：`{report.get('baseline')}` · "
        f"时间：`{report.get('started_at')}`",
        "",
        "## 实验指纹",
        "",
        "| 字段 | 值 |",
        "| --- | --- |",
    ]
    for key in (
        "harness_git_sha",
        "harness_dirty",
        "harness_source_hash",
        "model",
        "reasoning_effort",
        "permission_mode",
        "repeat",
        "task_set_hash",
        "prompt_hash",
        "tools_hash",
    ):
        lines.append(f"| `{key}` | `{fp.get(key)}` |")

    lines.extend(
        [
            "",
            "## 策略汇总",
            "",
            "| 策略 | 运行数 | 通过率 | pass@k | pass^k | 策略遵守率 | 成功成本($) | 费用覆盖率 | "
            "P50/P90/P95(s) | Token 均值 | 人工介入/拒绝率 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for name, s in (report.get("summary_by_strategy") or {}).items():
        dur = (
            f"{_fmt_num(s.get('duration_p50_s'), 1)}/"
            f"{_fmt_num(s.get('duration_p90_s'), 1)}/"
            f"{_fmt_num(s.get('duration_p95_s'), 1)}"
        )
        human = (
            f"{_fmt_pct(s.get('human_intervention_rate'))} / "
            f"{_fmt_pct(s.get('approval_denied_rate'))}"
        )
        lines.append(
            f"| `{name}` | {s.get('runs', 0)} | {_fmt_pct(s.get('pass_rate'))} | "
            f"{_fmt_pct(s.get('pass_at_k'))} | {_fmt_pct(s.get('pass_pow_k'))} | "
            f"{_fmt_pct(s.get('strategy_adherence_rate'))} | "
            f"{_fmt_num(s.get('cost_per_successful_task'), 4)} | "
            f"{_fmt_pct(s.get('cost_coverage'))} | "
            f"{dur} | {_fmt_num(s.get('tokens_mean'), 0)} | {human} |"
        )

    comps = report.get("comparisons") or []
    if comps:
        lines.extend(
            [
                "",
                "## 配对比较（共同任务集合）",
                "",
                "| 对比 | 共同任务 | 配对数 | 胜/平/负 | 决胜胜率 (Wilson 95%) | "
                "通过率差 (Bootstrap 95%) | 可比较 |",
                "| --- | ---: | ---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for comp in comps:
            lines.append(format_comparison_row(comp))
            for reason in comp.get("incomparable_reasons") or []:
                lines.append(
                    f"> 不可比较告警（{comp['strategy_a']} vs {comp['strategy_b']}）：{reason}"
                )
    return "\n".join(lines)


def format_comparison_row(comp: dict[str, Any]) -> str:
    wlt = f"{comp['wins']}/{comp['ties']}/{comp['losses']}"
    wr = f"{_fmt_pct(comp.get('win_rate'))} {_fmt_ci(comp.get('win_rate_ci95_wilson'), pct=True)}"
    diff = comp.get("pass_rate_diff")
    diff_str = "-" if diff is None else f"{diff:+.3f}"
    delta = f"{diff_str} {_fmt_ci(comp.get('pass_rate_diff_ci95_bootstrap'))}"
    ok = "是" if comp.get("comparable") else "否"
    return (
        f"| `{comp['strategy_a']}` vs `{comp['strategy_b']}` | {comp['common_task_count']} | "
        f"{comp['total_pairs']} | {wlt} | {wr} | {delta} | {ok} |"
    )


def format_comparison_markdown(comp: dict[str, Any]) -> str:
    """将单次 --compare 结果渲染为 Markdown。"""
    lines = [
        "# 配对报告对比",
        "",
        "| 对比 | 共同任务 | 配对数 | 胜/平/负 | 决胜胜率 (Wilson 95%) | "
        "通过率差 (Bootstrap 95%) | 可比较 |",
        "| --- | ---: | ---: | :---: | :---: | :---: | :---: |",
        format_comparison_row(comp),
    ]
    ind_vars = comp.get("independent_variables") or []
    if ind_vars:
        lines.extend(["", "## 实验自变量（跨提交允许差异）", ""])
        for item in ind_vars:
            lines.append(f"- {item}")
    reasons = comp.get("incomparable_reasons") or []
    if reasons:
        lines.extend(["", "## 不可比较告警", ""])
        for reason in reasons:
            lines.append(f"- {reason}")
    return "\n".join(lines)


# ---------------- CLI ----------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="单 Agent / 多 Agent / Swarm 配对对照评测框架")
    parser.add_argument(
        "--strategies",
        default=",".join(DEFAULT_STRATEGIES),
        help=f"要评测的策略列表，逗号分隔（可选：{', '.join(STRATEGIES)}）",
    )
    parser.add_argument("--filter", help="只跑 id 含这些子串的任务（逗号分隔）")
    parser.add_argument("--repeat", type=int, default=1, help="每个任务重复次数")
    parser.add_argument("--model", help="模型名（通过 XSGENT_MODEL 传入）")
    parser.add_argument("--reasoning-effort", help="思考强度（如 low/medium/high）")
    parser.add_argument("--permission", default="workspace-write", help="权限预设")
    parser.add_argument("--baseline", help="配对比较的基线策略（默认 single）")
    parser.add_argument("--seed", type=int, default=42, help="Bootstrap 与离线自检随机种子")
    parser.add_argument("--fake", action="store_true", help="离线自检模式，不调用真实模型")
    parser.add_argument("--output", type=Path, help="JSON 报告输出路径")
    parser.add_argument("--markdown-output", type=Path, help="可选 Markdown 报告输出路径")
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="标准输出格式",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("A_JSON", "B_JSON"),
        help="对比两个已保存的评测报告文件",
    )
    parser.add_argument("--strategy-a", help="--compare 时指定报告 A 中的策略")
    parser.add_argument("--strategy-b", help="--compare 时指定报告 B 中的策略")
    parser.add_argument(
        "--allow-commit-diff",
        action="store_true",
        help="跨提交对比时将 harness_git_sha 标为实验自变量，仅对混杂变量判不可比",
    )
    args = parser.parse_args(argv)

    if args.compare:
        path_a, path_b = args.compare
        report_a = json.loads(path_a.read_text(encoding="utf-8"))
        report_b = json.loads(path_b.read_text(encoding="utf-8"))
        comp = compare_reports(
            report_a,
            report_b,
            strategy_a=args.strategy_a,
            strategy_b=args.strategy_b,
            allow_commit_diff=args.allow_commit_diff,
            seed=args.seed,
        )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(comp, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.format == "json":
            print(json.dumps(comp, ensure_ascii=False, indent=2))
        else:
            print(format_comparison_markdown(comp))
        return 0

    runner = _load_eval_runner()
    try:
        tasks = runner.discover_tasks(args.filter)
    except Exception as exc:
        print(f"任务加载失败：{exc}", file=sys.stderr)
        return 2
    if not tasks:
        print("没有匹配的任务", file=sys.stderr)
        return 2

    strategies = [s.strip() for s in args.strategies.split(",") if s.strip()]
    report = run_benchmark(
        tasks,
        strategies=strategies,
        repeat=args.repeat,
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        permission=args.permission,
        baseline=args.baseline,
        fake=args.fake,
        seed=args.seed,
    )
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = format_report_markdown(report)
    if args.markdown_output:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_output.write_text(md, encoding="utf-8")
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
