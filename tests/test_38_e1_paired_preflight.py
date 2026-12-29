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
        max_cost_usd=1.0,
        checkpoint_path=ckpt,
        task_runner=runner_part1,
    )
    assert len(first_calls) == 2
    assert partial["budget_guard"]["stopped_early"] is True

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
            max_cost_usd=2.0,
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
