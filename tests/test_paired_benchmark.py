"""配对对照评测框架（evals/paired_benchmark.py）测试。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

EVALS_DIR = Path(__file__).resolve().parents[1] / "evals"


def _load_bench() -> Any:
    mod_name = "xsgent_evals_paired_benchmark_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, EVALS_DIR / "paired_benchmark.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


bench = _load_bench()

REQUIRED_FINGERPRINT_KEYS = {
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
}


def test_fake_end_to_end_four_strategies_and_fingerprint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--fake 端到端跑通 4 种策略，输出完整实验指纹、统计指标与 Markdown/JSON。"""
    out_json = tmp_path / "paired.json"
    out_md = tmp_path / "paired.md"
    code = bench.main(
        [
            "--fake",
            "--strategies",
            "single,subagent_readonly,subagent_worktree,swarm_verified",
            "--repeat",
            "3",
            "--model",
            "bench-model-v1",
            "--reasoning-effort",
            "medium",
            "--seed",
            "123",
            "--output",
            str(out_json),
            "--markdown-output",
            str(out_md),
        ]
    )
    assert code == 0
    report = json.loads(out_json.read_text(encoding="utf-8"))
    stdout = capsys.readouterr().out
    md = out_md.read_text(encoding="utf-8")

    assert REQUIRED_FINGERPRINT_KEYS.issubset(report["fingerprint"].keys())
    assert report["fingerprint"]["model"] == "bench-model-v1"
    assert report["fingerprint"]["reasoning_effort"] == "medium"
    assert report["fingerprint"]["repeat"] == 3
    assert set(report["summary_by_strategy"].keys()) == {
        "single",
        "subagent_readonly",
        "subagent_worktree",
        "swarm_verified",
    }

    for summary in report["summary_by_strategy"].values():
        assert summary["runs"] > 0
        assert 0.0 <= summary["pass_rate"] <= 1.0
        assert 0.0 <= summary["pass_at_k"] <= 1.0
        assert 0.0 <= summary["pass_pow_k"] <= 1.0
        assert summary["cost_coverage"] == 1.0
        assert summary["duration_p50_s"] <= summary["duration_p90_s"] <= summary["duration_p95_s"]
        assert summary["tokens_mean"] is not None
        assert 0.0 <= summary["human_intervention_rate"] <= 1.0

    # 基线 single 之外应有 3 组配对比较，且同一运行内部无不可比较告警
    assert len(report["comparisons"]) == 3
    for comp in report["comparisons"]:
        assert comp["comparable"] is True
        assert comp["incomparable_reasons"] == []
        assert comp["wins"] + comp["ties"] + comp["losses"] == comp["total_pairs"]
        diff_ci = comp["pass_rate_diff_ci95_bootstrap"]
        assert diff_ci is not None and diff_ci["low"] <= diff_ci["high"]

    assert "配对对照评测报告" in stdout
    assert "swarm_verified" in md


def test_paired_comparison_uses_common_tasks_and_confidence_intervals() -> None:
    """配对胜率仅在共同任务集合上计算，并给出 Wilson 与 Bootstrap 95% 区间。"""
    records_a = [
        {"task": "t1", "attempt": 1, "passed": True},
        {"task": "t2", "attempt": 1, "passed": True},
        {"task": "t3", "attempt": 1, "passed": False},
        {"task": "t4", "attempt": 1, "passed": True},
        {"task": "only_a", "attempt": 1, "passed": True},
    ]
    records_b = [
        {"task": "t1", "attempt": 1, "passed": False},
        {"task": "t2", "attempt": 1, "passed": True},
        {"task": "t3", "attempt": 1, "passed": False},
        {"task": "t4", "attempt": 1, "passed": False},
        {"task": "only_b", "attempt": 1, "passed": False},
    ]
    comp = bench.compare_paired("A", records_a, "B", records_b, seed=7)
    assert comp["common_tasks"] == ["t1", "t2", "t3", "t4"]
    assert comp["only_in_a_tasks"] == ["only_a"]
    assert comp["only_in_b_tasks"] == ["only_b"]
    assert comp["total_pairs"] == 4
    assert comp["wins"] == 2
    assert comp["losses"] == 0
    assert comp["ties"] == 2
    assert comp["tie_both_pass"] == 1
    assert comp["tie_both_fail"] == 1
    assert comp["win_rate"] == 1.0
    assert comp["pass_rate_diff"] == pytest.approx(0.5)

    wci = comp["win_rate_ci95_wilson"]
    assert wci is not None and 0.0 <= wci["low"] <= wci["high"] <= 1.0
    bci = comp["pass_rate_diff_ci95_bootstrap"]
    assert bci is not None and 0.0 <= bci["low"] <= 0.5 <= bci["high"] <= 1.0
    assert comp["comparable"] is False
    assert any("非共同任务" in r for r in comp["incomparable_reasons"])


def test_summary_cost_per_successful_task_and_coverage() -> None:
    """成功任务成本应分摊失败开销，并正确统计费用覆盖率与无费用场景。"""
    records = [
        {
            "task": "t1",
            "attempt": 1,
            "passed": True,
            "duration_s": 2.0,
            "tokens": {"total_tokens": 100},
            "cost_usd": 0.10,
            "approvals_asked": 1,
            "approvals_denied": 1,
        },
        {
            "task": "t1",
            "attempt": 2,
            "passed": False,
            "duration_s": 6.0,
            "tokens": {"total_tokens": 200},
            "cost_usd": 0.30,
            "approvals_asked": 0,
            "approvals_denied": 0,
        },
        {
            "task": "t2",
            "attempt": 1,
            "passed": True,
            "duration_s": 10.0,
            "tokens": None,
            "cost_usd": None,
            "approvals_asked": 0,
            "approvals_denied": 0,
        },
    ]
    s = bench.summarize_strategy(records)
    assert s["cost_coverage"] == pytest.approx(2 / 3, abs=1e-4)
    assert s["cost_per_successful_task"] == pytest.approx(0.40)
    assert s["pass_at_k"] == 1.0
    assert s["pass_pow_k"] == 0.5
    assert s["human_intervention_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert s["approval_denied_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert s["usage_coverage"] == pytest.approx(2 / 3, abs=1e-4)


@pytest.mark.parametrize(
    ("field", "val_a", "val_b"),
    [
        ("model", "model-a", "model-b"),
        ("repeat", 2, 3),
        ("task_set_hash", "hash_aaa", "hash_bbb"),
        ("reasoning_effort", "low", "high"),
        ("harness_dirty", False, True),
    ],
)
def test_compare_reports_flags_incomparable_reasons(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
    val_a: Any,
    val_b: Any,
) -> None:
    """跨不同 model / repeat / task_set_hash / reasoning_effort / harness_dirty 必须告警。"""
    base_fp = {
        "harness_git_sha": "abc1234",
        "harness_dirty": False,
        "harness_source_hash": None,
        "model": "m1",
        "reasoning_effort": "medium",
        "permission_mode": "workspace-write",
        "repeat": 2,
        "task_set_hash": "ts001",
        "prompt_hash": "ph001",
        "tools_hash": "th001",
    }
    fp_a = {**base_fp, field: val_a}
    fp_b = {**base_fp, field: val_b}
    if field == "harness_dirty":
        fp_b["harness_source_hash"] = "dirtyhash123"

    rep_a = {
        "fingerprint": fp_a,
        "results_by_strategy": {"single": [{"task": "t1", "attempt": 1, "passed": True}]},
    }
    rep_b = {
        "fingerprint": fp_b,
        "results_by_strategy": {"single": [{"task": "t1", "attempt": 1, "passed": False}]},
    }
    fa = tmp_path / "a.json"
    fb = tmp_path / "b.json"
    fa.write_text(json.dumps(rep_a), encoding="utf-8")
    fb.write_text(json.dumps(rep_b), encoding="utf-8")

    code = bench.main(["--compare", str(fa), str(fb), "--format", "json"])
    assert code == 0
    comp = json.loads(capsys.readouterr().out)
    assert comp["comparable"] is False
    assert any(field in reason for reason in comp["incomparable_reasons"])
