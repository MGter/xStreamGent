"""C-E1-B (PR B) 回归测试：严格独立验证器门禁与 C++ 测试回执。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.branch.engine import (
    SIGNAL_INVALID,
    BranchControlError,
    BranchEngine,
    BranchSpec,
    BranchTurnResult,
)
from xsgent.agent.branch.review_facts import (
    ctest_output_ran_tests,
    is_independent_test_command,
)
from xsgent.agent.runtime_config import BranchReviewPolicy, BranchRuntimeBindings
from xsgent.config import (
    BRANCH_REQUIRE_VERIFIER_CHECKS_ENV,
    DEFAULT_BRANCH_REQUIRE_VERIFIER_CHECKS,
    load_settings,
)


def test_require_verifier_checks_defaults_false_and_parses_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert DEFAULT_BRANCH_REQUIRE_VERIFIER_CHECKS is False
    assert BranchReviewPolicy().require_verifier_checks is False

    monkeypatch.delenv(BRANCH_REQUIRE_VERIFIER_CHECKS_ENV[0], raising=False)
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XSGENT_API_KEY", "test-key")
    settings_default = load_settings(env={}, require_model=False)
    assert settings_default.branch_require_verifier_checks is False

    settings_enabled = load_settings(
        env={BRANCH_REQUIRE_VERIFIER_CHECKS_ENV[0]: "1"}, require_model=False
    )
    assert settings_enabled.branch_require_verifier_checks is True

    settings_disabled = load_settings(
        env={BRANCH_REQUIRE_VERIFIER_CHECKS_ENV[0]: "0"}, require_model=False
    )
    assert settings_disabled.branch_require_verifier_checks is False


def test_is_independent_test_command_cpp_and_shell_boundaries() -> None:
    # 合法的独立测试命令
    assert is_independent_test_command("ctest --test-dir build --output-on-failure") is True
    assert is_independent_test_command("ctest -R config_crlf --output-on-failure") is True
    assert is_independent_test_command("CTEST_OUTPUT_ON_FAILURE=1 ctest --test-dir build") is True
    assert is_independent_test_command("pytest -q tests/test_demo.py") is True
    assert is_independent_test_command("cargo test") is True
    assert is_independent_test_command("go test ./...") is True

    # 排除 configure / build / 查询 / dry-run / 复合 shell / 非测试命令
    rejected = [
        "",
        "   ",
        "cmake -S . -B build",
        "cmake --build build",
        "ctest -N",
        "ctest --test-dir build -N",
        "ctest --show-only",
        "ctest --show-only=json-v1",
        "ctest --help",
        "ctest -h",
        "ctest --version",
        "ctest -V",
        "ctest --print-labels",
        "pytest --collect-only",
        "pytest --co",
        "ctest --test-dir build && echo ok",
        "ctest --test-dir build ; true",
        "ctest --test-dir build || true",
        "ctest --test-dir build | cat",
        "ctest --test-dir build > out.txt",
        "ctest --test-dir build &",
        "ctest --test-dir $(pwd)/build",
        "ctest --test-dir `pwd`/build",
        "echo ctest --test-dir build",
        "true",
        "printf ctest",
    ]
    for cmd in rejected:
        assert is_independent_test_command(cmd) is False, f"应拒绝假测试命令: {cmd!r}"


def test_ctest_output_ran_tests_rejects_zero_tests_output() -> None:
    assert (
        ctest_output_ran_tests(
            "ctest --test-dir build --output-on-failure",
            "Test project /tmp/build\nNo tests were found!!!\n",
        )
        is False
    )
    assert (
        ctest_output_ran_tests(
            "ctest --test-dir build",
            "Total Tests: 0\n",
        )
        is False
    )
    assert (
        ctest_output_ran_tests(
            "ctest --test-dir build",
            "0 tests passed, 0 tests failed\n",
        )
        is False
    )
    assert (
        ctest_output_ran_tests(
            "ctest --test-dir build --output-on-failure",
            "1/3 Test #1: smoke .... Passed 0.01 sec\n"
            "100% tests passed, 0 tests failed out of 3\n",
        )
        is True
    )
    assert ctest_output_ran_tests(
        "ctest", " 1/ 1 Test # 1: smoke ................ Passed 0.01 sec\n"
        "100% tests passed, 0 tests failed out of 1\n",
    )
    assert not ctest_output_ran_tests(
        "ctest", "1/1 Test #1: Passed ....***Skipped 0.01 sec\n"
        "100% tests passed, 0 tests failed out of 1\n",
    )
    # Native CTest 4.5.1 emits this shorter success summary.
    assert ctest_output_ran_tests(
        "ctest", "1/1 Test #1: smoke ............................   Passed    0.00 sec\n"
        "100% tests passed out of 1\n",
    )
    assert ctest_output_ran_tests(
        "ctest", "1/1 Test #1: smoke ............................***Failed    0.00 sec\n"
        "0% tests passed, 1 tests failed out of 1\n",
    )
    assert not ctest_output_ran_tests("ctest", "100% tests passed out of 1")
    assert not ctest_output_ran_tests(
        "ctest", "1/1 Test #1: smoke ........***Not Run (Disabled)   0.00 sec\n"
        "100% tests passed out of 1\n",
    )
    assert not ctest_output_ran_tests(
        "ctest", "1/1 Test #1: smoke ........ Passed 0.00 sec\n"
        "100% tests passed out of 0\n",
    )
    assert not ctest_output_ran_tests(
        "ctest", "1/1 Test #1: smoke ........ Passed 0.00 sec\n"
        "50% tests passed out of 1\n",
    )
    assert ctest_output_ran_tests("pytest -q", "No tests were found") is True
    assert not ctest_output_ran_tests("ctest", "")
    assert not ctest_output_ran_tests("ctest", "Test project /tmp/build")
    assert not ctest_output_ran_tests("ctest.exe", "")
    assert not ctest_output_ran_tests(
        "ctest", "1/1 Test #1: smoke ....***Skipped\n"
        "100% tests passed, 0 tests failed out of 1\n",
    )


def _make_engine(
    tmp_path: Path, *, require_verifier_checks: bool
) -> tuple[BranchEngine, list[str]]:
    prompts: list[str] = []

    class _RecordingRunner:
        async def run(self, handle: Any, prompt: str, **kwargs: Any) -> Any:
            prompts.append(prompt)
            return None

    engine = BranchEngine(
        review_policy=BranchReviewPolicy(
            require_review_items=False,
            require_verifier_checks=require_verifier_checks,
        ),
        bindings=BranchRuntimeBindings(
            root=tmp_path,
            graph_path=tmp_path / "graph.jsonl",
            runner=_RecordingRunner(),  # type: ignore[arg-type]
        ),
    )
    return engine, prompts


def test_verifier_prompt_switches_only_when_require_verifier_checks_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run(strict: bool) -> str:
        engine, _prompts = _make_engine(
            tmp_path / ("strict" if strict else "default"),
            require_verifier_checks=strict,
        )
        captured: list[str] = []

        def _capture_launch(
            handle: Any,
            prompt: str,
            *,
            initial_messages: list[dict[str, Any]],
            is_first_turn: bool = False,
        ) -> Any:
            captured.append(prompt)
            return None

        monkeypatch.setattr(engine, "_launch_turn", _capture_launch)
        spec = BranchSpec(name="worker", description="修复解析器", prompt="实现修复", verify=True)
        handle = engine._register_handle(
            branch_id="worker",
            spec=spec,
            context_mode="clean",
            initial_state="running",
            slot_held=True,
        )
        await engine._enter_awaiting_review(
            handle,
            BranchTurnResult(status="completed", answer="已完成修复并运行 ctest 通过"),
        )
        assert captured, "verifier 应当被启动"
        return captured[-1]

    default_prompt = asyncio.run(_run(False))
    assert "不要重复执行目标分支摘要中已报告过的全量测试/检查" in default_prompt
    assert "require_verifier_checks=true" not in default_prompt

    strict_prompt = asyncio.run(_run(True))
    assert "不要重复执行目标分支摘要中已报告过的全量测试/检查" not in strict_prompt
    assert "require_verifier_checks=true" in strict_prompt
    assert "ctest" in strict_prompt


def test_strict_submit_review_enforces_deterministic_receipt_gate(tmp_path: Path) -> None:
    engine, _ = _make_engine(tmp_path, require_verifier_checks=True)
    spec = BranchSpec(name="worker", description="修复解析器", prompt="实现修复", verify=True)
    handle = engine._register_handle(
        branch_id="worker",
        spec=spec,
        context_mode="clean",
        initial_state="awaiting_review",
        slot_held=False,
    )
    rev = "abc123:dirty456"
    valid_pass = {
        "receipt_id": "shell-call-1",
        "status": "passed",
        "workspace_revision": rev,
        "source": "runtime_verification_report",
    }
    valid_fail = {
        "receipt_id": "shell-call-0",
        "status": "failed",
        "workspace_revision": rev,
        "source": "runtime_verification_report",
    }

    # 1. reran_checks != True -> 拒绝
    with pytest.raises(BranchControlError) as exc_info:
        engine.submit_review(
            "worker",
            approve=True,
            feedback="ok",
            reran_checks=False,
            check_receipts=[valid_pass],
            review_workspace_revision=rev,
        )
    assert exc_info.value.code == SIGNAL_INVALID

    # 2. 无回执 -> 拒绝
    with pytest.raises(BranchControlError) as exc_info:
        engine.submit_review(
            "worker",
            approve=True,
            feedback="ok",
            reran_checks=True,
            check_receipts=[],
            review_workspace_revision=rev,
        )
    assert exc_info.value.code == SIGNAL_INVALID

    # 3. 回执 revision 不匹配 -> 拒绝
    with pytest.raises(BranchControlError) as exc_info:
        engine.submit_review(
            "worker",
            approve=True,
            feedback="ok",
            reran_checks=True,
            check_receipts=[{**valid_pass, "workspace_revision": "stale:rev"}],
            review_workspace_revision=rev,
        )
    assert exc_info.value.code == SIGNAL_INVALID

    # 4. 存在未解决的失败回执 -> 拒绝
    with pytest.raises(BranchControlError) as exc_info:
        engine.submit_review(
            "worker",
            approve=True,
            feedback="ok",
            reran_checks=True,
            check_receipts=[valid_fail, valid_pass],
            review_workspace_revision=rev,
        )
    assert exc_info.value.code == SIGNAL_INVALID

    # 5. 跨 worktree 不允许签发通过回执 -> 拒绝
    handle.worktree_id = "wt-1"
    with pytest.raises(BranchControlError) as exc_info:
        engine.submit_review(
            "worker",
            approve=True,
            feedback="ok",
            reran_checks=True,
            check_receipts=[valid_pass],
            review_workspace_revision=rev,
        )
    assert exc_info.value.code == SIGNAL_INVALID
    handle.worktree_id = None

    # 6. approve=False 允许在无通过回执时退回
    rejected = engine.submit_review(
        "worker",
        approve=False,
        feedback="测试失败，需要修复",
        reason_class="test_gap",
        reran_checks=True,
        check_receipts=[valid_fail],
        review_workspace_revision=rev,
    )
    assert rejected["approve"] is False

    # 7. 全部条件满足 -> 通过
    approved = engine.submit_review(
        "worker",
        approve=True,
        feedback="独立运行 ctest 通过",
        reran_checks=True,
        check_receipts=[valid_pass],
        review_workspace_revision=rev,
    )
    assert approved["approve"] is True


def test_default_production_submit_review_still_allows_diff_first_approval(tmp_path: Path) -> None:
    engine, _ = _make_engine(tmp_path, require_verifier_checks=False)
    spec = BranchSpec(name="worker", description="修复解析器", prompt="实现修复", verify=True)
    engine._register_handle(
        branch_id="worker",
        spec=spec,
        context_mode="clean",
        initial_state="awaiting_review",
        slot_held=False,
    )
    res = engine.submit_review(
        "worker",
        approve=True,
        feedback="diff 核查通过",
        reran_checks=False,
        check_receipts=[],
        review_workspace_revision=None,
    )
    assert res["approve"] is True


def test_experiment_fingerprint_records_strict_verifier_strategies() -> None:
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from evals import paired_benchmark as pb
    from evals import run as eval_run

    ROOT = root
    task = eval_run.load_task(ROOT / "evals" / "tasks" / "cpp-config-crlf")
    fp = pb.build_experiment_fingerprint(
        [task],
        model="synthetic-model",
        reasoning_effort="high",
        permission_mode="workspace-write",
        repeat=1,
        harness_command="python3 -m xsgent",
    )
    assert fp["require_verifier_checks_strategies"] == ["swarm_verified"]


@pytest.mark.asyncio
async def test_strict_final_settlement_rejects_revision_changed_after_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from xsgent.agent.branch import review_facts

    engine, _ = _make_engine(tmp_path, require_verifier_checks=True)
    engine.max_review_rounds = 1
    worker = engine._register_handle(
        branch_id="worker", spec=BranchSpec(name="worker", description="work", prompt="work"),
        context_mode="clean", initial_state="awaiting_review", slot_held=False,
    )
    verifier = engine._register_handle(
        branch_id="v1", spec=BranchSpec(name="v1", description="verify", prompt="verify",
                                       role="verifier"),
        context_mode="clean", initial_state="running", slot_held=False, reviewer_of="worker",
    )
    worker.verifier_branch_id = "v1"
    engine.submit_review(
        "worker", reviewer="v1", approve=True, reran_checks=True,
        review_workspace_revision="head:before",
        check_receipts=[{
            "receipt_id": "shell-1", "status": "passed",
            "workspace_revision": "head:before", "source": "runtime_verification_report",
        }],
    )
    monkeypatch.setattr(review_facts, "verification_revision", lambda _root: "head:after")
    await engine._handle_verifier_turn_done(
        verifier, BranchTurnResult(status="completed", answer="review submitted"),
    )
    assert worker.snapshot.state == "blocked"
    assert worker.snapshot.last_review_approved is False
