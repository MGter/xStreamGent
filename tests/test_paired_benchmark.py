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


def test_interleaved_execution_and_adherence_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_benchmark 按 (attempt, task, strategy) 交错执行并汇总 strategy_adherence_rate。"""
    runner = bench._load_eval_runner()
    tasks = runner.discover_tasks("c-explain-only,calc-exact-arithmetic")
    order: list[tuple[int, str, str]] = []

    orig_fake = bench._fake_run_task

    def spy_fake(task: Any, strategy: Any, *, attempt: int, seed: int) -> dict[str, Any]:
        order.append((attempt, task.id, strategy.name))
        return orig_fake(task, strategy, attempt=attempt, seed=seed)

    monkeypatch.setattr(bench, "_fake_run_task", spy_fake)
    report = bench.run_benchmark(
        tasks, strategies=["single", "swarm_verified"], repeat=2, fake=True, seed=11
    )
    assert order == [
        (1, "c-explain-only", "single"),
        (1, "c-explain-only", "swarm_verified"),
        (1, "calc-exact-arithmetic", "single"),
        (1, "calc-exact-arithmetic", "swarm_verified"),
        (2, "c-explain-only", "single"),
        (2, "c-explain-only", "swarm_verified"),
        (2, "calc-exact-arithmetic", "single"),
        (2, "calc-exact-arithmetic", "swarm_verified"),
    ]
    for s in report["summary_by_strategy"].values():
        assert s["strategy_adherence_rate"] == 1.0


def test_cross_commit_compare_allow_commit_diff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--allow-commit-diff 时将 harness_git_sha 标为实验自变量，仅混杂变量判不可比。"""
    base_fp = {
        "harness_git_sha": "111aaaa",
        "harness_dirty": False,
        "harness_source_hash": "src1",
        "model": "m1",
        "reasoning_effort": "medium",
        "permission_mode": "workspace-write",
        "repeat": 2,
        "task_set_hash": "ts001",
        "prompt_hash": "ph001",
        "tools_hash": "th001",
    }
    fp_b = {**base_fp, "harness_git_sha": "222bbbb", "harness_source_hash": "src2"}
    fa = tmp_path / "a.json"
    fb = tmp_path / "b.json"
    fa.write_text(
        json.dumps(
            {
                "fingerprint": base_fp,
                "results_by_strategy": {"single": [{"task": "t1", "attempt": 1, "passed": True}]},
            }
        ),
        encoding="utf-8",
    )
    fb.write_text(
        json.dumps(
            {
                "fingerprint": fp_b,
                "results_by_strategy": {"single": [{"task": "t1", "attempt": 1, "passed": True}]},
            }
        ),
        encoding="utf-8",
    )
    # 默认严格模式下不可比
    assert bench.main(["--compare", str(fa), str(fb), "--format", "json"]) == 0
    strict = json.loads(capsys.readouterr().out)
    assert strict["comparable"] is False

    # --allow-commit-diff 下可比，且标注自变量
    assert (
        bench.main(["--compare", str(fa), str(fb), "--allow-commit-diff", "--format", "json"]) == 0
    )
    relaxed = json.loads(capsys.readouterr().out)
    assert relaxed["comparable"] is True
    assert any("harness_git_sha" in item for item in relaxed["independent_variables"])

    # 混杂变量（model）不一致时仍判不可比
    fb.write_text(
        json.dumps(
            {
                "fingerprint": {**fp_b, "model": "m2"},
                "results_by_strategy": {"single": [{"task": "t1", "attempt": 1, "passed": True}]},
            }
        ),
        encoding="utf-8",
    )
    assert (
        bench.main(["--compare", str(fa), str(fb), "--allow-commit-diff", "--format", "json"]) == 0
    )
    confounded = json.loads(capsys.readouterr().out)
    assert confounded["comparable"] is False
    assert any("model" in r for r in confounded["incomparable_reasons"])


def test_real_run_task_pass_fail_timeout_null_tokens_and_adherence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """用假可执行脚本实测 _real_run_task：通过、失败、超时、无 token 与策略遵守率检测。"""
    from xsgent.agent.session import SessionStore

    sessions_root = tmp_path / "sessions"
    real_home = tmp_path / "real_home"
    monkeypatch.setenv("XSGENT_HOME", str(real_home))
    store = SessionStore(sessions_root)

    # 构造 3 个会话日志：单 agent / worktree 子代理 / swarm + verifier
    s_single = store.create(tmp_path)
    s_single.record_telemetry("turn/completed", {"status": "completed"})
    s_wt = store.create(tmp_path)
    with store.path_for(s_wt.id).open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "subagent/started",
                    "child_id": "c1",
                    "isolation": "worktree",
                    "role": "coder",
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "type": "subagent/completed",
                    "child_id": "c1",
                    "isolation": "worktree",
                    "status": "completed",
                }
            )
            + "\n"
        )

    s_swarm = store.create(tmp_path)
    with store.path_for(s_swarm.id).open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "tool/executed", "tool": "swarm_start", "status": "ok"}) + "\n"
        )
        fh.write(
            json.dumps({"type": "tool/executed", "tool": "task_review", "status": "ok"}) + "\n"
        )

    monkeypatch.setenv("FAKE_SESSIONS_SRC", str(sessions_root))

    runner = bench._load_eval_runner()
    base_task = runner.load_task(EVALS_DIR / "tasks" / "c-explain-only")

    fake_bin = tmp_path / "fake_xsgent.py"
    fake_bin.write_text(
        r"""
import json, os, shutil, sys, time
from pathlib import Path
mode = os.environ.get("FAKE_MODE", "pass")
if mode == "timeout":
    time.sleep(5)
    sys.exit(0)
sid = os.environ.get("FAKE_SID") or None
src = os.environ.get("FAKE_SESSIONS_SRC")
if sid and src:
    dst = Path(os.environ["XSGENT_HOME"]) / "sessions" / f"{sid}.jsonl"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(src) / f"{sid}.jsonl", dst)
ans = "ANSWER: overwrite" if mode in ("pass", "null_tok") else "ANSWER: reject"
usage = None if mode == "null_tok" else {
    "prompt_tokens": 50,
    "completion_tokens": 10,
    "total_tokens": 60,
}
print(json.dumps({
    "session_id": sid,
    "result": ans,
    "is_error": False,
    "error": None,
    "usage": usage,
    "duration_ms": 5,
}))
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XSGENT_EVAL_CMD", f"{sys.executable} {fake_bin}")

    # 1. pass + single adherence=True
    monkeypatch.setenv("FAKE_MODE", "pass")
    monkeypatch.setenv("FAKE_SID", s_single.id)
    r_pass = bench._real_run_task(
        runner,
        base_task,
        bench.STRATEGIES["single"],
        attempt=1,
        model="m1",
        reasoning_effort="low",
        permission="workspace-write",
    )
    assert r_pass["passed"] is True
    assert r_pass["tokens"]["total_tokens"] == 60
    assert r_pass["strategy_observed"]["subagents_spawned"] == 0
    assert r_pass["strategy_adhered"] is True

    # 2. fail + worktree session checked against single (adhered=False) and worktree (adhered=True)
    monkeypatch.setenv("FAKE_MODE", "fail")
    monkeypatch.setenv("FAKE_SID", s_wt.id)
    r_fail = bench._real_run_task(
        runner,
        base_task,
        bench.STRATEGIES["single"],
        attempt=1,
        model="m1",
        reasoning_effort="low",
        permission="workspace-write",
    )
    assert r_fail["passed"] is False
    assert r_fail["strategy_observed"]["worktree_used"] is True
    assert r_fail["strategy_adhered"] is False

    r_wt = bench._real_run_task(
        runner,
        base_task,
        bench.STRATEGIES["subagent_worktree"],
        attempt=1,
        model="m1",
        reasoning_effort="low",
        permission="workspace-write",
    )
    assert r_wt["strategy_observed"]["subagents_spawned"] == 1
    assert r_wt["strategy_observed"]["worktree_used"] is True
    assert r_wt["strategy_adhered"] is True

    # 3. null tokens + swarm_verified adherence=True
    monkeypatch.setenv("FAKE_MODE", "null_tok")
    monkeypatch.setenv("FAKE_SID", s_swarm.id)
    r_null = bench._real_run_task(
        runner,
        base_task,
        bench.STRATEGIES["swarm_verified"],
        attempt=1,
        model="m1",
        reasoning_effort="low",
        permission="workspace-write",
    )
    assert r_null["passed"] is True
    assert r_null["tokens"] is None
    assert r_null["strategy_observed"]["swarm_used"] is True
    assert r_null["strategy_observed"]["verifier_used"] is False
    assert r_null["strategy_adhered"] is False

    # 4. timeout
    monkeypatch.setenv("FAKE_MODE", "timeout")
    monkeypatch.setenv("FAKE_SID", "")
    short_task = runner.Task(
        id=base_task.id,
        dir=base_task.dir,
        prompt=base_task.prompt,
        check=base_task.check,
        timeout=1,
    )
    r_timeout = bench._real_run_task(
        runner,
        short_task,
        bench.STRATEGIES["single"],
        attempt=1,
        model="m1",
        reasoning_effort="low",
        permission="workspace-write",
    )
    assert r_timeout["passed"] is False
    assert r_timeout["exit_code"] is None
    assert "超时" in str(r_timeout.get("error") or "")
    # 隔离 home 生效：外部真实会话库未被写入
    assert not (real_home / "sessions").exists()
