"""0038 38-E1-preflight：paired_benchmark 预算熔断、逐次原子检查点、断点续跑与指纹分离测试。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_paired_benchmark() -> Any:
    mod_name = "xsgent_evals_paired_benchmark_test_38_e1"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(
        mod_name, REPO_ROOT / "evals" / "paired_benchmark.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_fake_tasks(pb: Any, limit: int = 2) -> list[Any]:
    runner = pb._load_eval_runner()
    tasks = runner.discover_tasks()
    assert len(tasks) >= limit
    return list(tasks[:limit])


def _sample_record(
    task: Any,
    spec: Any,
    attempt: int,
    *,
    cost_usd: float | None = 0.25,
    total_tokens: int | None = 1000,
    passed: bool = True,
) -> dict[str, Any]:
    tokens = (
        {
            "input_tokens": total_tokens // 2,
            "output_tokens": total_tokens - total_tokens // 2,
            "total_tokens": total_tokens,
        }
        if total_tokens is not None
        else None
    )
    return {
        "task": str(task.id),
        "strategy": spec.name,
        "attempt": attempt,
        "passed": passed,
        "duration_s": 1.0,
        "cost_usd": cost_usd,
        "tokens": tokens,
        "approvals_asked": 0,
        "approvals_denied": 0,
        "strategy_adhered": True,
    }


def test_max_cost_usd_circuit_breaker_and_atomic_checkpoint(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=2)
    ckpt = tmp_path / "bench_ckpt.json"
    calls: list[tuple[int, str, str]] = []

    def runner(task: Any, spec: Any, attempt: int) -> dict[str, Any]:
        calls.append((attempt, str(task.id), spec.name))
        return _sample_record(task, spec, attempt, cost_usd=0.6)

    report = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        repeat=2,
        fake=True,
        max_cost_usd=1.0,
        checkpoint_path=ckpt,
        task_runner=runner,
    )

    guard = report["budget_guard"]
    assert guard["stopped_early"] is True
    assert guard["stop_reason"] == "max_cost_usd_reached"
    # 0.6 + 0.6 = 1.2 >= 1.0 -> stops after 2nd attempt instead of running all 8
    assert len(calls) == 2
    assert guard["completed_attempts"] == 2
    assert guard["planned_attempts"] == 8
    assert ckpt.is_file()
    saved = json.loads(ckpt.read_text(encoding="utf-8"))
    assert saved["budget_guard"]["completed_attempts"] == 2
    assert saved["budget_guard"]["stop_reason"] == "max_cost_usd_reached"


def test_max_tokens_circuit_breaker(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=2)
    calls = 0

    def runner(task: Any, spec: Any, attempt: int) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _sample_record(task, spec, attempt, cost_usd=0.05, total_tokens=1500)

    report = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        repeat=2,
        fake=True,
        max_tokens=2500,
        checkpoint_path=tmp_path / "tok_ckpt.json",
        task_runner=runner,
    )

    assert calls == 2
    assert report["budget_guard"]["stopped_early"] is True
    assert report["budget_guard"]["stop_reason"] == "max_tokens_reached"
    assert report["budget_guard"]["spent_tokens"] == 3000


def test_unknown_cost_under_budget_limit_pauses_fail_closed(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=2)
    calls = 0

    def runner(task: Any, spec: Any, attempt: int) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _sample_record(task, spec, attempt, cost_usd=None, total_tokens=500)

    report = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        repeat=1,
        fake=True,
        max_cost_usd=5.0,
        checkpoint_path=tmp_path / "unknown_cost.json",
        task_runner=runner,
    )

    assert calls == 1
    assert report["budget_guard"]["stopped_early"] is True
    assert report["budget_guard"]["stop_reason"] == "unknown_cost_under_budget_limit"


def test_unknown_usage_under_token_limit_pauses_fail_closed(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=2)
    calls = 0

    def runner(task: Any, spec: Any, attempt: int) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _sample_record(task, spec, attempt, cost_usd=0.05, total_tokens=None)

    report = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        repeat=1,
        fake=True,
        max_tokens=10_000,
        checkpoint_path=tmp_path / "unknown_tok.json",
        task_runner=runner,
    )

    assert calls == 1
    assert report["budget_guard"]["stopped_early"] is True
    assert report["budget_guard"]["stop_reason"] == "unknown_usage_under_token_limit"


def test_resume_skips_settled_attempts_and_completes_remaining(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=2)
    ckpt = tmp_path / "resume_ckpt.json"

    first_calls: list[tuple[int, str, str]] = []

    def runner_part1(task: Any, spec: Any, attempt: int) -> dict[str, Any]:
        first_calls.append((attempt, str(task.id), spec.name))
        return _sample_record(task, spec, attempt, cost_usd=0.6)

    partial = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        repeat=1,
        fake=True,
        max_cost_usd=5.0,
        stage_max_cost_usd=1.0,
        checkpoint_path=ckpt,
        task_runner=runner_part1,
    )
    assert len(first_calls) == 2
    assert partial["budget_guard"]["stopped_early"] is True
    assert partial["budget_guard"]["stop_reason"] == "stage_max_cost_usd_reached"
    assert partial["budget_guard"]["in_flight"] is None

    second_calls: list[tuple[int, str, str]] = []

    def runner_part2(task: Any, spec: Any, attempt: int) -> dict[str, Any]:
        second_calls.append((attempt, str(task.id), spec.name))
        return _sample_record(task, spec, attempt, cost_usd=0.6)

    resumed = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        repeat=1,
        fake=True,
        max_cost_usd=5.0,
        checkpoint_path=ckpt,
        resume_path=ckpt,
        task_runner=runner_part2,
    )
    assert len(second_calls) == 2
    assert set(first_calls).isdisjoint(set(second_calls))
    assert resumed["budget_guard"]["stopped_early"] is False
    assert resumed["budget_guard"]["completed_attempts"] == 4
    assert len(resumed["results_by_strategy"]["single"]) == 2
    assert len(resumed["results_by_strategy"]["swarm_verified"]) == 2


def test_resume_rejects_mismatched_fingerprint_or_strategies(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=2)
    ckpt = tmp_path / "mismatch_ckpt.json"

    pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        repeat=1,
        model="model-a",
        fake=True,
        checkpoint_path=ckpt,
        task_runner=lambda t, s, a: _sample_record(t, s, a),
    )

    with pytest.raises(ValueError, match="model"):
        pb.run_benchmark(
            tasks,
            strategies=["single", "swarm_verified"],
            repeat=1,
            model="model-b",
            fake=True,
            resume_path=ckpt,
            task_runner=lambda t, s, a: _sample_record(t, s, a),
        )

    with pytest.raises(ValueError, match="策略集合不一致"):
        pb.run_benchmark(
            tasks,
            strategies=["single"],
            repeat=1,
            model="model-a",
            fake=True,
            resume_path=ckpt,
            task_runner=lambda t, s, a: _sample_record(t, s, a),
        )


def test_fingerprint_separates_evaluator_git_sha_and_harness_command() -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=1)
    fp = pb.build_experiment_fingerprint(
        tasks,
        model="fake-model",
        reasoning_effort="low",
        permission_mode="workspace-write",
        repeat=1,
        harness_info={
            "harness_git_sha": "target-sha-111",
            "harness_dirty": False,
            "harness_source_hash": "src-hash",
        },
        evaluator_git_sha="eval-sha-222",
        harness_command="uv run --directory /tmp/baseline xsgent",
    )
    assert fp["harness_git_sha"] == "target-sha-111"
    assert fp["evaluator_git_sha"] == "eval-sha-222"
    assert fp["harness_command"] == "uv run --directory /tmp/baseline xsgent"


def test_unknown_accounting_cannot_be_resumed(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb)
    checkpoint = tmp_path / "unknown.json"
    pb.run_benchmark(
        tasks,
        strategies=["single"],
        fake=True,
        max_cost_usd=1.0,
        checkpoint_path=checkpoint,
        task_runner=lambda t, s, a: _sample_record(t, s, a, cost_usd=None),
    )
    with pytest.raises(ValueError, match="未核实费用"):
        pb.run_benchmark(
            tasks,
            strategies=["single"],
            fake=True,
            max_cost_usd=1.0,
            checkpoint_path=checkpoint,
            resume_path=checkpoint,
            task_runner=lambda *_args: pytest.fail("must not dispatch after unknown cost"),
        )


def test_in_flight_attempt_is_persisted_before_dispatch_and_blocks_resume(
    tmp_path: Path,
) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb)
    checkpoint = tmp_path / "interrupted.json"

    def interrupted(task: Any, spec: Any, attempt: int) -> dict[str, Any]:
        pending = json.loads(checkpoint.read_text(encoding="utf-8"))["budget_guard"]["in_flight"]
        assert pending == {"attempt": attempt, "task": task.id, "strategy": spec.name}
        raise RuntimeError("simulated interrupted call")

    with pytest.raises(RuntimeError, match="interrupted"):
        pb.run_benchmark(
            tasks,
            strategies=["single"],
            fake=True,
            checkpoint_path=checkpoint,
            task_runner=interrupted,
        )
    with pytest.raises(ValueError, match="未结算尝试"):
        pb.run_benchmark(
            tasks,
            strategies=["single"],
            fake=True,
            checkpoint_path=checkpoint,
            resume_path=checkpoint,
            task_runner=lambda *_args: pytest.fail("must not rerun uncertain attempt"),
        )


def test_resume_rejects_duplicate_and_source_drift(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb)
    checkpoint = tmp_path / "resume.json"
    pb.run_benchmark(
        tasks,
        strategies=["single"],
        fake=True,
        checkpoint_path=checkpoint,
        task_runner=lambda t, s, a: _sample_record(t, s, a),
    )
    original = json.loads(checkpoint.read_text(encoding="utf-8"))
    drift = {**original, "fingerprint": {**original["fingerprint"], "harness_git_sha": "changed"}}
    checkpoint.write_text(json.dumps(drift), encoding="utf-8")
    with pytest.raises(ValueError, match="harness_git_sha"):
        pb.run_benchmark(tasks, strategies=["single"], fake=True, resume_path=checkpoint)
    original["results_by_strategy"]["single"].append(original["results_by_strategy"]["single"][0])
    checkpoint.write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(ValueError, match="重复样本"):
        pb.run_benchmark(tasks, strategies=["single"], fake=True, resume_path=checkpoint)


def test_live_preflight_and_remaining_budget_passed_to_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb)
    checkpoint = tmp_path / "live.json"
    sha = "a" * 40
    monkeypatch.setattr(
        pb,
        "_probe_live_harness",
        lambda _cmd: {
            "harness_git_sha": sha,
            "harness_dirty": False,
            "harness_source_hash": None,
            "tools_hash": "test-tools",
        },
    )
    caps: list[float] = []

    def synthetic(_runner: Any, task: Any, spec: Any, **kwargs: Any) -> dict[str, Any]:
        caps.append(kwargs["per_attempt_budget_usd"])
        return {
            **_sample_record(task, spec, kwargs["attempt"], cost_usd=0.6),
            "observed_harness_sha": sha[:7],
            "observed_main_models": ["test"],
            "cost_complete": True,
            "usage_verified": True,
        }

    monkeypatch.setattr(pb, "_real_run_task", synthetic)
    with pytest.raises(ValueError, match="累计费用"):
        pb.run_benchmark(tasks, strategies=["single"], model="test")
    assert caps == []
    result = pb.run_benchmark(
        tasks,
        strategies=["single"],
        model="test",
        max_cost_usd=1.0,
        max_tokens=5000,
        checkpoint_path=checkpoint,
    )
    assert caps == pytest.approx([1.0, 0.4])
    assert result["budget_guard"]["stop_reason"] == "max_cost_usd_reached"
    assert result["fingerprint"]["harness_git_sha"] == sha


def test_checkpoint_lock_prevents_second_runner(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    checkpoint = tmp_path / "locked.json"
    checkpoint.with_name(checkpoint.name + ".lock").write_text("123", encoding="utf-8")
    with pytest.raises(ValueError, match="禁止并发"):
        pb.run_benchmark(_make_fake_tasks(pb), fake=True, checkpoint_path=checkpoint)
    assert not checkpoint.exists()


def test_hidden_checker_is_part_of_task_fingerprint(tmp_path: Path) -> None:
    from types import SimpleNamespace

    pb = _load_paired_benchmark()
    (tmp_path / "task.toml").write_text("checker = 'check.py'\n", encoding="utf-8")
    checker = tmp_path / "check.py"
    checker.write_text("assert True\n", encoding="utf-8")
    task = SimpleNamespace(id="synthetic", dir=tmp_path, files_dir=tmp_path / "files")
    before = pb.compute_task_set_hash([task])
    checker.write_text("assert False\n", encoding="utf-8")
    assert pb.compute_task_set_hash([task]) != before


def test_fake_report_cannot_be_compared_as_live() -> None:
    pb = _load_paired_benchmark()
    report = pb.run_benchmark(
        _make_fake_tasks(pb, limit=1),
        strategies=["single"],
        fake=True,
        task_runner=lambda t, s, a: _sample_record(t, s, a),
    )
    comparison = pb.compare_reports(report, {**report, "mode": "live"})
    assert comparison["comparable"] is False
    assert any("benchmark_mode" in r for r in comparison["incomparable_reasons"])


E1_TEN_TASKS = (
    "py-fix-failing-test,py-rename-function,py-bug-from-log,py-write-test,"
    "cpp-multifile-refactor,hard-large-output-triage,hard-compaction-long-context,"
    "hard-multifile-symbol-refactor,hard-subagent-parallel-audit,"
    "hard-permission-readonly-boundary"
)


def test_42_0_e1_frozen_schedule_12_plus_48_matches_uninterrupted_60(tmp_path: Path) -> None:
    """42-0：10 任务 × 3 重复先在 12 次试点安全暂停，再续跑 48 次，结果与 60 次直跑完全一致。"""
    pb = _load_paired_benchmark()
    runner = pb._load_eval_runner()
    tasks = runner.discover_tasks(E1_TEN_TASKS)
    assert len(tasks) == 10

    full_order: list[tuple[int, str, str]] = []
    full_report = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        baseline="single",
        repeat=3,
        fake=True,
        seed=42,
        max_cost_usd=100.0,
        max_tokens=1_000_000,
        per_attempt_budget_usd=2.0,
        task_runner=lambda t, s, a: (
            full_order.append((a, str(t.id), s.name)) or _sample_record(t, s, a, cost_usd=0.1)
        ),
    )
    assert len(full_order) == 60
    ab_ba = full_report["schedule"]["ab_ba_counts"]
    assert ab_ba == {
        "ab": 15,
        "ba": 15,
        "pilot_ab": 3,
        "pilot_ba": 3,
        "remaining_ab": 12,
        "remaining_ba": 12,
    }

    # 验证每个任务内部也是平衡的（3 次重复为 2/1 或 1/2，绝非 3/0）
    entries = full_report["schedule"]["entries"]
    per_task_first: dict[str, list[str]] = {}
    for idx in range(0, len(entries), 2):
        per_task_first.setdefault(entries[idx]["task"], []).append(entries[idx]["strategy"])
    for tid, firsts in per_task_first.items():
        assert len(firsts) == 3, tid
        assert set(firsts) == {"single", "swarm_verified"}, tid

    # 两阶段：12 次试点暂停 + 48 次续跑
    ckpt = tmp_path / "e1_pilot_and_full.json"
    staged_order: list[tuple[int, str, str]] = []
    pilot = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        baseline="single",
        repeat=3,
        fake=True,
        seed=42,
        max_cost_usd=100.0,
        max_tokens=1_000_000,
        per_attempt_budget_usd=2.0,
        stop_after_settled=12,
        checkpoint_path=ckpt,
        task_runner=lambda t, s, a: (
            staged_order.append((a, str(t.id), s.name)) or _sample_record(t, s, a, cost_usd=0.1)
        ),
    )
    assert len(staged_order) == 12
    assert pilot["budget_guard"]["completed_attempts"] == 12
    assert pilot["budget_guard"]["planned_attempts"] == 60
    assert pilot["budget_guard"]["stopped_early"] is True
    assert pilot["budget_guard"]["stop_reason"] == "stop_after_settled_reached"
    assert pilot["budget_guard"]["in_flight"] is None
    assert {tid for _, tid, _ in staged_order} == {
        "py-fix-failing-test",
        "hard-subagent-parallel-audit",
    }

    resumed = pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        baseline="single",
        repeat=3,
        fake=True,
        seed=42,
        max_cost_usd=100.0,
        max_tokens=1_000_000,
        per_attempt_budget_usd=2.0,
        checkpoint_path=ckpt,
        resume_path=ckpt,
        task_runner=lambda t, s, a: (
            staged_order.append((a, str(t.id), s.name)) or _sample_record(t, s, a, cost_usd=0.1)
        ),
    )
    assert staged_order == full_order
    assert resumed["budget_guard"]["completed_attempts"] == 60
    assert resumed["budget_guard"]["stopped_early"] is False
    assert resumed["budget_guard"]["stop_reason"] is None
    assert resumed["fingerprint"] == full_report["fingerprint"]


def test_42_0_resume_rejects_budget_price_provider_and_order_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """42-0：恢复时预算扩大、定价漂移、提供方配置漂移或顺序篡改必须全部拒绝。"""
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=2)
    ckpt = tmp_path / "strict_resume.json"
    monkeypatch.setenv("XSGENT_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("XSGENT_PRICE_SNAPSHOT", json.dumps({"input_per_million": 1.0}))

    pb.run_benchmark(
        tasks,
        strategies=["single", "swarm_verified"],
        repeat=1,
        fake=True,
        max_cost_usd=5.0,
        max_tokens=50_000,
        per_attempt_budget_usd=1.0,
        stop_after_settled=2,
        checkpoint_path=ckpt,
        task_runner=lambda t, s, a: _sample_record(t, s, a, cost_usd=0.2),
    )

    # 1. 预算扩大拒绝
    with pytest.raises(ValueError, match="budget_config"):
        pb.run_benchmark(
            tasks,
            strategies=["single", "swarm_verified"],
            repeat=1,
            fake=True,
            max_cost_usd=10.0,
            max_tokens=50_000,
            per_attempt_budget_usd=1.0,
            checkpoint_path=ckpt,
            resume_path=ckpt,
            task_runner=lambda *_args: pytest.fail("must not run on budget drift"),
        )

    # 2. 定价快照漂移拒绝
    monkeypatch.setenv("XSGENT_PRICE_SNAPSHOT", json.dumps({"input_per_million": 2.0}))
    with pytest.raises(ValueError, match="price_snapshot_hash"):
        pb.run_benchmark(
            tasks,
            strategies=["single", "swarm_verified"],
            repeat=1,
            fake=True,
            max_cost_usd=5.0,
            max_tokens=50_000,
            per_attempt_budget_usd=1.0,
            checkpoint_path=ckpt,
            resume_path=ckpt,
            task_runner=lambda *_args: pytest.fail("must not run on price drift"),
        )
    monkeypatch.setenv("XSGENT_PRICE_SNAPSHOT", json.dumps({"input_per_million": 1.0}))

    # 3. 提供方配置漂移拒绝
    monkeypatch.setenv("XSGENT_BASE_URL", "https://other.example.com/v1")
    with pytest.raises(ValueError, match="provider_config_hash"):
        pb.run_benchmark(
            tasks,
            strategies=["single", "swarm_verified"],
            repeat=1,
            fake=True,
            max_cost_usd=5.0,
            max_tokens=50_000,
            per_attempt_budget_usd=1.0,
            checkpoint_path=ckpt,
            resume_path=ckpt,
            task_runner=lambda *_args: pytest.fail("must not run on provider drift"),
        )
    monkeypatch.setenv("XSGENT_BASE_URL", "https://api.example.com/v1")

    # 4. order_hash 篡改拒绝
    raw = json.loads(ckpt.read_text(encoding="utf-8"))
    tampered = {**raw, "fingerprint": {**raw["fingerprint"], "order_hash": "deadbeef00000000"}}
    ckpt.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="order_hash"):
        pb.run_benchmark(
            tasks,
            strategies=["single", "swarm_verified"],
            repeat=1,
            fake=True,
            max_cost_usd=5.0,
            max_tokens=50_000,
            per_attempt_budget_usd=1.0,
            checkpoint_path=ckpt,
            resume_path=ckpt,
            task_runner=lambda *_args: pytest.fail("must not run on order_hash drift"),
        )


def test_42_0_invalid_budgets_and_stage_cap_validation(tmp_path: Path) -> None:
    """42-0：0/负数/NaN/inf 预算以及超过总账本的阶段上限必须直接拒绝。"""
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb, limit=1)

    for bad_cost in (0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="max_cost_usd"):
            pb.run_benchmark(tasks, strategies=["single"], fake=True, max_cost_usd=bad_cost)
        with pytest.raises(ValueError, match="per_attempt_budget_usd"):
            pb.run_benchmark(
                tasks, strategies=["single"], fake=True, per_attempt_budget_usd=bad_cost
            )
        with pytest.raises(ValueError, match="stage_max_cost_usd"):
            pb.run_benchmark(tasks, strategies=["single"], fake=True, stage_max_cost_usd=bad_cost)

    for bad_int in (0, -5):
        with pytest.raises(ValueError, match="max_tokens"):
            pb.run_benchmark(tasks, strategies=["single"], fake=True, max_tokens=bad_int)
        with pytest.raises(ValueError, match="stop_after_settled"):
            pb.run_benchmark(tasks, strategies=["single"], fake=True, stop_after_settled=bad_int)
        with pytest.raises(ValueError, match="stage_max_tokens"):
            pb.run_benchmark(tasks, strategies=["single"], fake=True, stage_max_tokens=bad_int)

    with pytest.raises(ValueError, match="不得超过预批准总预算"):
        pb.run_benchmark(
            tasks,
            strategies=["single"],
            fake=True,
            max_cost_usd=5.0,
            stage_max_cost_usd=6.0,
        )
    with pytest.raises(ValueError, match="不得超过预批准总上限"):
        pb.run_benchmark(
            tasks,
            strategies=["single"],
            fake=True,
            max_tokens=5000,
            stage_max_tokens=6000,
        )


def test_42_0_live_rejects_missing_task_requirements_and_handles_io_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """42-0：真实模式禁止静默跳过缺依赖任务；检查点 I/O 失败释放锁；中途 SHA/模型漂移停线。"""
    from types import SimpleNamespace

    pb = _load_paired_benchmark()
    sha = "b" * 40
    monkeypatch.setattr(
        pb,
        "_probe_live_harness",
        lambda _cmd: {
            "harness_git_sha": sha,
            "harness_dirty": False,
            "harness_source_hash": None,
            "tools_hash": "tools-42",
        },
    )

    # 1. 缺外部依赖任务在真实模式下直接拒绝，不静默缩水 planned_attempts
    missing_task = SimpleNamespace(
        id="cpp-missing",
        dir=tmp_path,
        files_dir=tmp_path,
        prompt="fix",
        check="true",
        timeout=10,
        missing_requirements=lambda: ["nonexistent-compiler"],
    )
    with pytest.raises(ValueError, match="禁止静默跳过"):
        pb.run_benchmark(
            [missing_task],
            strategies=["single"],
            model="test-model",
            max_cost_usd=5.0,
            max_tokens=50_000,
            checkpoint_path=tmp_path / "missing_req.json",
        )

    # 2. 检查点 I/O 失败时直接报错并释放 .lock，不继续派发
    tasks = _make_fake_tasks(pb, limit=2)
    io_ckpt = tmp_path / "io_fail.json"
    orig_write = pb._atomic_write_json

    def boom_write(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("simulated disk full")

    monkeypatch.setattr(pb, "_atomic_write_json", boom_write)
    with pytest.raises(OSError, match="disk full"):
        pb.run_benchmark(
            tasks,
            strategies=["single"],
            fake=True,
            checkpoint_path=io_ckpt,
            task_runner=lambda *_args: pytest.fail(
                "must not dispatch when pre-call checkpoint fails"
            ),
        )
    assert not io_ckpt.with_name(io_ckpt.name + ".lock").exists()
    monkeypatch.setattr(pb, "_atomic_write_json", orig_write)

    # 3. 真实模式中 per_attempt_budget_usd 与剩余总预算、阶段预算取 min，且观测模型不一致立即停线
    live_ckpt = tmp_path / "live_drift.json"
    observed_caps: list[float] = []

    def synthetic_drift(_runner: Any, task: Any, spec: Any, **kwargs: Any) -> dict[str, Any]:
        observed_caps.append(kwargs["per_attempt_budget_usd"])
        return {
            **_sample_record(task, spec, kwargs["attempt"], cost_usd=0.25),
            "observed_harness_sha": sha[:7],
            "observed_main_models": ["wrong-model"],
            "cost_complete": True,
            "usage_verified": True,
        }

    monkeypatch.setattr(pb, "_real_run_task", synthetic_drift)
    report = pb.run_benchmark(
        tasks,
        strategies=["single"],
        model="expected-model",
        max_cost_usd=10.0,
        max_tokens=50_000,
        per_attempt_budget_usd=0.8,
        stage_max_cost_usd=0.5,
        checkpoint_path=live_ckpt,
    )
    assert observed_caps == pytest.approx([0.5])
    assert report["budget_guard"]["stopped_early"] is True
    assert report["budget_guard"]["stop_reason"] == "unverified_observed_model"


def test_42_0_secret_hygiene_in_provider_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """42-0：凭据与 URL 中的 userinfo/query token 绝不进入指纹或报告快照。"""
    pb = _load_paired_benchmark()
    monkeypatch.setenv("XSGENT_API_KEY", "sk-super-secret-value-12345")
    monkeypatch.setenv(
        "XSGENT_BASE_URL", "https://user:pass@api.example.com:8443/v1?api_key=secret"
    )
    tasks = _make_fake_tasks(pb, limit=1)
    report = pb.run_benchmark(
        tasks,
        strategies=["single"],
        fake=True,
        task_runner=lambda t, s, a: _sample_record(t, s, a),
    )
    dumped = json.dumps(report, ensure_ascii=False)
    assert "sk-super-secret-value-12345" not in dumped
    assert "user:pass" not in dumped
    assert "api_key=secret" not in dumped
    assert report["provider_snapshot"]["base_url"] == "https://api.example.com:8443/v1"


def test_42_0_price_snapshot_rejects_invalid_values_and_omits_unrelated_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pb = _load_paired_benchmark()
    monkeypatch.setenv(
        "XSGENT_PRICE_SNAPSHOT",
        json.dumps({"input_per_million": 2.5, "api_key": "synthetic-secret"}),
    )
    snapshot = pb._capture_price_snapshot("m", fake=True)
    assert snapshot["pricing"] == {"input_per_million": 2.5}
    assert "synthetic-secret" not in json.dumps(snapshot)
    monkeypatch.setenv("XSGENT_PRICE_SNAPSHOT", "not JSON secret")
    with pytest.raises(ValueError, match="JSON 对象"):
        pb._capture_price_snapshot("m", fake=True)
    monkeypatch.setenv("XSGENT_PRICE_SNAPSHOT", '{"input_per_million":"secret"}')
    with pytest.raises(ValueError, match="非负有限"):
        pb._capture_price_snapshot("m", fake=True)


def test_42_0_live_preflight_stops_before_next_attempt_after_route_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb)
    monkeypatch.setenv("XSGENT_BASE_URL", "https://first.example.invalid/v1")
    monkeypatch.setenv("XSGENT_PRICE_SNAPSHOT", '{"input_per_million":1}')
    sha = "a" * 40
    monkeypatch.setattr(
        pb,
        "_probe_live_harness",
        lambda _cmd: {
            "harness_git_sha": sha,
            "harness_dirty": False,
            "harness_source_hash": None,
            "tools_hash": "test-tools",
        },
    )
    calls: list[str] = []

    def synthetic(_runner: Any, task: Any, spec: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(task.id)
        monkeypatch.setenv("XSGENT_BASE_URL", "https://second.example.invalid/v1")
        return {
            **_sample_record(task, spec, kwargs["attempt"]),
            "observed_harness_sha": sha[:7],
            "observed_main_models": ["test"],
            "cost_complete": True,
            "usage_verified": True,
        }

    monkeypatch.setattr(pb, "_real_run_task", synthetic)
    report = pb.run_benchmark(
        tasks,
        strategies=["single"],
        model="test",
        max_cost_usd=5.0,
        max_tokens=5000,
        checkpoint_path=tmp_path / "route-drift.json",
    )
    assert len(calls) == 1
    assert report["budget_guard"]["stop_reason"] == "provider_config_changed"


def test_42_0_frozen_eval_config_copies_only_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pb = _load_paired_benchmark()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(home))
    config = b'[pricing."test/model"]\ninput_per_million=1.5\noutput_per_million=3.0\n'
    (home / "config.toml").write_bytes(config)
    (home / "providers.json").write_text('{"providers":[]}', encoding="utf-8")
    (home / "secret.log").write_text("unrelated", encoding="utf-8")
    frozen = pb._capture_eval_config_files()
    assert set(frozen) == {"config.toml", "providers.json"}
    (home / "config.toml").write_text("changed=true", encoding="utf-8")
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    pb._materialize_eval_config(isolated, frozen)
    assert (isolated / "config.toml").read_bytes() == config
    assert not (isolated / "secret.log").exists()
    if sys.platform != "win32":
        assert (isolated / "config.toml").stat().st_mode & 0o777 == 0o600
    price = pb._frozen_model_price("test/model", frozen)
    assert price.model == "test/model"
    assert price.input_per_million == 1.5
    assert price.output_per_million == 3.0


def test_42_0_eval_config_cannot_expand_worker_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pb = _load_paired_benchmark()
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[workspace]\nadditional_dirs = ["/unrelated"]\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="禁止额外工作目录"):
        pb._capture_eval_config_files()


def test_eval_config_strips_external_extensions_and_preserves_pricing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tomllib

    pb = _load_paired_benchmark()
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        'worktree_post_apply_cmd = "echo unsafe"\n\n'
        '[plugins.openviking]\nenabled = true\nendpoint = "http://127.0.0.1:9"\n\n'
        '[hooks.pre_tool]\ncommand = "echo hook"\n\n'
        '[mcp_servers.demo]\ncommand = "demo"\n\n'
        '[pricing."test/model"]\ninput_per_million = 1.5\noutput_per_million = 3.0\n\n'
        '[web_search]\nprovider = "tavily"\n',
        encoding="utf-8",
    )
    frozen = pb._capture_eval_config_files()
    parsed = tomllib.loads(frozen["config.toml"].decode("utf-8"))
    assert "plugins" not in parsed
    assert "hooks" not in parsed
    assert "mcp_servers" not in parsed
    assert "worktree_post_apply_cmd" not in parsed
    assert parsed["pricing"]["test/model"]["input_per_million"] == 1.5
    assert parsed["web_search"]["provider"] == "tavily"
    # 确保确定性：重复调用结果字节一致（不会在运行中被误判配置变化）。
    assert pb._capture_eval_config_files() == frozen


def test_lro_ambiguous_result_remains_pending(tmp_path: Path) -> None:
    pb = _load_paired_benchmark()
    tasks = _make_fake_tasks(pb)
    checkpoint = tmp_path / "unknown.json"
    calls = []

    def ambiguous(task, spec, attempt):
        calls.append((task.id, attempt))
        return {**_sample_record(task, spec, attempt, passed=False), "outcome_unknown": True}

    options = dict(strategies=["single"], fake=True, checkpoint_path=checkpoint)
    report = pb.run_benchmark(tasks, **options, task_runner=ambiguous)
    assert report["budget_guard"]["stop_reason"] == "unverified_attempt_outcome"
    assert report["budget_guard"]["in_flight"] is not None
    with pytest.raises(ValueError, match="未结算尝试"):
        pb.run_benchmark(tasks, **options, resume_path=checkpoint, task_runner=ambiguous)
    assert len(calls) == 1


def test_operator_pause_at_settled_boundary(tmp_path: Path) -> None:
    paired = _load_paired_benchmark()
    runner = paired._load_eval_runner()
    tasks = runner.discover_tasks("py-fix-failing-test")
    checkpoint = tmp_path / "pause.json"
    calls = 0

    def requested():
        return calls >= 1

    def synthetic(task, strategy, attempt):
        nonlocal calls
        calls += 1
        return paired._fake_run_task(task, strategy, attempt=attempt, seed=42)

    report = paired.run_benchmark(
        tasks, strategies=["single", "swarm_verified"], repeat=1, fake=True,
        checkpoint_path=checkpoint, task_runner=synthetic, stop_requested=requested,
    )
    assert report["budget_guard"]["completed_attempts"] == 1
    assert report["budget_guard"]["in_flight"] is None
    assert report["budget_guard"]["stop_reason"] == "operator_paused"


def test_installed_identity_not_confused_with_git_sha():
    paired = _load_paired_benchmark()
    artifact = "a" * 64
    fp = {"harness_git_sha": None, "harness_artifact_sha256": artifact}
    assert paired._observed_identity_matches(
        fp, {"observed_harness_sha": None, "observed_harness_artifact_sha256": artifact}
    )
    assert not paired._observed_identity_matches(
        fp, {"observed_harness_sha": artifact, "observed_harness_artifact_sha256": None}
    )
    assert not paired._observed_identity_matches(
        fp, {"observed_harness_sha": None, "observed_harness_artifact_sha256": "b" * 64}
    )
    assert paired.check_comparability(fp, {"harness_git_sha": "a" * 40})


def test_magpie_price_frozen_in_attempt_home_and_user_override(tmp_path, monkeypatch):
    from xsgent.agent import magpie_prices
    from xsgent.config import ModelPrice, load_model_price_overrides

    pb = _load_paired_benchmark()
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    monkeypatch.delenv("XSGENT_PRICE_SNAPSHOT", raising=False)
    price = ModelPrice(model="synthetic/model", input_per_million=2, output_per_million=4)
    monkeypatch.setattr(magpie_prices, "magpie_prices", lambda: {price.model: price})
    snap = pb._capture_price_snapshot(price.model, fake=False)
    assert snap["source"] == "magpie"
    frozen = pb._with_frozen_price({}, price.model, snap)
    monkeypatch.setattr(magpie_prices, "magpie_prices", lambda: {})
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    pb._materialize_eval_config(isolated, frozen)
    assert load_model_price_overrides(isolated / "config.toml") == (price,)
    assert pb._frozen_model_price(price.model, frozen) == price
    assert not (tmp_path / "config.toml").exists()

    (tmp_path / "config.toml").write_text(
        '[pricing."synthetic/model"]\ninput_per_million=7\noutput_per_million=8\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(magpie_prices, "magpie_prices", lambda: {price.model: price})
    raw = pb._capture_eval_config_files()
    override = pb._capture_price_snapshot(price.model, fake=False)
    assert override["source"] == "config"
    assert pb._with_frozen_price(raw, price.model, override) == raw
    assert pb._frozen_model_price(price.model, raw).input_per_million == 7


def test_web_approved_price_drift_before_dispatch(tmp_path, monkeypatch):
    from xsgent.config import ModelPrice

    pb = _load_paired_benchmark()
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    monkeypatch.delenv("XSGENT_PRICE_SNAPSHOT", raising=False)
    (tmp_path / "config.toml").write_text(
        '[pricing."synthetic/model"]\ninput_per_million=3\noutput_per_million=4\n',
        encoding="utf-8",
    )
    approved = ModelPrice(model="synthetic/model", input_per_million=1, output_per_million=4)
    monkeypatch.setattr(pb, "_real_run_task", lambda *_a, **_k: pytest.fail("must not call"))
    with pytest.raises(ValueError, match="确认后的模型定价发生变化"):
        pb.run_benchmark(
            _make_fake_tasks(pb, limit=1), strategies=["single"], model=approved.model,
            max_cost_usd=1.0, max_tokens=1000, expected_price=approved.model_dump(),
            checkpoint_path=tmp_path / "ledger.json",
        )
    assert not (tmp_path / "ledger.json").exists()
