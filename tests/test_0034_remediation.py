"""0034 交付验证与运行时审计整改回归测试（覆盖 AT-F1 至 AT-F9）。"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from _runtime_factories import make_branch_engine

from xsgent.agent.branch import AcceptanceItem, ReviewItemVerdict
from xsgent.agent.branch.models import BranchControlError
from xsgent.agent.git_state import GitStateError, Repo
from xsgent.agent.goal import GoalState, GoalStatus, build_goal_facts
from xsgent.agent.process_runtime import decode_process_output
from xsgent.agent.sandbox_windows_exec import _SetupError, _validate_root
from xsgent.agent.session import Session
from xsgent.agent.toolchain.merge_queue import MergeQueue
from xsgent.agent.toolchain.queue_tools import MergeQueueStatusArgs, _merge_queue_status_handler
from xsgent.agent.tools import ToolContext
from xsgent.agent.verification.claims import evaluate_claim_check
from xsgent.agent.verification.gate import evaluate_delivery_gate
from xsgent.agent.verification.reducer import reduce_verification_evidence
from xsgent.agent.worktrees import ERR_CHECKPOINT_FAILED, WorktreeError, WorktreeStore
from xsgent.config import DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_mod(mod_name: str, rel_path: str) -> Any:
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "base.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# AT-F1: MergeQueue selective delivery, missing round fail-closed, durable intent
# ---------------------------------------------------------------------------


async def test_f1_selective_delivery_and_missing_round_fail_closed(tmp_path: Path) -> None:
    tp = _load_mod("xsgent_test_tp_0034", "tests/test_toolchain_parallel.py")
    repo, sha = tp._init_queue_repo(tmp_path)
    alpha = tp._commit_branch(repo, "task-alpha", {"alpha.py": "a = 1\n"}, "alpha")
    beta = tp._commit_branch(repo, "task-beta", {"beta.py": "b = 2\n"}, "beta")
    queue = MergeQueue(repo, target_ref="HEAD")
    queue.enqueue(tp._phase2_contract("alpha", sha, write_scope=["alpha.py"]), alpha)
    queue.enqueue(tp._phase2_contract("beta", sha, write_scope=["beta.py"]), beta)
    await queue.process(tp._FakeAcceptanceRunner(fail_on_combined=False))

    # Selective patch delivery of subset must be blocked (never leak beta.py)
    patch_res = queue.deliver(task_ids=["alpha"], merge_permission=False)
    assert patch_res.ready is False
    assert patch_res.consistent is False
    assert patch_res.mode == "blocked"
    assert "beta.py" not in patch_res.patch

    # Selective merge delivery of subset must also be blocked (never touch workspace)
    merge_res = queue.deliver(task_ids=["alpha"], merge_permission=True)
    assert merge_res.ready is False
    assert merge_res.mode == "blocked"
    assert not (repo / "beta.py").exists()

    # Full verified set delivery succeeds
    full_res = queue.deliver(task_ids=["alpha", "beta"], merge_permission=False)
    assert full_res.ready is True
    assert full_res.consistent is True
    assert "alpha.py" in full_res.patch and "beta.py" in full_res.patch

    # Missing authoritative round record must fail closed
    queue.state.rounds.clear()
    queue._save()
    missing_res = queue.deliver(task_ids=["alpha", "beta"], merge_permission=False)
    assert missing_res.ready is False
    assert missing_res.test_report.get("passed") is False


async def test_f1_pending_delivery_crash_recovery(tmp_path: Path) -> None:
    tp = _load_mod("xsgent_test_tp_0034", "tests/test_toolchain_parallel.py")
    repo, sha = tp._init_queue_repo(tmp_path)
    alpha = tp._commit_branch(repo, "task-alpha", {"alpha.py": "a = 1\n"}, "alpha")
    queue = MergeQueue(repo, target_ref="HEAD")
    queue.enqueue(tp._phase2_contract("alpha", sha, write_scope=["alpha.py"]), alpha)
    await queue.process(tp._FakeAcceptanceRunner(fail_on_combined=False))

    # Simulate crash after writing pending_delivery but before HEAD moved
    round_rec = queue.state.rounds[-1]
    queue.state.pending_delivery = {
        "operation_id": "op-crash-1",
        "tasks": ["alpha"],
        "combo_commit": round_rec.combo_commit,
        "expected_old_head": sha,
        "started_at": "2026-12-28T00:00:00Z",
    }
    queue._save()

    reloaded = MergeQueue(repo, target_ref="HEAD")
    assert reloaded.state.pending_delivery is None
    assert reloaded.state.candidates["alpha"].state == "passed"


# ---------------------------------------------------------------------------
# AT-F2: WorktreeStore.apply verify_failed preservation & checkpoint fail-closed
# ---------------------------------------------------------------------------


def test_f2_verify_failed_preserves_worktree_and_checkpoint_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = WorktreeStore(repo)
    rec = store.create("wt-f2")
    (Path(rec.path) / "base.py").write_text("x = 2\n", encoding="utf-8")
    store.finish(rec.id, "done")

    # Checkpoint failure must abort fail-closed without mutating main workspace
    with (
        patch("xsgent.agent.worktrees.create_checkpoint", side_effect=GitStateError("boom")),
        pytest.raises(WorktreeError) as exc_info,
    ):
        store.apply(rec.id)
    assert exc_info.value.code == ERR_CHECKPOINT_FAILED
    assert (repo / "base.py").read_text(encoding="utf-8") == "x = 1\n"

    # Composition verify failure with cleanup=True must NOT delete branch/worktree
    res = store.apply(
        rec.id,
        cleanup=True,
        verify_command=f"{sys.executable} -c 'raise SystemExit(1)'",
    )
    assert res["ok"] is False
    assert res["cleaned"] is False
    updated = store.resolve(rec.id)
    assert updated is not None
    assert updated.state == "verify_failed"
    assert Path(rec.path).exists()


# ---------------------------------------------------------------------------
# AT-F3: Windows mixed encoding line fallback & ancestor symlink validation
# ---------------------------------------------------------------------------


def test_f3_mixed_utf8_and_cp936_line_decoding() -> None:
    utf8_line = "第一行UTF8中文\n".encode()
    gbk_line = "第二行GBK报错\n".encode("gbk")
    decoded = decode_process_output(
        utf8_line + gbk_line,
        is_windows=True,
        oem_encoding_fn=lambda: "gbk",
    )
    assert "第一行UTF8中文" in decoded
    assert "第二行GBK报错" in decoded


def test_f3_validate_root_rejects_ancestor_symlink(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    os.symlink(real_dir, link_dir)
    nested = link_dir / "child"
    nested.mkdir()
    with pytest.raises(_SetupError, match=r"符号链接|目录联接"):
        _validate_root(nested)


# ---------------------------------------------------------------------------
# AT-F4: Paired benchmark branch/* telemetry & fail-closed unknown adherence
# ---------------------------------------------------------------------------


def test_f4_benchmark_telemetry_schema_and_unknown_adherence(tmp_path: Path) -> None:
    pb = _load_mod("xsgent_evals_paired_benchmark_0034", "evals/paired_benchmark.py")
    assert pb.OBSERVER_SCHEMA_VERSION >= 2
    assert pb.STRATEGY_SCHEMA_VERSION >= 2

    spec = pb.STRATEGIES["swarm_verified"]

    # Missing session file -> telemetry_status=unknown, adherence=None (never fake True)
    obs_missing = pb._observe_strategy_from_session("missing-id", sessions_dir=tmp_path)
    assert obs_missing["telemetry_status"] == "unknown"
    assert pb._strategy_adherence(obs_missing, spec) is None

    # Current branch/* events are recognized
    sess_file = tmp_path / "s-f4.jsonl"
    events = [
        {"type": "branch/spawned", "branch_id": "b1", "worktree_id": "wt1"},
        {"type": "branch/spawned", "branch_id": "v1", "role": "verifier", "reviewer_of": "b1"},
        {
            "type": "tool/executed",
            "branch_id": "v1",
            "tool": "pytest",
            "ok": True,
        },
        {
            "type": "branch/reviewed",
            "branch_id": "b1",
            "reviewer": "v1",
            "approve": True,
            "invalid": False,
            "reran_checks": True,
            "check_receipts": [{"receipt_id": "chk-1", "command": "pytest", "exit_code": 0}],
        },
        {"type": "worktree/applied", "worktree_id": "wt1"},
    ]
    sess_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    obs = pb._observe_strategy_from_session("s-f4", sessions_dir=tmp_path)
    assert obs["telemetry_status"] == "known"
    assert obs["subagents_spawned"] == 2
    # Generic worktree review without same-checkout runtime evidence cannot prove compliance.
    assert obs["verifier_used"] is False
    assert obs["worktree_used"] is True
    assert pb._strategy_adherence(obs, spec) is False

    # Summary reports telemetry coverage
    summary = pb.summarize_strategy(
        [
            {
                "task": "t1",
                "passed": True,
                "strategy_adhered": True,
                "observed": {"telemetry_status": "known"},
                "elapsed_s": 1.0,
                "tokens": 100,
            },
            {
                "task": "t2",
                "passed": False,
                "strategy_adhered": None,
                "observed": {"telemetry_status": "unknown"},
                "elapsed_s": 1.0,
                "tokens": 100,
            },
        ]
    )
    assert summary["telemetry_known"] == 1
    assert summary["telemetry_unknown"] == 1
    assert summary["telemetry_coverage"] == 0.5


# ---------------------------------------------------------------------------
# AT-F5: Cross-domain failure cannot be washed out by unrelated pass
# ---------------------------------------------------------------------------


def test_f5_cross_domain_failure_not_washed_out_by_lint_pass() -> None:
    reports = [
        {
            "report_id": "r-test-fail",
            "tool": "pytest",
            "domain": "test",
            "scope": "full",
            "status": "failed",
            "summary": "1 failed",
            "workspace_version": "v1",
            "at": 10.0,
        },
        {
            "report_id": "r-lint-pass",
            "tool": "ruff",
            "domain": "lint",
            "scope": "full",
            "status": "passed",
            "summary": "All checks passed",
            "workspace_version": "v1",
            "at": 11.0,
        },
    ]
    reduced = reduce_verification_evidence(reports, workspace_version="v1")
    assert reduced.passed is False
    assert len(reduced.unresolved_failures) == 1
    assert reduced.unresolved_failures[0]["report_id"] == "r-test-fail"

    claim = evaluate_claim_check(
        "All tests passed",
        turn_id="t1",
        saw_edit=True,
        reports=reports,
        scope_seed="/repo",
        workspace_version="v1",
    )
    assert claim is not None
    assert claim["state"] == "false_positive"

    gate = evaluate_delivery_gate(
        claim_kind=str(claim["kind"]),
        saw_edit=True,
        reports=reports,
        workspace_version="v1",
        claimed_domains=list(claim.get("domains") or ()),
    )
    assert gate["decision"] == "block_success"


# ---------------------------------------------------------------------------
# AT-F6: Structured review items default enabled & blank/trivial evidence rejected
# ---------------------------------------------------------------------------


def test_f6_default_review_items_and_concrete_evidence(tmp_path: Path) -> None:
    assert DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS is True
    br = _load_mod("xsgent_test_br_0034", "tests/test_branch_review_phase2.py")
    engine = make_branch_engine(root=tmp_path)
    assert engine.require_review_items is True
    br._register_target(
        engine,
        branch_id="b-f6",
        items=(AcceptanceItem(id="a1", statement="must verify"),),
    )
    with pytest.raises(BranchControlError, match="具体证据"):
        engine.submit_review(
            "b-f6",
            approve=True,
            items=[ReviewItemVerdict(id="a1", verdict="pass", evidence="")],
        )
    with pytest.raises(BranchControlError, match="具体证据"):
        engine.submit_review(
            "b-f6",
            approve=True,
            items=[ReviewItemVerdict(id="a1", verdict="pass", evidence="ok")],
        )
    # Rejection without full items is allowed
    rej = engine.submit_review("b-f6", approve=False, feedback="needs work")
    assert rej["approve"] is False
    assert rej["feedback"] == "needs work"


# ---------------------------------------------------------------------------
# AT-F7: OpenAI-compatible streaming usage merge
# ---------------------------------------------------------------------------


async def test_f7_streaming_usage_merge_preserves_prior_fields() -> None:
    tl = _load_mod("xsgent_test_llm_0034", "tests/test_llm.py")
    u1 = SimpleNamespace(
        prompt_tokens=120,
        completion_tokens=0,
        total_tokens=120,
        prompt_tokens_details=SimpleNamespace(cached_tokens=30),
    )
    u2 = SimpleNamespace(prompt_tokens=None, completion_tokens=12, total_tokens=132)
    llm, _ = tl._llm(
        tl.FakeCompletions([tl._chunk("ok", usage=u1), tl._chunk(with_choice=False, usage=u2)])
    )
    events = [e async for e in llm.stream_turn(tl.MESSAGES)]
    usage = next(e.usage for e in events if isinstance(e, tl.TurnComplete))
    assert usage is not None
    assert usage.prompt_tokens == 120
    assert usage.completion_tokens == 12
    assert usage.total_tokens == 132
    assert usage.cached_tokens == 30
    assert usage.cache_reported is True


# ---------------------------------------------------------------------------
# AT-F8: Async I/O offload heartbeat & AST regression guard
# ---------------------------------------------------------------------------


async def test_f8_queue_status_does_not_block_event_loop(tmp_path: Path) -> None:
    tp = _load_mod("xsgent_test_tp_0034", "tests/test_toolchain_parallel.py")
    repo, _ = tp._init_queue_repo(tmp_path)
    queue = MergeQueue(repo, target_ref="HEAD")
    queue._save()
    original = Repo.run
    gaps: list[float] = []
    stop = False

    async def heartbeat() -> None:
        last = time.monotonic()
        while not stop:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append((now - last) * 1000.0)
            last = now

    def slow_run(self: Repo, *args: str, **kwargs: Any) -> str:
        time.sleep(0.06)
        return original(self, *args, **kwargs)

    hb = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.02)
    with patch.object(Repo, "run", slow_run):
        await _merge_queue_status_handler(MergeQueueStatusArgs(), ToolContext(root=repo))
    await asyncio.sleep(0.02)
    stop = True
    await hb
    assert max(gaps) < 45.0


def test_f8_ast_no_direct_subprocess_run_in_offloaded_async_handlers() -> None:
    """AST 守卫：已 offload 的异步工具入口不得直接同步调用 subprocess.run。"""
    targets = [
        Path("src/xsgent/agent/toolchain/queue_tools.py"),
        Path("src/xsgent/agent/toolchain/mutation.py"),
        Path("src/xsgent/agent/toolchain/diffprobe.py"),
        Path("src/xsgent/agent/toolchain/bisect.py"),
        Path("src/xsgent/agent/toolchain/ddmin.py"),
    ]
    violations: list[str] = []
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                for inner in ast.walk(node):
                    if (
                        isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Attribute)
                        and inner.func.attr == "run"
                        and isinstance(inner.func.value, ast.Name)
                        and inner.func.value.id == "subprocess"
                    ):
                        violations.append(f"{path}:{node.name}:line {inner.lineno}")
    assert violations == []


# ---------------------------------------------------------------------------
# AT-F9: /goal progress guard, bounded facts header, verify_mode
# ---------------------------------------------------------------------------


async def test_f9_goal_no_progress_pauses_and_facts_preserve_early_evidence(tmp_path: Path) -> None:
    tg = _load_mod("xsgent_test_goal_0034", "tests/test_goal.py")
    (tmp_path / "a.txt").write_text("same", encoding="utf-8")
    sess = tg._session(tmp_path, "unmet goal")
    calls = []
    for i in range(4):
        calls.extend(
            [
                tg._turn(
                    tool_calls=[
                        tg.ToolCall(
                            id=f"c{i}",
                            name="read_file",
                            arguments=json.dumps({"path": "a.txt"}),
                        )
                    ]
                ),
                tg._turn(text="still working"),
            ]
        )
    main = tg.ScriptedLLM(calls)
    judge = tg.JudgeLLM(['{"verdict":"not_met","reason":"unchanged"}'] * 4)
    notices: list[str] = []
    agent = tg._agent(tmp_path, sess, main, judge, notices=notices, goal_max_rounds=5)
    await agent.run(sess, "unmet goal")

    assert sess.goal is not None
    assert sess.goal.status is GoalStatus.PAUSED
    assert sess.goal.pause_reason == "no_progress"
    assert sess.goal.rounds < 5
    assert any("无有效进展" in n for n in notices)

    # Facts header preserves early evidence and round-trip serializes verify_mode
    g_state = GoalState.from_dict(
        {
            **sess.goal.to_dict(),
            "verify_mode": "check-then-llm",
            "pause_reason": "no_progress",
        }
    )
    assert g_state.verify_mode == "check-then-llm"
    assert g_state.pause_reason == "no_progress"

    sess2 = Session(id="s-facts", created_at="2026-12-28T00:00:00+08:00", cwd=str(tmp_path))
    goal2 = sess2.set_goal("long goal", verify_mode="llm-only")
    sess2.append_message(
        {"role": "tool", "tool_call_id": "c1", "content": "EARLY_VERIFY_TOKEN_XYZ"}
    )
    for i in range(60):
        sess2.append_message({"role": "assistant", "content": f"filler {i} " + "word " * 80})
    facts = build_goal_facts(sess2, goal2)
    assert "EARLY_VERIFY_TOKEN_XYZ" in facts
    assert "verify_mode=llm-only" in facts


async def test_f1_process_excludes_concurrent_queue_mutation(tmp_path: Path) -> None:
    from xsgent.agent.toolchain.merge_queue import MergeQueueError

    tp = _load_mod("xsgent_test_tp_0034", "tests/test_toolchain_parallel.py")
    repo, sha = tp._init_queue_repo(tmp_path)
    alpha = tp._commit_branch(repo, "task-alpha", {"alpha.py": "a=1\n"}, "alpha")
    beta = tp._commit_branch(repo, "task-beta", {"beta.py": "b=2\n"}, "beta")
    queue = MergeQueue(repo)
    queue.enqueue(tp._phase2_contract("alpha", sha, write_scope=["alpha.py"]), alpha)
    concurrent = MergeQueue(repo)
    started = asyncio.Event()
    resume = asyncio.Event()

    class PausedRunner(tp._FakeAcceptanceRunner):
        async def run(self, request: Any) -> Any:
            started.set()
            await resume.wait()
            return await super().run(request)

    task = asyncio.create_task(queue.process(PausedRunner(fail_on_combined=False)))
    try:
        await asyncio.wait_for(started.wait(), 10)
        with pytest.raises(MergeQueueError):
            concurrent.enqueue(tp._phase2_contract("beta", sha, write_scope=["beta.py"]), beta)
        with pytest.raises(MergeQueueError):
            await concurrent.process()
    finally:
        resume.set()
        await task
    concurrent.enqueue(tp._phase2_contract("beta", sha, write_scope=["beta.py"]), beta)
    final = MergeQueue(repo)
    assert set(final.state.candidates) == {"alpha", "beta"}
    assert final.state.candidates["alpha"].state == "passed"


def test_f2_failed_apply_preserves_external_edit_and_index(tmp_path: Path) -> None:
    w = _load_mod("composition_review_0034", "tests/test_composition_verify.py")
    repo = w._init_repo(tmp_path)
    store = w._prepared_worktree(repo)
    f = repo / "src/a.py"
    f.write_text("value = 99\n")
    _git(repo, "add", "src/a.py")
    f.write_text("value = 1\n")
    original = Repo.run

    def injected(self: Repo, *args: str, **kwargs: Any) -> str:
        if args and args[0] == "apply" and "--check" not in args:
            # 另一个编辑器不服从本程序的文件锁。
            f.write_text("external_edit = 123\n")
            assert store.resolve("wt-comp").applied_checkpoint is not None
            raise GitStateError("injected apply failure")
        return original(self, *args, **kwargs)

    with patch.object(Repo, "run", injected), pytest.raises(WorktreeError) as error:
        store.apply("wt-comp")
    assert f.read_text() == "external_edit = 123\n"
    assert _git(repo, "show", ":src/a.py") == "value = 99"
    assert error.value.data["rollback_ok"] is False
    assert store.resolve("wt-comp").state == "recovery_required"


def test_f5_scoped_and_generic_reports_cannot_confirm_full_test_claim() -> None:
    def claim(rows: list[dict[str, Any]]) -> Any:
        return evaluate_claim_check(
            "All tests passed",
            turn_id="t",
            saw_edit=True,
            reports=rows,
            workspace_version="v1",
        )

    failure = {
        "report_id": "full",
        "tool": "pytest",
        "command": "pytest -q",
        "status": "failed",
        "workspace_version": "v1",
    }
    partial = {
        "report_id": "focused",
        "tool": "pytest",
        "command": "pytest tests/test_one.py",
        "status": "passed",
        "workspace_version": "v1",
    }
    generic = {
        "report_id": "generic",
        "tool": "shell",
        "command": "echo ok",
        "status": "passed",
        "workspace_version": "v1",
    }
    assert claim([failure, partial])["state"] == "false_positive"
    assert claim([partial])["state"] == "insufficient"
    assert claim([generic])["state"] == "insufficient"
    rerun = {**failure, "report_id": "rerun", "status": "passed"}
    assert claim([failure, rerun])["state"] == "confirmed"


def test_f4_header_only_and_self_review_are_not_evidence(tmp_path: Path) -> None:
    from xsgent.agent.session import SessionStore

    pb = _load_mod("paired_review_0034", "evals/paired_benchmark.py")
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    obs = pb._observe_strategy_from_session(session.id, sessions_dir=tmp_path)
    assert obs["telemetry_status"] == "unknown"
    session.record_telemetry("branch/spawned", {"branch_id": "b1", "role": "worker"})
    session.record_telemetry(
        "branch/reviewed",
        {
            "branch_id": "b1",
            "reviewer": "b1",
            "approve": True,
            "reran_checks": True,
            "invalid": False,
        },
    )
    obs = pb._observe_strategy_from_session(session.id, sessions_dir=tmp_path)
    assert obs["verifier_used"] is False


def test_f7_incomplete_tool_call_is_not_finalized() -> None:
    from xsgent.llm import LLMError, _ToolCallStreamAssembler

    assembler = _ToolCallStreamAssembler([{"function": {"name": "read_file"}}])
    assembler.feed(
        SimpleNamespace(
            index=0, id="a", function=SimpleNamespace(name="read_file", arguments='{"path":')
        )
    )
    with pytest.raises(LLMError):
        assembler.finalize()


def test_f9_goal_verify_mode_parser() -> None:
    from xsgent.agent.goal import split_goal_options

    assert split_goal_options("修复 --verify-mode check-then-llm --check 'pytest -q'") == (
        "修复",
        "pytest -q",
        "check-then-llm",
    )
    assert split_goal_options("修复 --check pytest --verify-mode value") == (
        "修复",
        "pytest --verify-mode value",
        None,
    )
    with pytest.raises(ValueError):
        split_goal_options("修复 --verify-mode check-then-llm")


async def test_f1_post_merge_intent_reconciles_exact_verified_tasks(tmp_path: Path) -> None:
    tp = _load_mod("xsgent_test_tp_0034", "tests/test_toolchain_parallel.py")
    repo, sha = tp._init_queue_repo(tmp_path)
    alpha = tp._commit_branch(repo, "task-alpha", {"alpha.py": "a=1\n"}, "alpha")
    queue = MergeQueue(repo)
    queue.enqueue(tp._phase2_contract("alpha", sha, write_scope=["alpha.py"]), alpha)
    await queue.process(tp._FakeAcceptanceRunner(fail_on_combined=False))
    record = queue.state.rounds[-1]
    queue.state.pending_delivery = {
        "operation_id": "after-git",
        "expected_old_head": sha,
        "combo_commit": record.combo_commit,
        "round": record.round,
        "tasks": ["alpha"],
        "candidate_commits": {"alpha": alpha},
        "applied_commits": {
            rc.task_id: rc.applied_commit for rc in record.candidates if rc.applied_commit
        },
        "merge_permission": True,
    }
    queue._save()
    assert record.combo_commit
    _git(repo, "merge", "--ff-only", record.combo_commit)
    recovered = MergeQueue(repo)
    assert recovered.state.pending_delivery is None
    assert recovered.state.candidates["alpha"].state == "delivered"
    assert recovered.state.deliveries[-1]["operation_id"] == "after-git"
    assert len(MergeQueue(repo).state.deliveries) == len(recovered.state.deliveries)
