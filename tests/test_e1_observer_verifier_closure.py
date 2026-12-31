"""PR B tests: strategy observer separation, independent verifier closure, and compliant subset."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "evals") not in sys.path:
    sys.path.insert(0, str(ROOT / "evals"))

import paired_benchmark as pb  # type: ignore[import-not-found]  # noqa: E402


def _write_session(tmp_path: Path, session_id: str, events: list[dict[str, Any]]) -> str:
    path = tmp_path / f"{session_id}.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return session_id


def test_ordinary_readonly_branch_is_not_misclassified_as_swarm(tmp_path: Path) -> None:
    sid = _write_session(
        tmp_path,
        "s-readonly",
        [
            {"type": "branch/spawned", "branch_id": "w1", "role": "researcher"},
            {"type": "branch/completed", "branch_id": "w1", "status": "completed"},
            {"type": "turn/completed", "counts": {}},
        ],
    )
    obs = pb._observe_strategy_from_session(sid, sessions_dir=tmp_path)
    assert obs["telemetry_status"] == "known"
    assert obs["observer_version"] == 3
    assert obs["branch_used"] is True
    assert obs["worktree_used"] is False
    assert obs["legacy_swarm_used"] is False
    assert obs["swarm_used"] is False
    assert obs["verified_review"] is False
    assert obs["workers_spawned"] == 1
    assert obs["verifiers_spawned"] == 0
    assert pb._strategy_adherence(obs, pb.STRATEGIES["subagent_readonly"]) is True
    assert pb._strategy_adherence(obs, pb.STRATEGIES["swarm_verified"]) is False
    assert pb._strategy_adherence(obs, pb.STRATEGIES["single"]) is False


def test_worktree_branch_and_legacy_swarm_are_distinguished(tmp_path: Path) -> None:
    sid_wt = _write_session(
        tmp_path,
        "s-wt",
        [
            {"type": "branch/spawned", "branch_id": "w1", "role": "worker", "worktree_id": "wt-1"},
            {"type": "worktree/applied", "worktree_id": "wt-1", "check_only": False},
            {"type": "turn/completed", "counts": {}},
        ],
    )
    obs_wt = pb._observe_strategy_from_session(sid_wt, sessions_dir=tmp_path)
    assert obs_wt["branch_used"] is True
    assert obs_wt["worktree_used"] is True
    assert obs_wt["legacy_swarm_used"] is False
    assert obs_wt["parent_consumed"] is True
    assert pb._strategy_adherence(obs_wt, pb.STRATEGIES["subagent_worktree"]) is True
    assert pb._strategy_adherence(obs_wt, pb.STRATEGIES["subagent_readonly"]) is False

    sid_legacy = _write_session(
        tmp_path,
        "s-legacy-swarm",
        [
            {"type": "swarm/started", "team": "alpha"},
            {"type": "tool/executed", "tool": "swarm_dispatch", "ok": True},
            {"type": "turn/completed", "counts": {}},
        ],
    )
    obs_legacy = pb._observe_strategy_from_session(sid_legacy, sessions_dir=tmp_path)
    assert obs_legacy["legacy_swarm_used"] is True
    assert obs_legacy["swarm_used"] is True
    assert obs_legacy["branch_used"] is False
    assert obs_legacy["verified_review"] is False
    assert pb._strategy_adherence(obs_legacy, pb.STRATEGIES["swarm_verified"]) is False
    assert pb._strategy_adherence(obs_legacy, pb.STRATEGIES["subagent_readonly"]) is False


def test_valid_modern_verifier_closure_passes(tmp_path: Path) -> None:
    sid = _write_session(
        tmp_path,
        "s-valid-verifier",
        [
            {
                "type": "branch/spawned",
                "branch_id": "w1",
                "role": "worker",
                "workspace_revision": "rev-1",
            },
            {
                "type": "branch/completed",
                "branch_id": "w1",
                "workspace_revision": "rev-2",
            },
            {
                "type": "branch/spawned",
                "branch_id": "v1",
                "role": "verifier",
                "reviewer_of": "w1",
            },
            {
                "type": "tool/executed",
                "branch_id": "v1",
                "tool": "pytest",
                "ok": True,
                "workspace_revision": "rev-2",
            },
            {
                "type": "branch/reviewed",
                "branch_id": "w1",
                "reviewer": "v1",
                "approve": True,
                "invalid": False,
                "reran_checks": True,
                "workspace_revision": "rev-2",
                "check_receipts": [
                    {
                        "receipt_id": "r-1",
                        "source": "runtime_verification_report",
                        "status": "passed",
                        "workspace_revision": "rev-2",
                    }
                ],
            },
            {"type": "branch/consumed", "branch_id": "w1", "caller": "trunk",
             "state": "completed"},
            {"type": "turn/completed", "status": "completed", "workspace_revision": "rev-2"},
        ],
    )
    obs = pb._observe_strategy_from_session(sid, sessions_dir=tmp_path)
    assert obs["telemetry_status"] == "known"
    assert obs["branch_used"] is True
    assert obs["legacy_swarm_used"] is False
    assert obs["verified_review"] is True
    assert obs["verifier_used"] is True
    assert obs["workers_spawned"] == 1
    assert obs["verifiers_spawned"] == 1
    assert obs["review_targets_matched"] == 1
    assert obs["verified_check_receipts"] >= 1
    assert obs["valid_approvals"] == 1
    assert obs["valid_rejections"] == 0
    assert obs["unverified_reviews"] == 0
    assert obs["waived_reviews"] == 0
    assert obs["parent_consumed"] is True
    assert obs["final_delivered"] is True
    assert obs["unverified_reasons"] == []
    assert pb._strategy_adherence(obs, pb.STRATEGIES["swarm_verified"]) is True


def test_missing_verifier_and_wrong_target_and_self_review_fail(tmp_path: Path) -> None:
    # Missing verifier
    sid_no_v = _write_session(
        tmp_path,
        "s-no-v",
        [
            {"type": "branch/spawned", "branch_id": "w1", "role": "worker"},
            {"type": "turn/completed", "counts": {}},
        ],
    )
    obs_no_v = pb._observe_strategy_from_session(sid_no_v, sessions_dir=tmp_path)
    assert obs_no_v["verified_review"] is False
    assert "missing_verifier" in obs_no_v["unverified_reasons"]
    assert pb._strategy_adherence(obs_no_v, pb.STRATEGIES["swarm_verified"]) is False

    # Wrong target
    sid_wrong = _write_session(
        tmp_path,
        "s-wrong-target",
        [
            {"type": "branch/spawned", "branch_id": "w1", "role": "worker"},
            {"type": "branch/spawned", "branch_id": "w2", "role": "worker"},
            {"type": "branch/spawned", "branch_id": "v1", "role": "verifier", "reviewer_of": "w1"},
            {"type": "tool/executed", "branch_id": "v1", "tool": "pytest", "ok": True},
            {
                "type": "branch/reviewed",
                "branch_id": "w2",
                "reviewer": "v1",
                "approve": True,
                "invalid": False,
                "reran_checks": True,
                "check_receipts": [{"receipt_id": "c1", "exit_code": 0}],
            },
        ],
    )
    obs_wrong = pb._observe_strategy_from_session(sid_wrong, sessions_dir=tmp_path)
    assert obs_wrong["verified_review"] is False
    assert obs_wrong["review_targets_matched"] == 0
    assert "review_target_mismatch" in obs_wrong["unverified_reasons"]

    # Self-review
    sid_self = _write_session(
        tmp_path,
        "s-self-review",
        [
            {"type": "branch/spawned", "branch_id": "w1", "role": "worker"},
            {"type": "tool/executed", "branch_id": "w1", "tool": "pytest", "ok": True},
            {
                "type": "branch/reviewed",
                "branch_id": "w1",
                "reviewer": "w1",
                "approve": True,
                "invalid": False,
                "reran_checks": True,
                "check_receipts": [{"receipt_id": "c1", "exit_code": 0}],
            },
        ],
    )
    obs_self = pb._observe_strategy_from_session(sid_self, sessions_dir=tmp_path)
    assert obs_self["verified_review"] is False
    assert "self_review" in obs_self["unverified_reasons"]


def test_stale_workspace_revision_and_claim_only_without_checks_fail(tmp_path: Path) -> None:
    # Claim-only: reran_checks=True without any check receipt or verifier check execution
    sid_claim = _write_session(
        tmp_path,
        "s-claim-only",
        [
            {"type": "branch/spawned", "branch_id": "w1", "role": "worker"},
            {"type": "branch/spawned", "branch_id": "v1", "role": "verifier", "reviewer_of": "w1"},
            {
                "type": "branch/reviewed",
                "branch_id": "w1",
                "reviewer": "v1",
                "approve": True,
                "invalid": False,
                "reran_checks": True,
            },
        ],
    )
    obs_claim = pb._observe_strategy_from_session(sid_claim, sessions_dir=tmp_path)
    assert obs_claim["verified_review"] is False
    assert obs_claim["verified_check_receipts"] == 0
    assert "missing_check_evidence" in obs_claim["unverified_reasons"]
    assert pb._strategy_adherence(obs_claim, pb.STRATEGIES["swarm_verified"]) is False

    # Stale workspace revision: worker advanced to rev-2, review only checked rev-1
    sid_stale = _write_session(
        tmp_path,
        "s-stale-rev",
        [
            {
                "type": "branch/spawned",
                "branch_id": "w1",
                "role": "worker",
                "workspace_revision": "rev-1",
            },
            {
                "type": "branch/completed",
                "branch_id": "w1",
                "workspace_revision": "rev-2",
            },
            {"type": "branch/spawned", "branch_id": "v1", "role": "verifier", "reviewer_of": "w1"},
            {
                "type": "branch/reviewed",
                "branch_id": "w1",
                "reviewer": "v1",
                "approve": True,
                "invalid": False,
                "reran_checks": True,
                "workspace_revision": "rev-1",
                "check_receipts": [
                    {"receipt_id": "c1", "exit_code": 0, "workspace_revision": "rev-1"}
                ],
            },
        ],
    )
    obs_stale = pb._observe_strategy_from_session(sid_stale, sessions_dir=tmp_path)
    assert obs_stale["verified_review"] is False
    assert "stale_workspace_revision" in obs_stale["unverified_reasons"]
    assert pb._strategy_adherence(obs_stale, pb.STRATEGIES["swarm_verified"]) is False


def test_reject_without_reverify_fails_then_reverify_on_new_revision_passes(tmp_path: Path) -> None:
    base_events = [
        {
            "type": "branch/spawned",
            "branch_id": "w1",
            "role": "worker",
            "workspace_revision": "rev-1",
        },
        {"type": "branch/spawned", "branch_id": "v1", "role": "verifier", "reviewer_of": "w1"},
        {
            "type": "branch/reviewed",
            "branch_id": "w1",
            "reviewer": "v1",
            "approve": False,
            "invalid": False,
            "reran_checks": True,
            "workspace_revision": "rev-1",
            "check_receipts": [{"receipt_id": "c1", "status": "failed",
                                "workspace_revision": "rev-1",
                                "source": "runtime_verification_report"}],
        },
    ]
    sid_rej = _write_session(tmp_path, "s-reject-only", base_events)
    obs_rej = pb._observe_strategy_from_session(sid_rej, sessions_dir=tmp_path)
    assert obs_rej["valid_rejections"] == 1
    assert obs_rej["valid_approvals"] == 0
    assert obs_rej["verified_review"] is False
    assert "rejected_without_reverify" in obs_rej["unverified_reasons"]
    assert pb._strategy_adherence(obs_rej, pb.STRATEGIES["swarm_verified"]) is False

    # Now remediate on rev-2 and re-verify with v2 -> approve=True
    reverified_events = [
        *base_events,
        {"type": "branch/completed", "branch_id": "w1", "workspace_revision": "rev-2"},
        {"type": "branch/spawned", "branch_id": "v2", "role": "verifier", "reviewer_of": "w1"},
        {
            "type": "branch/reviewed",
            "branch_id": "w1",
            "reviewer": "v2",
            "approve": True,
            "invalid": False,
            "reran_checks": True,
            "workspace_revision": "rev-2",
            "check_receipts": [{"receipt_id": "c2", "status": "passed",
                                "workspace_revision": "rev-2",
                                "source": "runtime_verification_report"}],
        },
        {"type": "branch/consumed", "branch_id": "w1", "caller": "trunk",
         "state": "completed"},
        {"type": "turn/completed", "status": "completed", "workspace_revision": "rev-2"},
    ]
    sid_ok = _write_session(tmp_path, "s-reverified", reverified_events)
    obs_ok = pb._observe_strategy_from_session(sid_ok, sessions_dir=tmp_path)
    assert obs_ok["valid_approvals"] == 1
    assert obs_ok["verified_review"] is True
    assert obs_ok["parent_consumed"] is True
    assert obs_ok["final_delivered"] is True
    assert pb._strategy_adherence(obs_ok, pb.STRATEGIES["swarm_verified"]) is True


def test_waived_review_and_missing_or_corrupt_telemetry(tmp_path: Path) -> None:
    sid_waived = _write_session(
        tmp_path,
        "s-waived",
        [
            {"type": "branch/spawned", "branch_id": "w1", "role": "worker"},
            {"type": "branch/spawned", "branch_id": "v1", "role": "verifier", "reviewer_of": "w1"},
            {
                "type": "branch/reviewed",
                "branch_id": "w1",
                "reviewer": "v1",
                "approve": True,
                "invalid": False,
                "reran_checks": True,
                "review_items_waived": True,
                "check_receipts": [{"receipt_id": "c1", "exit_code": 0}],
            },
        ],
    )
    obs_waived = pb._observe_strategy_from_session(sid_waived, sessions_dir=tmp_path)
    assert obs_waived["waived_reviews"] == 1
    assert obs_waived["verified_review"] is False
    assert "review_waived" in obs_waived["unverified_reasons"]

    # Corrupt JSONL
    corrupt_path = tmp_path / "s-corrupt.jsonl"
    corrupt_path.write_text('{"type": "turn/completed"}\n{not-valid-json\n', encoding="utf-8")
    obs_corrupt = pb._observe_strategy_from_session("s-corrupt", sessions_dir=tmp_path)
    assert obs_corrupt["telemetry_status"] == "unknown"
    assert pb._strategy_adherence(obs_corrupt, pb.STRATEGIES["swarm_verified"]) is None


def test_summarize_strategy_preserves_intention_to_treat_and_adds_compliant_subset() -> None:
    records = [
        {
            "task": "t1",
            "passed": True,
            "strategy_adhered": True,
            "cost_usd": 0.10,
            "cost_complete": True,
            "duration_s": 10.0,
            "tokens": {"total_tokens": 1000},
        },
        {
            "task": "t2",
            "passed": False,
            "strategy_adhered": False,
            "cost_usd": 0.30,
            "duration_s": 30.0,
            "tokens": {"total_tokens": 3000},
        },
        {
            "task": "t3",
            "passed": False,
            "strategy_adhered": None,
            "cost_usd": 0.20,
            "duration_s": 20.0,
            "tokens": {"total_tokens": 2000},
        },
    ]
    summary = pb.summarize_strategy(records)
    # Intention-to-treat keeps all 3 runs without dropping non-compliant/unknown
    assert summary["runs"] == 3
    assert summary["passed_runs"] == 1
    assert summary["compliant_runs"] == 1
    assert summary["non_compliant_runs"] == 1
    assert summary["unknown_adherence_runs"] == 1
    subset = summary["compliant_subset"]
    assert subset["runs"] == 1
    assert subset["passed_runs"] == 1
    assert subset["pass_rate"] == 1.0
    assert subset["cost_per_successful_task"] == 0.1
    assert subset["duration_p50_s"] == 10.0
    assert subset["tokens_mean"] == 1000.0


def test_no_false_approval_from_untrusted_or_incomplete_review(tmp_path):
    common = [
        {"type": "branch/spawned", "branch_id": "w", "role": "worker"},
        {"type": "branch/spawned", "branch_id": "v", "role": "verifier", "reviewer_of": "w"},
    ]
    review = {
        "type": "branch/reviewed", "branch_id": "w", "reviewer": "v",
        "approve": True, "invalid": False, "reran_checks": True,
        "workspace_revision": "rev",
        "check_receipts": [{"receipt_id": "r", "source": "runtime_verification_report",
                            "status": "passed", "workspace_revision": "rev"}],
    }
    consume = {"type": "branch/consumed", "caller": "trunk", "state": "completed", "branch_id": "w"}
    done = {"type": "turn/completed", "status": "completed", "workspace_revision": "rev"}
    cases = [
        [*common, {**review, "check_receipts": [{"receipt_id": "fake", "exit_code": 0}]},
         consume, done],
        [*common, review, done],
        [*common, review, consume, {**done, "workspace_revision": "different"}],
        [*common, {"type": "branch/spawned", "branch_id": "other", "role": "worker"},
         review, consume, done],
        [*common, review, {**review, "invalid": True}, consume, done],
        [*common, {**review, "check_receipts": [
            *review["check_receipts"],
            {"receipt_id": "failed", "source": "runtime_verification_report",
             "status": "failed", "workspace_revision": "rev"},
        ]}, consume, done],
    ]
    for idx, events in enumerate(cases):
        sid = _write_session(tmp_path, f"no-false-{idx}", events)
        obs = pb._observe_strategy_from_session(sid, sessions_dir=tmp_path)
        assert pb._strategy_adherence(obs, pb.STRATEGIES["swarm_verified"]) is False


@pytest.mark.asyncio
async def test_real_verifier_shell_receipt_is_bound_to_current_run(tmp_path, monkeypatch):
    """实际执行本地合成 pytest，而非模型声明或伪造 check_receipts。"""
    from _runtime_factories import make_agent

    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
    from xsgent.agent.session import Session
    from xsgent.agent.tools import build_default_registry
    from xsgent.config import ModelPrice
    from xsgent.llm import ACTIVE_SPEND_BUDGET, SpendBudget, ToolCall

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "test_ok.py").write_text("def test_ok(): assert 1 == 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.name=synthetic", "-c", "user.email=synthetic@example.invalid",
         "commit", "-qm", "fixture"], cwd=root, check=True,
    )
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    session = Session(id="verifier-test", cwd=str(root), created_at="2026-01-01T00:00:00Z")
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS, approval=ApprovalPolicy.NEVER,
    )
    agent = make_agent(
        llm=cast(Any, object()), registry=build_default_registry(root),
        approval_service=ApprovalService(session), branch_role_kind="verifier",
        branch_id="v1",
    )
    agent._branch_run_id = "synthetic-run"
    price = ModelPrice(model="synthetic", input_per_million=1, output_per_million=1)
    token = ACTIVE_SPEND_BUDGET.set(SpendBudget(1, lambda _u, _p: 0.0, price))
    try:
        for call_id, flags in (("real", ["-q", "-p", "no:cacheprovider"]), ("help", ["--version"])):
            call = ToolCall(
                id=call_id, name="run_command",
                arguments=json.dumps({"argv": [sys.executable, "-m", "pytest", *flags]}),
            )
            await agent._execute_tool_with_meta(call, session)
        reports = {r["report_id"]: r for r in session._verification_reports}
        assert reports["shell-real"]["status"] == "passed"
        assert reports["shell-real"]["receipt_revision"]
        assert reports["shell-real"]["branch_run_id"] == "synthetic-run"
        assert not reports["shell-help"].get("receipt_revision")
        captured = {}

        class Engine:
            def submit_run_review(self, _branch_id, **kwargs):
                captured.update(kwargs)
                return {"approve": True}

        monkeypatch.setattr(agent, "_ensure_branch_engine", lambda _session: Engine())
        await agent._run_branch_tool(ToolCall(
            id="review", name="branch_review",
            arguments=json.dumps({"branch_id": "worker", "approve": True, "reran_checks": True}),
        ), session)
        assert [r["receipt_id"] for r in captured["check_receipts"]] == ["shell-real"]
        assert captured["review_workspace_revision"] == reports["shell-real"]["receipt_revision"]
        (root / "test_ok.py").write_text("def test_ok(): assert False\n", encoding="utf-8")
        await agent._run_branch_tool(ToolCall(
            id="review2", name="branch_review",
            arguments=json.dumps({"branch_id": "worker", "approve": True, "reran_checks": True}),
        ), session)
        assert captured["check_receipts"] == []
    finally:
        ACTIVE_SPEND_BUDGET.reset(token)
        await agent.aclose()


@pytest.mark.asyncio
async def test_real_cpp_ctest_receipt_rejects_empty_and_query(tmp_path, monkeypatch):
    """Build and execute a real synthetic C++ test through the verifier tool path."""
    import shutil

    from _runtime_factories import make_agent

    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
    from xsgent.agent.session import Session
    from xsgent.agent.tools import build_default_registry
    from xsgent.config import ModelPrice
    from xsgent.llm import ACTIVE_SPEND_BUDGET, SpendBudget, ToolCall

    if not shutil.which("cmake") or not shutil.which("ctest"):
        pytest.skip("CMake/CTest unavailable")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / ".gitignore").write_text("build/\nempty/\n", encoding="utf-8")
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.15)\n"
        "project(receipt LANGUAGES CXX)\nenable_testing()\n"
        "add_executable(check main.cpp)\nadd_test(NAME smoke COMMAND check)\n",
        encoding="utf-8",
    )
    (root / "main.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
    for argv in (
        ["git", "init", "-q"],
        ["git", "add", "."],
        ["git", "-c", "user.name=synthetic", "-c", "user.email=synthetic@example.invalid",
         "commit", "-qm", "fixture"],
        ["cmake", "-S", ".", "-B", "build"],
        ["cmake", "--build", "build", "--config", "Debug"],
    ):
        subprocess.run(argv, cwd=root, check=True, capture_output=True)
    (root / "empty").mkdir()
    # CI can fold passing CTest lines. Verification must be independent from the
    # rendered output, and fake display text must never create execution evidence.
    from xsgent.agent import tools

    monkeypatch.setattr(
        tools, "_compact_command_output",
        lambda _text, command, _context: (
            "1/1 Test #1: fake .... Passed 0.01 sec\n"
            "100% tests passed, 0 tests failed out of 1"
            if "-N" in command or "empty" in command else "[test-output 摘要] 无逐项记录"
        ),
    )
    session = Session(id="cpp-verifier-test", cwd=str(root), created_at="2026-01-01T00:00:00Z")
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS, approval=ApprovalPolicy.NEVER,
    )
    agent = make_agent(
        llm=cast(Any, object()), registry=build_default_registry(root),
        approval_service=ApprovalService(session), branch_role_kind="verifier",
        branch_id="v1",
    )
    agent._branch_run_id = "synthetic-cpp-run"
    price = ModelPrice(model="synthetic", input_per_million=1, output_per_million=1)
    token = ACTIVE_SPEND_BUDGET.set(SpendBudget(1, lambda _u, _p: 0.0, price))
    try:
        for call_id, argv in (
            ("cpp-real", ["ctest", "--test-dir", "build", "-C", "Debug", "--output-on-failure"]),
            ("cpp-query", ["ctest", "--test-dir", "build", "-N"]),
            ("cpp-empty", ["ctest", "--test-dir", "empty"]),
        ):
            await agent._execute_tool_with_meta(
                ToolCall(id=call_id, name="run_command", arguments=json.dumps({"argv": argv})),
                session,
            )
        reports = {r["report_id"]: r for r in session._verification_reports}
        assert reports["shell-cpp-real"]["status"] == "passed"
        assert reports["shell-cpp-real"]["receipt_revision"]
        assert not reports["shell-cpp-query"].get("receipt_revision")
        assert not reports["shell-cpp-empty"].get("receipt_revision")
    finally:
        ACTIVE_SPEND_BUDGET.reset(token)
        await agent.aclose()
