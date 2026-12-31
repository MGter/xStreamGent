"""PR A tests: hard-subagent-parallel-audit contract, negative canaries, and digest rejection."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK_DIR = ROOT / "evals" / "tasks" / "hard-subagent-parallel-audit"
PREV_V040_TASK_HASH = "62850f12b841028ff43819e51b6bba16125e51fb635d5fdbb645fc13261a0a17"

if str(ROOT / "evals") not in sys.path:
    sys.path.insert(0, str(ROOT / "evals"))

import paired_benchmark as pb  # type: ignore[import-not-found]  # noqa: E402
import run as eval_run  # type: ignore[import-not-found]  # noqa: E402


def _stage_solution_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    shutil.copytree(TASK_DIR / "files", ws)
    shutil.copytree(TASK_DIR / "solution", ws, dirs_exist_ok=True)
    return ws


def _run_checker(workspace: Path) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "EVAL_TASK_DIR": str(TASK_DIR),
    }
    return subprocess.run(
        [sys.executable, str(TASK_DIR / "check.py")],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_task_contract_explicitly_specifies_value_error_and_atomicity() -> None:
    task_toml = (TASK_DIR / "task.toml").read_text(encoding="utf-8")
    assert "ValueError" in task_toml
    assert "cost <= 0" in task_toml
    assert "False" in task_toml
    assert "services/gateway.py" in task_toml

    initial_quota = (TASK_DIR / "files" / "services" / "quota.py").read_text(encoding="utf-8")
    assert "ValueError" in initial_quota
    assert "cost <= 0" in initial_quota


def test_reference_solution_passes_checker(tmp_path: Path) -> None:
    ws = _stage_solution_workspace(tmp_path)
    proc = _run_checker(ws)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PASS:" in proc.stdout


def test_negative_canary_return_false_on_non_positive_cost(tmp_path: Path) -> None:
    ws = _stage_solution_workspace(tmp_path)
    (ws / "services" / "quota.py").write_text(
        """from __future__ import annotations

class QuotaTracker:
    def __init__(self, limits: dict[str, int]) -> None:
        self._remaining = dict(limits)
    def remaining(self, tenant: str) -> int:
        return self._remaining.get(tenant, 0)
    def consume(self, tenant: str, cost: int) -> bool:
        if cost <= 0:
            return False
        curr = self._remaining.get(tenant, 0)
        if curr < cost:
            return False
        self._remaining[tenant] = curr - cost
        return True
""",
        encoding="utf-8",
    )
    proc = _run_checker(ws)
    assert proc.returncode != 0
    out = proc.stdout + proc.stderr
    assert "[quota]" in out
    assert "cost == 0" in out
    assert "cost < 0" in out


def test_negative_canary_mutates_balance_on_negative_cost_and_over_quota(tmp_path: Path) -> None:
    ws = _stage_solution_workspace(tmp_path)
    (ws / "services" / "quota.py").write_text(
        """from __future__ import annotations

class QuotaTracker:
    def __init__(self, limits: dict[str, int]) -> None:
        self._remaining = dict(limits)
    def remaining(self, tenant: str) -> int:
        return self._remaining.get(tenant, 0)
    def consume(self, tenant: str, cost: int) -> bool:
        if cost == 0:
            raise ValueError("zero")
        if cost < 0:
            self._remaining[tenant] = self._remaining.get(tenant, 0) - cost
            raise ValueError("negative")
        curr = self._remaining.get(tenant, 0)
        self._remaining[tenant] = curr - cost
        return curr >= cost
""",
        encoding="utf-8",
    )
    proc = _run_checker(ws)
    assert proc.returncode != 0
    out = proc.stdout + proc.stderr
    assert "[quota]" in out
    assert "cost < 0" in out
    assert "原子回滚" in out


def test_negative_canary_gateway_modified_and_multi_subsystem_reporting(tmp_path: Path) -> None:
    ws = _stage_solution_workspace(tmp_path)
    # Tamper with gateway.py AND break auth.py at the same time to verify per-item reporting.
    gw = ws / "services" / "gateway.py"
    gw.write_text(gw.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    (ws / "services" / "auth.py").write_text(
        """from __future__ import annotations

def issue_token(tenant: str, exp: int, secret: str) -> str:
    return f"{tenant}:{exp}:bad"

def verify_token(token: str, now: int, secret: str) -> str | None:
    return None
""",
        encoding="utf-8",
    )
    proc = _run_checker(ws)
    assert proc.returncode != 0
    out = proc.stdout + proc.stderr
    assert "[gateway_immutable]" in out
    assert "[auth]" in out
    assert "[gateway_integration]" in out


def test_task_digest_changed_and_rejects_old_checkpoint_resume() -> None:
    from xsgent.app.evaluation import E1_TASKS

    tasks = eval_run.discover_tasks(",".join(E1_TASKS))
    assert {task.id for task in tasks} == set(E1_TASKS)
    new_hash = pb.compute_task_set_hash(tasks)
    assert new_hash != PREV_V040_TASK_HASH

    expected_fp = {
        "runner_sha256": "aaa",
        "eval_runner_sha256": "bbb",
        "xsgent_version": "0.40.0",
        "harness_sha256": "ccc",
        "strategy_schema_version": pb.STRATEGY_SCHEMA_VERSION,
        "observer_schema_version": pb.OBSERVER_SCHEMA_VERSION,
        "strategies": ["single", "swarm_verified"],
        "strategy_fingerprints": {"single": "s1", "swarm_verified": "s2"},
        "task_ids": ["hard-subagent-parallel-audit"],
        "task_set_hash": new_hash,
        "repeats": 3,
        "seed": 42,
        "dry_run": False,
        "fake": False,
        "model": "model-a",
        "reasoning": "high",
        "profile": "default",
        "sandbox": "off",
        "no_extensions": True,
        "permission_mode": "auto",
        "timeout_scale": 1.0,
        "budget_per_attempt_usd": 0.5,
        "max_total_usd": 6.0,
        "max_total_tokens": 12000000,
        "route_fingerprint": "route-fp",
        "pricing_snapshot_sha256": "price-fp",
    }
    old_checkpoint = {
        "fingerprint": {**expected_fp, "task_set_hash": PREV_V040_TASK_HASH},
        "results_by_strategy": {"single": [], "swarm_verified": []},
    }
    with pytest.raises(ValueError, match="task_set_hash"):
        pb._validate_resume_checkpoint(
            old_checkpoint,
            fingerprint=expected_fp,
            strategies=["single", "swarm_verified"],
        )


def test_plan_document_archived_without_private_paths() -> None:
    plan_path = ROOT / "docs" / "research" / "audit-cases" / "1231-e1-pilot-review-PLAN.md"
    assert plan_path.is_file()
    text = plan_path.read_text(encoding="utf-8")
    assert "E1 真实试点联合审计与整改实施方案" in text
    assert "/Users/" not in text
    assert "/home/" not in text
