"""工具链阶段 4「按数据扩展」第二部分测试：变异/性质测试、推测执行、记录回放、rerere 与度量。

全部在 ``tmp_path`` 临时目录/临时 git 仓库中完成，使用固定输入、固定 seed、注入 fake 执行器/
transport/谓词与完整 git 命令序列，不依赖网络或真实等待。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from xsgent.agent.toolchain import rerere as rerere_module
from xsgent.agent.toolchain.analysis_tools import (
    GitRerereReuseArgs,
    MetricsReportArgs,
    RecordReplayArgs,
    register_analysis_tools,
)
from xsgent.agent.toolchain.metrics import (
    AttemptSample,
    DuplicateWorkRecord,
    MaintenanceInput,
    build_metrics_report,
    compute_metrics_report,
    percentile,
)
from xsgent.agent.toolchain.mutation import (
    CommandPropertyTester,
    MutationError,
    MutationRequest,
    MutationTester,
    PropertyRequest,
    PropertyTester,
    boundary_inputs,
    generate_mutants,
)
from xsgent.agent.toolchain.record_replay import (
    FaultSpec,
    RecordedRequest,
    Recorder,
    Recording,
    RecordingError,
    Replayer,
    ServiceResponse,
)
from xsgent.agent.toolchain.rerere import RerereError, RerereManager
from xsgent.agent.toolchain.speculate import (
    HypothesisOutcome,
    HypothesisSpec,
    SpeculationRequest,
    SpeculationRunner,
)
from xsgent.agent.tools import ToolContext, ToolRegistry, build_default_registry


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """在临时仓库执行 git 命令。"""
    return subprocess.run(
        ["git", *args], cwd=repo, check=check, capture_output=True, text=True
    )


def _init_repo(tmp_path: Path) -> Path:
    """构造空的临时 git 仓库。"""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "test@localhost")
    return repo


def _write_commit(repo: Path, files: dict[str, str], message: str) -> str:
    """写入文件并提交，返回提交哈希。"""
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------------------
# 变异测试
# ---------------------------------------------------------------------------


_CALC_SOURCE = """def is_adult(age: int) -> bool:
    if age >= 18:
        return True
    return False
"""

_CALC_TEST = """import calc

assert calc.is_adult(20) is True
assert calc.is_adult(10) is False
print("OK")
"""


def test_generate_mutants_is_deterministic_and_bounded() -> None:
    """确定性 AST 变异：同源码同结果、类别筛选与 max_mutants 截断生效。"""
    first = generate_mutants(_CALC_SOURCE, max_mutants=64)
    second = generate_mutants(_CALC_SOURCE, max_mutants=64)
    assert [item.mutant_id for item in first] == [item.mutant_id for item in second]
    assert {item.kind for item in first} == {"comparison", "condition", "constant"}
    assert any(
        item.kind == "comparison" and item.original == ">=" and item.mutated == ">"
        for item in first
    )
    assert all(item.source and item.source != _CALC_SOURCE for item in first)

    only_cmp = generate_mutants(_CALC_SOURCE, kinds=["comparison"])
    assert only_cmp and all(item.kind == "comparison" for item in only_cmp)
    truncated = generate_mutants(_CALC_SOURCE, max_mutants=1)
    assert len(truncated) == 1
    assert truncated[0].mutant_id == first[0].mutant_id

    with pytest.raises(MutationError) as invalid:
        generate_mutants("def broken(:\n")
    assert invalid.value.code == "MUTATION_PARSE_FAILED"


async def test_mutation_tester_runs_in_isolated_copy_and_reports_survivors(
    tmp_path: Path,
) -> None:
    """隔离副本中运行测试：测试未覆盖边界导致比较与常量变异存活，条件取反被杀死。"""
    (tmp_path / "calc.py").write_text(_CALC_SOURCE, encoding="utf-8")
    (tmp_path / "check_calc.py").write_text(_CALC_TEST, encoding="utf-8")
    original_before = (tmp_path / "calc.py").read_bytes()

    tester = MutationTester(tmp_path)
    report = await tester.run(
        MutationRequest(
            target_file="calc.py",
            argv=[sys.executable, "check_calc.py"],
            timeout_seconds=10.0,
        )
    )

    assert report.status == "completed"
    assert report.total_mutants >= 4
    assert report.killed >= 1
    assert report.survived >= 1
    assert report.errors == 0
    survivor = next(
        item
        for item in report.survivors
        if item.kind == "comparison" and item.line == 2 and item.original == ">="
    )
    assert survivor.mutated == ">"
    assert survivor.column >= 0
    assert any(item.kind == "condition" and item.status == "killed" for item in report.mutants)
    assert "等价变异" in report.note and "断言" in report.note
    assert report.workspace_unchanged is True
    assert (tmp_path / "calc.py").read_bytes() == original_before
    mutation_root = tmp_path / ".xsgent" / "analysis"
    assert not mutation_root.exists() or not any(mutation_root.glob("mutation-*"))
    payload = report.model_dump(mode="json")
    assert "source" not in json.dumps(payload)  # 不泄漏完整源码字段


async def test_mutation_tester_reports_missing_target_and_bad_parse(tmp_path: Path) -> None:
    """目标缺失/无法解析返回结构化错误码，不抛异常击穿模型循环。"""
    tester = MutationTester(tmp_path)
    with pytest.raises(MutationError) as missing:
        await tester.run(
            MutationRequest(target_file="nope.py", argv=[sys.executable, "x.py"])
        )
    assert missing.value.code == "MUTATION_TARGET_NOT_FOUND"

    (tmp_path / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    with pytest.raises(MutationError) as parse_error:
        await tester.run(
            MutationRequest(target_file="broken.py", argv=[sys.executable, "x.py"])
        )
    assert parse_error.value.code == "MUTATION_PARSE_FAILED"


# ---------------------------------------------------------------------------
# 基于性质的测试
# ---------------------------------------------------------------------------


def test_boundary_inputs_are_deterministic_and_cover_edges() -> None:
    """边界输入生成器包含极小极大/空值等边界，固定 seed 结果完全一致。"""
    numeric = boundary_inputs("numeric")
    assert {0, 1, -1, 2**31 - 1, -(2**31)} <= set(numeric)
    strings = boundary_inputs("string")
    assert "" in strings and " " in strings and any(len(item) >= 1000 for item in strings)
    assert [] in boundary_inputs("collection")
    assert 0 in boundary_inputs("time")

    extra_a = boundary_inputs("numeric", seed=42, extra=5)
    extra_b = boundary_inputs("numeric", seed=42, extra=5)
    assert extra_a == extra_b
    assert len(extra_a) == len(numeric) + 5


async def test_property_tester_saves_counterexample_with_evidence(tmp_path: Path) -> None:
    """注入谓词失败时保存反例（输入+输出+证据引用），通过时无失败。"""
    tester = PropertyTester(root=tmp_path, max_cases=50)

    def invoke(value: int) -> int:
        return value * 2

    failed = await tester.check(
        "positive",
        [0, 1, -1],
        invoke,
        lambda value, out: out > 0,
    )
    assert failed.status == "failed"
    assert failed.counterexample is not None
    assert failed.counterexample.input == 0
    assert failed.counterexample.output_excerpt == "0"
    assert failed.counterexample.evidence_ref is not None
    evidence_path = tmp_path / failed.counterexample.evidence_ref
    assert evidence_path.is_file()
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["input"] == 0
    assert evidence["property"] == "positive"

    passed = await tester.check(
        "double",
        [0, 1, -1, 100],
        invoke,
        lambda value, out: out == value * 2,
    )
    assert passed.status == "passed"
    assert passed.counterexample is None
    assert passed.inputs_checked == 4

    def broken(value: Any) -> int:
        raise RuntimeError("boom")

    errored = await tester.check("no_raise", [1], broken, lambda _v, _o: True)
    assert errored.status == "error"
    assert errored.counterexample is not None
    assert "执行入口异常" in errored.counterexample.output_excerpt


async def test_command_property_tester_exit_zero_and_idempotent(tmp_path: Path) -> None:
    """命令模式：边界生成 + exit_zero 捕获反例；幂等性质区分稳定与不稳定脚本。"""
    flaky = tmp_path / "maybe_fail.py"
    flaky.write_text(
        "import sys\narg = sys.argv[1]\nprint('got:' + arg)\n"
        "if arg == '0':\n    sys.exit(3)\n",
        encoding="utf-8",
    )
    tester = CommandPropertyTester(tmp_path)
    report = await tester.run(
        PropertyRequest(
            property="exit_zero",
            generator="numeric",
            seed=1,
            argv=[sys.executable, str(flaky), "{input}"],
            timeout_seconds=10.0,
        ),
        context=ToolContext(root=tmp_path, confine=False),
    )
    assert report.status == "failed"
    assert report.counterexample is not None
    assert report.counterexample.input == 0
    assert report.counterexample.evidence_ref is not None
    assert "exit_code" in report.counterexample.output_excerpt

    stable = tmp_path / "stable.py"
    stable.write_text("import sys\nprint('value=' + sys.argv[1])\n", encoding="utf-8")
    ok_report = await tester.run(
        PropertyRequest(
            property="idempotent",
            inputs=["", "a", "0"],
            argv=[sys.executable, str(stable), "{input}"],
            timeout_seconds=10.0,
        ),
        context=ToolContext(root=tmp_path, confine=False),
    )
    assert ok_report.status == "passed"

    counter_state = tmp_path / "counter.py"
    counter_state.write_text(
        "import pathlib, sys\np = pathlib.Path(sys.argv[1] + '.count')\n"
        "n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\nprint('run=' + str(n))\n",
        encoding="utf-8",
    )
    nondeterministic = await tester.run(
        PropertyRequest(
            property="idempotent",
            inputs=["case"],
            argv=[sys.executable, str(counter_state), "{input}"],
            timeout_seconds=10.0,
        ),
        context=ToolContext(root=tmp_path, confine=False),
    )
    assert nondeterministic.status == "failed"
    assert nondeterministic.counterexample is not None

    contains = await tester.run(
        PropertyRequest(
            property="output_contains",
            pattern="value=",
            inputs=["abc"],
            argv=[sys.executable, str(stable), "{input}"],
            timeout_seconds=10.0,
        ),
        context=ToolContext(root=tmp_path, confine=False),
    )
    assert contains.status == "passed"


# ---------------------------------------------------------------------------
# 推测执行
# ---------------------------------------------------------------------------


def _make_spec_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = _init_repo(tmp_path)
    base = _write_commit(repo, {"app.py": "VALUE = 1\n"}, "base")
    return repo, base


async def test_speculation_parallel_isolated_same_base_and_distinguished(tmp_path: Path) -> None:
    """并行隔离：各假设在独立 worktree 同一 base_commit 上运行，按统一验收区分唯一胜出。"""
    repo, base = _make_spec_repo(tmp_path)
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    worktrees: list[Path] = []
    max_active = 0
    active = 0

    async def executor(spec: HypothesisSpec, worktree: Path) -> HypothesisOutcome:
        nonlocal max_active, active
        active += 1
        max_active = max(max_active, active)
        worktrees.append(worktree)
        assert worktree.is_dir()
        head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        assert head == base
        await asyncio.sleep(0.05)
        active -= 1
        passed = spec.hypothesis_id == "H1"
        return HypothesisOutcome(
            passed=passed,
            evidence=f"{spec.hypothesis_id} evidence at {worktree.name}",
            steps=1,
            tokens=10,
        )

    runner = SpeculationRunner(repo, executor=executor)
    report = await runner.run(
        SpeculationRequest(
            base_commit=base,
            hypotheses=[
                HypothesisSpec(hypothesis_id="H1", description="启动失败假设"),
                HypothesisSpec(hypothesis_id="H2", description="输入解析假设"),
            ],
            acceptance=["C2", "C3"],
            max_concurrency=2,
            max_steps=4,
            max_tokens=100,
            max_time_seconds=30.0,
        )
    )

    assert report.base_commit == base
    assert report.status == "distinguished"
    assert report.discriminable is True
    assert report.winner_id == "H1"
    assert len(worktrees) == 2 and len(set(worktrees)) == 2
    assert max_active == 2
    assert report.budget.peak_concurrency == 2
    assert report.budget.steps_used == 2
    assert report.budget.tokens_used == 20
    assert report.budget.hypotheses_executed == 2
    results = {item.hypothesis_id: item for item in report.results}
    assert results["H1"].passed is True and results["H2"].passed is False
    assert "未合并或修改共享主线" in report.note
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(repo, "status", "--porcelain").stdout == ""
    worktree_root = repo / ".xsgent" / "analysis" / "worktrees"
    assert not worktree_root.exists() or not any(worktree_root.iterdir())


async def test_speculation_budget_limits_and_acceptance_mismatch(tmp_path: Path) -> None:
    """预算上限：步数/token 耗尽的假设明确 budget_exhausted；验收指纹不一致被拒收。"""
    repo, base = _make_spec_repo(tmp_path)
    executed: list[str] = []

    def executor(spec: HypothesisSpec, _worktree: Path) -> HypothesisOutcome:
        executed.append(spec.hypothesis_id)
        return HypothesisOutcome(passed=True, evidence="ok", steps=1, tokens=10)

    spec_request = SpeculationRequest(
        base_commit=base,
        hypotheses=[
            HypothesisSpec(hypothesis_id="H1", estimated_steps=1, estimated_tokens=10),
            HypothesisSpec(hypothesis_id="H2", estimated_steps=1, estimated_tokens=10),
            HypothesisSpec(hypothesis_id="H3", estimated_steps=1, estimated_tokens=10),
        ],
        acceptance=["C1"],
        max_concurrency=1,
        max_steps=2,
        max_tokens=100,
        max_time_seconds=30.0,
    )
    report = await SpeculationRunner(repo, executor=executor).run(spec_request)
    statuses = {item.hypothesis_id: item.status for item in report.results}
    assert sum(1 for value in statuses.values() if value == "budget_exhausted") == 1
    assert report.budget.hypotheses_skipped == 1
    assert report.budget.steps_used == 2
    assert report.status == "inconclusive"
    assert report.discriminable is False
    assert len(executed) == 2

    token_request = SpeculationRequest(
        base_commit=base,
        hypotheses=[
            HypothesisSpec(hypothesis_id="H1", estimated_steps=1, estimated_tokens=10),
            HypothesisSpec(hypothesis_id="H2", estimated_steps=1, estimated_tokens=10),
        ],
        acceptance=["C1"],
        max_concurrency=1,
        max_steps=10,
        max_tokens=15,
        max_time_seconds=30.0,
    )
    token_report = await SpeculationRunner(repo, executor=executor).run(token_request)
    assert token_report.budget.tokens_used == 10
    assert token_report.budget.hypotheses_skipped == 1
    assert any(item.status == "budget_exhausted" for item in token_report.results)

    def mismatch_executor(_spec: HypothesisSpec, _worktree: Path) -> HypothesisOutcome:
        return HypothesisOutcome(
            passed=True, evidence="wrong acceptance", acceptance_fingerprint="deadbeef"
        )

    mismatch_request = SpeculationRequest(
        base_commit=base,
        hypotheses=[HypothesisSpec(hypothesis_id="H1")],
        acceptance=["C1"],
    )
    mismatch = await SpeculationRunner(repo, executor=mismatch_executor).run(mismatch_request)
    assert mismatch.results[0].status == "error"
    assert mismatch.results[0].error == "SPECULATE_ACCEPTANCE_MISMATCH"
    assert mismatch.results[0].passed is None
    assert mismatch.status == "inconclusive"


async def test_speculation_tied_all_failed_and_timeout(tmp_path: Path) -> None:
    """无法区分时明确结论：全部通过=并列、全部失败、超时=不确定，绝不伪造胜者。"""
    repo, base = _make_spec_repo(tmp_path)

    def all_fail(_spec: HypothesisSpec, _worktree: Path) -> HypothesisOutcome:
        return HypothesisOutcome(passed=False, evidence="fail")

    from xsgent.agent.toolchain.fork import acceptance_fingerprint

    fp = acceptance_fingerprint(["C1"])

    def same_accept_pass(_spec: HypothesisSpec, _worktree: Path) -> HypothesisOutcome:
        return HypothesisOutcome(passed=True, evidence="pass", acceptance_fingerprint=fp)

    request = SpeculationRequest(
        base_commit=base,
        hypotheses=[HypothesisSpec(hypothesis_id="H1"), HypothesisSpec(hypothesis_id="H2")],
        acceptance=["C1"],
        max_concurrency=2,
    )
    tied = await SpeculationRunner(repo, executor=same_accept_pass).run(request)
    assert tied.status == "tied"
    assert tied.discriminable is False
    assert tied.winner_id is None
    assert "无法唯一区分" in tied.note

    failed = await SpeculationRunner(repo, executor=all_fail).run(request)
    assert failed.status == "all_failed"
    assert failed.winner_id is None

    async def slow(_spec: HypothesisSpec, _worktree: Path) -> HypothesisOutcome:
        await asyncio.sleep(0.2)
        return HypothesisOutcome(passed=True, evidence="late")

    timeout_request = SpeculationRequest(
        base_commit=base,
        hypotheses=[HypothesisSpec(hypothesis_id="H1")],
        acceptance=["C1"],
        max_time_seconds=0.02,
        timeout_seconds=0.02,
    )
    timed_out = await SpeculationRunner(repo, executor=slow).run(timeout_request)
    assert timed_out.results[0].status == "timeout"
    assert timed_out.status == "inconclusive"
    assert timed_out.discriminable is False

    non_git = tmp_path / "not-a-repo"
    non_git.mkdir()
    with pytest.raises(Exception) as excinfo:
        await SpeculationRunner(non_git, executor=all_fail).run(
            SpeculationRequest(
                base_commit=base,
                hypotheses=[HypothesisSpec(hypothesis_id="H1")],
                acceptance=["C1"],
            )
        )
    assert getattr(excinfo.value, "code", "") == "SPECULATE_NOT_GIT_REPO"


async def test_speculation_default_executor_runs_commands_in_worktrees(tmp_path: Path) -> None:
    """默认执行器在隔离 worktree 中运行假设命令：退出码 0 通过、非零失败。"""
    repo, base = _make_spec_repo(tmp_path)
    report = await SpeculationRunner(repo).run(
        SpeculationRequest(
            base_commit=base,
            hypotheses=[
                HypothesisSpec(
                    hypothesis_id="H1",
                    argv=[sys.executable, "-c", "import sys; sys.exit(0)"],
                ),
                HypothesisSpec(
                    hypothesis_id="H2",
                    argv=[sys.executable, "-c", "import sys; print('bad'); sys.exit(2)"],
                ),
            ],
            acceptance=["C1"],
            max_concurrency=2,
            timeout_seconds=10.0,
        )
    )
    assert report.status == "distinguished"
    assert report.winner_id == "H1"
    results = {item.hypothesis_id: item for item in report.results}
    assert results["H2"].passed is False
    assert "exit_code=2" in results["H2"].evidence


# ---------------------------------------------------------------------------
# 记录与回放
# ---------------------------------------------------------------------------


_SECRET = "supersecret-token-123456"
_AWS_KEY = "AKIAABCDEFGHIJKLMNOP"


def _demo_requests() -> list[RecordedRequest]:
    return [
        RecordedRequest(
            method="POST",
            url=f"https://user:pw@example.test/orders?token={_SECRET}",
            headers={
                "Authorization": f"Bearer {_SECRET}",
                "Cookie": "session=abc123",
                "X-Custom": "visible",
            },
            body=f"password={_SECRET}&amount=10",
        ),
        RecordedRequest(method="GET", url="https://example.test/orders/1"),
        RecordedRequest(method="GET", url="https://example.test/orders/2"),
        RecordedRequest(method="GET", url="https://example.test/orders/3"),
    ]


def _demo_responses() -> list[ServiceResponse]:
    return [
        ServiceResponse(
            status_code=201,
            headers={"Set-Cookie": "sid=xyz", "Content-Type": "application/json"},
            body=f'{{"ok": true, "token": "{_SECRET}", "key": "{_AWS_KEY}"}}',
        ),
        ServiceResponse(status_code=200, body='{"id": 1}'),
        ServiceResponse(status_code=200, body='{"id": 2}'),
        ServiceResponse(status_code=200, body='{"id": 3}'),
    ]


async def test_record_redacts_secrets_and_replay_matches(tmp_path: Path) -> None:
    """录制脱敏（header/body/url/环境）后保存；按原请求回放响应一致，不泄露真实凭据。"""
    responses = _demo_responses()

    def transport(request: RecordedRequest) -> ServiceResponse:
        return responses[_demo_requests().index(request)]

    recorder = Recorder(
        environment={
            "service_version": "1.2.3",
            "api_token": _SECRET,
            "note": f"Authorization: Bearer {_SECRET}",
        },
        recording_id="rec-demo",
    )
    recording = await recorder.record(_demo_requests(), transport)
    path = tmp_path / "recording.json"
    recording.save(path)
    saved_text = path.read_text(encoding="utf-8")
    assert _SECRET not in saved_text
    assert _AWS_KEY not in saved_text
    assert "sid=xyz" not in saved_text

    first = recording.exchanges[0]
    assert first.request_preview["headers"]["Authorization"] == "***"
    assert first.request_preview["headers"]["Cookie"] == "***"
    assert first.request_preview["headers"]["X-Custom"] == "visible"
    assert "***" in first.request_preview["url"]
    assert first.response.headers["Set-Cookie"] == "***"
    assert "***" in first.response.body
    assert recording.environment["api_token"] == "***"
    assert _SECRET not in recording.environment["note"]

    loaded = Recording.load(path)
    replay_report = await Replayer(loaded).replay()
    assert [item.status_code for item in replay_report.exchanges] == [201, 200, 200, 200]
    assert replay_report.exchanges[0].body == first.response.body
    assert replay_report.exchanges[0].matches_recorded is True
    assert any("模型" in note for note in replay_report.notes)

    # 指纹只基于脱敏内容：仅更换凭据不应改变指纹
    other_token = RecordedRequest(
        method="POST",
        url=f"https://user:pw@example.test/orders?token={_SECRET}",
        headers={
            "Authorization": "Bearer another-secret-token",
            "Cookie": "session=abc123",
            "X-Custom": "visible",
        },
        body=f"password={_SECRET}&amount=10",
    )
    assert other_token.fingerprint() == _demo_requests()[0].fingerprint()


async def test_replay_faults_trigger_in_order_and_errors_on_mismatch(tmp_path: Path) -> None:
    """故障序列按序触发（timeout/5xx/断连/乱序）；请求指纹或序列长度不匹配明确报错。"""
    recording = Recorder().build(_demo_requests(), _demo_responses())
    requests = _demo_requests()
    replay = await Replayer(recording).replay(
        requests,
        faults=[
            "timeout",
            FaultSpec(kind="server_error", status_code=502),
            "disconnect",
            "out_of_order",
        ],
    )
    exchanges = replay.exchanges
    assert replay.faults_applied == ["timeout", "server_error", "disconnect", "out_of_order"]
    assert exchanges[0].timed_out is True and exchanges[0].status_code is None
    assert exchanges[1].status_code == 502 and exchanges[1].simulated is True
    assert exchanges[2].disconnected is True and exchanges[2].status_code is None
    assert exchanges[3].out_of_order is True
    assert exchanges[3].response_source_index == 0
    assert exchanges[3].body == recording.exchanges[0].response.body
    assert all(item.matches_recorded is False for item in exchanges)

    altered = list(requests)
    altered[1] = RecordedRequest(method="GET", url="https://example.test/orders/999")
    with pytest.raises(RecordingError) as mismatch:
        await Replayer(recording).replay(altered)
    assert mismatch.value.code == "RECORD_REPLAY_FINGERPRINT_MISMATCH"
    assert mismatch.value.data["index"] == 1

    with pytest.raises(RecordingError) as sequence:
        await Replayer(recording).replay(requests[:2])
    assert sequence.value.code == "RECORD_REPLAY_SEQUENCE_MISMATCH"


async def test_replay_reports_environment_and_live_differences(tmp_path: Path) -> None:
    """回放输出环境差异与实时响应差异提示，差异含义留给模型判断。"""
    recording = Recorder(environment={"service_version": "1.2.3", "region": "cn"}).build(
        _demo_requests()[:1], _demo_responses()[:1]
    )

    def live_transport(_request: RecordedRequest) -> ServiceResponse:
        return ServiceResponse(status_code=500, body='{"error": "changed"}')

    report = await Replayer(recording).replay(
        environment={"service_version": "1.2.4", "region": "cn", "extra": "x"},
        live_transport=live_transport,
    )
    assert report.environment_matches is False
    assert {item.key for item in report.environment_diff} == {"service_version", "extra"}
    assert report.live_differences == 1
    assert report.exchanges[0].live_status_code == 500
    assert any("实时" in note or "差异" in note for note in report.notes)
    assert "请由模型" in " ".join(report.notes)


# ---------------------------------------------------------------------------
# Git rerere
# ---------------------------------------------------------------------------


def _make_rerere_repo(tmp_path: Path) -> Path:
    repo = _init_repo(tmp_path)
    _write_commit(repo, {"f.txt": "a\nbase\n"}, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_commit(repo, {"f.txt": "a\nfeature\n"}, "feature")
    _git(repo, "checkout", "-q", "master")
    _write_commit(repo, {"f.txt": "a\nmaster\n"}, "master")
    return repo


def test_rerere_records_resolution_and_reuses_in_isolated_worktree(tmp_path: Path) -> None:
    """启用 rerere 记录冲突解决方式；在隔离 worktree 重现冲突时复用并提示需模型确认语义。"""
    repo = _make_rerere_repo(tmp_path)
    manager = RerereManager(repo)
    enabled = manager.enable()
    assert enabled["enabled"] is True
    assert enabled["cache_entries"] == 0

    conflict = _git(repo, "merge", "feature", check=False)
    assert conflict.returncode != 0
    assert manager.conflicted_paths() == ["f.txt"]
    recorded = manager.resolve_with_strategy("theirs")
    assert recorded.recorded is True
    assert recorded.paths == ["f.txt"]
    assert recorded.cache_entries_after == recorded.cache_entries_before + 1
    assert any(entry for entry in manager.cache_entries())

    _git(repo, "merge", "--abort")
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    reuse = manager.reuse_merge("master", "feature")
    assert reuse.status == "reused"
    assert reuse.conflicted_paths == ["f.txt"]
    assert reuse.reused_paths == ["f.txt"]
    assert reuse.unresolved_paths == []
    assert reuse.resolutions and "feature" in reuse.resolutions[0].content_preview
    assert reuse.cache_entries >= 1
    assert "当前语义" in reuse.note and "确认" in reuse.note
    assert "rerere_status" in reuse.evidence and "rerere_diff" in reuse.evidence
    # 不污染主工作区，临时 worktree 已回收
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(repo, "status", "--porcelain").stdout == ""
    worktree_root = repo / ".xsgent" / "analysis" / "rerere" / "worktrees"
    assert not worktree_root.exists() or not any(worktree_root.iterdir())


def test_rerere_conflict_without_cache_and_errors_are_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无缓存时明确 conflict_unresolved；非仓库/不支持/坏引用/状态异常明确报错，不静默成功。"""
    repo = _make_rerere_repo(tmp_path)
    manager = RerereManager(repo)
    manager.enable()
    reuse = manager.reuse_merge("master", "feature")
    assert reuse.status == "conflict_unresolved"
    assert reuse.reused_paths == []
    assert reuse.unresolved_paths == ["f.txt"]
    assert "仍需模型/用户解决" in reuse.note

    non_repo = tmp_path / "plain"
    non_repo.mkdir()
    with pytest.raises(RerereError) as not_git:
        RerereManager(non_repo).support_probe()
    assert not_git.value.code == "RERERE_NOT_GIT_REPO"

    with pytest.raises(RerereError) as bad_rev:
        manager.reuse_merge("master", "no-such-branch")
    assert bad_rev.value.code == "RERERE_BAD_REVISION"

    with pytest.raises(RerereError) as empty:
        manager.record_resolved({})
    assert empty.value.code == "RERERE_INVALID"

    original_run_git = rerere_module._run_git

    def fake_run_git(cwd: Path, *args: str) -> rerere_module.GitResult:
        if args[:2] == ("rerere", "status"):
            return rerere_module.GitResult(1, "", "git: 'rerere' is not a git command")
        return original_run_git(cwd, *args)

    monkeypatch.setattr(rerere_module, "_run_git", fake_run_git)
    with pytest.raises(RerereError) as unsupported:
        manager.support_probe()
    assert unsupported.value.code == "RERERE_UNSUPPORTED"


# ---------------------------------------------------------------------------
# 度量
# ---------------------------------------------------------------------------


def _metric_samples() -> list[AttemptSample]:
    return [
        AttemptSample(
            task_id="c-1",
            group="control",
            system_passed=True,
            acceptance_passed=False,
            duration_seconds=10.0,
            tokens=100,
            cost=1.0,
            duplicate_work=DuplicateWorkRecord(
                evidence_rereads=1, env_probes=2, duplicate_check_runs=3
            ),
            parse_failed=True,
            raw_command_fallback=True,
        ),
        AttemptSample(
            task_id="c-2",
            group="control",
            system_passed=True,
            acceptance_passed=True,
            duration_seconds=20.0,
            tokens=100,
            cost=1.0,
            duplicate_work=DuplicateWorkRecord(env_probes=1),
        ),
        AttemptSample(
            task_id="c-3",
            group="control",
            system_passed=False,
            acceptance_passed=False,
            duration_seconds=30.0,
            timed_out=True,
            tokens=100,
            cost=1.0,
        ),
        AttemptSample(
            task_id="c-4",
            group="control",
            system_passed=True,
            acceptance_passed=True,
            duration_seconds=40.0,
            tokens=100,
            cost=1.0,
            duplicate_work=DuplicateWorkRecord(duplicate_check_runs=2),
        ),
        AttemptSample(
            task_id="a-1",
            group="adapted",
            system_passed=True,
            acceptance_passed=True,
            duration_seconds=10.0,
            tokens=50,
            cost=0.5,
            duplicate_work=DuplicateWorkRecord(evidence_rereads=1),
        ),
        AttemptSample(
            task_id="a-2",
            group="adapted",
            system_passed=False,
            acceptance_passed=True,
            duration_seconds=20.0,
            tokens=50,
            cost=0.5,
        ),
        AttemptSample(
            task_id="k-1",
            group="collaborative",
            system_passed=True,
            acceptance_passed=False,
            duration_seconds=15.0,
            tokens=50,
            cost=1.0,
        ),
        AttemptSample(
            task_id="k-2",
            group="collaborative",
            system_passed=False,
            acceptance_passed=False,
            duration_seconds=25.0,
            timed_out=True,
            tokens=50,
            cost=1.0,
        ),
    ]


def test_metrics_fixed_samples_exact_values_and_hints() -> None:
    """固定样本断言错误放行、单位成功成本、中位数/p90、超时率、重复工作与维护成本。"""
    report = build_metrics_report(
        _metric_samples(),
        maintenance=[
            MaintenanceInput(group="control", adapter_fix_hours=4.0),
            MaintenanceInput(group="adapted", adapter_fix_hours=1.0),
            MaintenanceInput(group="collaborative", adapter_fix_hours=6.0),
        ],
    )
    control = report.groups["control"]
    assert control.attempts == 4 and control.successes == 2
    assert control.false_release.count == 1
    assert control.false_release.system_passed_count == 3
    assert control.false_release.rate_among_system_passed == pytest.approx(1 / 3)
    assert control.false_release.rate_among_attempts == pytest.approx(1 / 4)
    assert control.unit_success.total_tokens == 400
    assert control.unit_success.total_cost == pytest.approx(4.0)
    assert control.unit_success.unit_success_tokens == pytest.approx(200.0)
    assert control.unit_success.unit_success_cost == pytest.approx(2.0)
    assert control.unit_success.no_successes is False
    assert control.delivery_time.delivered_count == 2
    assert control.delivery_time.median_seconds == 20.0
    assert control.delivery_time.p90_seconds == 40.0
    assert control.delivery_time.timeout_count == 1
    assert control.delivery_time.timeout_rate == pytest.approx(0.25)
    assert control.duplicate_work.evidence_rereads == 1
    assert control.duplicate_work.env_probes == 3
    assert control.duplicate_work.duplicate_check_runs == 5
    assert control.duplicate_work.total == 9
    assert control.duplicate_work.mean_per_attempt == pytest.approx(9 / 4)
    assert control.maintenance.adapter_fix_hours == 4.0
    assert control.maintenance.parse_failed_count == 1
    assert control.maintenance.parse_failure_rate == pytest.approx(0.25)
    assert control.maintenance.raw_command_fallback_count == 1
    assert control.maintenance.raw_command_fallback_rate == pytest.approx(0.25)
    assert any("错误放行 1 次" in warning and "先查清" in warning for warning in control.warnings)

    adapted = report.groups["adapted"]
    assert adapted.successes == 2
    assert adapted.unit_success.unit_success_tokens == pytest.approx(50.0)
    assert adapted.unit_success.unit_success_cost == pytest.approx(0.5)
    assert adapted.delivery_time.median_seconds == 10.0
    assert adapted.delivery_time.p90_seconds == 20.0
    assert adapted.false_release.count == 0

    collab = report.groups["collaborative"]
    assert collab.successes == 0
    assert collab.unit_success.no_successes is True
    assert collab.unit_success.unit_success_tokens is None
    assert collab.unit_success.unit_success_cost is None
    assert "成功数为 0" in collab.unit_success.failure_note
    assert "不计算单位成功成本" in collab.unit_success.failure_note
    assert collab.delivery_time.delivered_count == 0
    assert collab.delivery_time.median_seconds is None
    assert collab.delivery_time.p90_seconds is None
    assert collab.delivery_time.timeout_rate == pytest.approx(0.5)
    assert collab.false_release.count == 1
    assert any("独立验收成功数为 0" in warning for warning in collab.warnings)

    adapted_cmp = report.comparison["adapted_vs_control"]
    assert adapted_cmp["unit_success_tokens_improvement_pct"] == pytest.approx(75.0)
    assert any("适配组单位成功成本较对照组降低 75.0%" in hint for hint in report.threshold_hints)
    assert any("保留单 Agent 默认路径" in hint for hint in report.threshold_hints)


def test_metrics_percentile_timeout_and_serialization() -> None:
    """nearest-rank 中位数/高分位、超时率与自定义阈值提示；成功数为 0 不除零。"""
    assert percentile([], 0.5) is None
    assert percentile([5.0], 0.5) == 5.0
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.9) == 5.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.9) == 4.0

    samples = [
        AttemptSample(
            task_id=f"s-{i}",
            group="adapted",
            system_passed=True,
            acceptance_passed=False,
            duration_seconds=float(i),
            timed_out=i >= 3,
        )
        for i in range(1, 6)
    ]
    report = compute_metrics_report(
        [sample.model_dump(mode="json") for sample in samples],
        thresholds={"max_false_release_count": 10, "min_improvement_pct": 25},
    )
    group = report.groups["adapted"]
    assert group.successes == 0
    assert group.unit_success.unit_success_tokens is None
    assert group.false_release.count == 5
    assert group.false_release.rate_among_system_passed == pytest.approx(1.0)
    assert group.delivery_time.timeout_count == 3
    assert group.delivery_time.timeout_rate == pytest.approx(0.6)
    assert group.maintenance.parse_failure_rate == 0.0
    # 未超过自定义 max_false_release_count=10，不出现“先查清”错误放行警告，但有成功数为 0 提示
    assert not any("先查清" in warning for warning in group.warnings)
    assert any("独立验收成功数为 0" in warning for warning in group.warnings)
    json_payload = report.model_dump(mode="json")
    assert json_payload["groups"]["adapted"]["unit_success"]["no_successes"] is True


# ---------------------------------------------------------------------------
# 工具入口与注册
# ---------------------------------------------------------------------------


def test_register_analysis_tools_and_default_registry(tmp_path: Path) -> None:
    """六个分析与度量工具注册到独立注册表与默认注册表，参数校验拒绝非法请求。"""
    registry = ToolRegistry(root=tmp_path)
    register_analysis_tools(registry)
    assert [tool.name for tool in registry.list_tools()] == [
        "mutation_test",
        "property_test",
        "speculate_hypotheses",
        "record_replay",
        "git_rerere_reuse",
        "metrics_report",
    ]
    default = build_default_registry(tmp_path)
    for name in (
        "mutation_test",
        "property_test",
        "speculate_hypotheses",
        "record_replay",
        "git_rerere_reuse",
        "metrics_report",
    ):
        assert default.get(name) is not None
    with pytest.raises(ValidationError):
        MutationRequest.model_validate({"target_file": "calc.py"})
    with pytest.raises(ValidationError):
        PropertyRequest.model_validate({"property": "exit_zero"})
    with pytest.raises(ValidationError):
        SpeculationRequest.model_validate(
            {"hypotheses": [{"hypothesis_id": "H1"}], "acceptance": []}
        )
    with pytest.raises(ValidationError):
        GitRerereReuseArgs.model_validate({})
    with pytest.raises(ValidationError):
        MetricsReportArgs.model_validate({"samples": []})


async def test_analysis_tools_handlers_return_structured_json(tmp_path: Path) -> None:
    """工具处理器串联：mutation/property/speculate/record_replay/rerere/metrics 返回 ok JSON。"""
    registry = ToolRegistry(root=tmp_path)
    register_analysis_tools(registry)
    context = ToolContext(root=tmp_path, confine=False)

    (tmp_path / "calc.py").write_text(_CALC_SOURCE, encoding="utf-8")
    (tmp_path / "check_calc.py").write_text(_CALC_TEST, encoding="utf-8")
    mutation_tool = registry.get("mutation_test")
    assert mutation_tool is not None
    mutation_raw = await mutation_tool.handler(
        MutationRequest(
            target_file="calc.py",
            argv=[sys.executable, "check_calc.py"],
            max_mutants=8,
            timeout_seconds=10.0,
        ),
        context,
    )
    mutation_payload = json.loads(mutation_raw)
    assert mutation_payload["ok"] is True
    assert mutation_payload["status"] == "completed"
    assert mutation_payload["survived"] >= 1

    property_tool = registry.get("property_test")
    assert property_tool is not None
    script = tmp_path / "echo_arg.py"
    script.write_text("import sys\nprint('out:' + sys.argv[1])\n", encoding="utf-8")
    property_raw = await property_tool.handler(
        PropertyRequest(
            property="output_contains",
            pattern="out:",
            inputs=["", "1"],
            argv=[sys.executable, str(script), "{input}"],
            timeout_seconds=10.0,
        ),
        context,
    )
    property_payload = json.loads(property_raw)
    assert property_payload["ok"] is True
    assert property_payload["status"] == "passed"

    missing_raw = await mutation_tool.handler(
        MutationRequest(target_file="missing.py", argv=[sys.executable, "x.py"]),
        context,
    )
    missing_payload = json.loads(missing_raw)
    assert missing_payload["ok"] is False
    assert missing_payload["error"]["code"] == "MUTATION_TARGET_NOT_FOUND"

    repo, base = _make_spec_repo(tmp_path / "spec-repo")
    spec_registry = ToolRegistry(root=repo)
    register_analysis_tools(spec_registry)
    spec_context = ToolContext(root=repo, confine=False)
    spec_tool = spec_registry.get("speculate_hypotheses")
    assert spec_tool is not None
    spec_raw = await spec_tool.handler(
        SpeculationRequest(
            base_commit=base,
            hypotheses=[
                HypothesisSpec(
                    hypothesis_id="H1",
                    argv=[sys.executable, "-c", "import sys; sys.exit(0)"],
                ),
                HypothesisSpec(
                    hypothesis_id="H2",
                    argv=[sys.executable, "-c", "import sys; sys.exit(1)"],
                ),
            ],
            acceptance=["C1"],
            max_concurrency=2,
            timeout_seconds=10.0,
        ),
        spec_context,
    )
    spec_payload = json.loads(spec_raw)
    assert spec_payload["ok"] is True
    assert spec_payload["winner_id"] == "H1"

    record_tool = registry.get("record_replay")
    assert record_tool is not None
    record_raw = await record_tool.handler(
        RecordReplayArgs(
            mode="record",
            recording_path=".xsgent/recordings/demo.json",
            requests=[
                {
                    "method": "GET",
                    "url": "https://example.test/x?token=secret123456",
                    "headers": {"Authorization": "Bearer secret123456"},
                }
            ],
            responses=[{"status_code": 200, "body": "ok token=secret123456"}],
            environment={"service_version": "1.0"},
        ),
        context,
    )
    record_payload = json.loads(record_raw)
    assert record_payload["ok"] is True
    assert record_payload["exchanges"] == 1
    saved = (tmp_path / ".xsgent" / "recordings" / "demo.json").read_text(encoding="utf-8")
    assert "secret123456" not in saved

    replay_raw = await record_tool.handler(
        RecordReplayArgs(
            mode="replay",
            recording_path=".xsgent/recordings/demo.json",
            faults=["timeout"],
            environment={"service_version": "1.0"},
        ),
        context,
    )
    replay_payload = json.loads(replay_raw)
    assert replay_payload["ok"] is True
    assert replay_payload["exchanges"][0]["timed_out"] is True
    assert replay_payload["environment_matches"] is True

    bad_path_raw = await record_tool.handler(
        RecordReplayArgs(mode="replay", recording_path="../outside.json"), context
    )
    bad_path = json.loads(bad_path_raw)
    assert bad_path["ok"] is False
    assert bad_path["error"]["code"] == "RECORD_INVALID"

    rerere_repo = _make_rerere_repo(tmp_path / "rerere-repo")
    rerere_manager = RerereManager(rerere_repo)
    rerere_manager.enable()
    _git(rerere_repo, "merge", "feature", check=False)
    rerere_manager.resolve_with_strategy("theirs")
    _git(rerere_repo, "merge", "--abort")
    rerere_registry = ToolRegistry(root=rerere_repo)
    register_analysis_tools(rerere_registry)
    rerere_tool = rerere_registry.get("git_rerere_reuse")
    assert rerere_tool is not None
    rerere_raw = await rerere_tool.handler(
        GitRerereReuseArgs(into="master", incoming="feature"),
        ToolContext(root=rerere_repo, confine=False),
    )
    rerere_payload = json.loads(rerere_raw)
    assert rerere_payload["ok"] is True
    assert rerere_payload["status"] == "reused"
    assert "当前语义" in rerere_payload["note"]

    metrics_tool = registry.get("metrics_report")
    assert metrics_tool is not None
    metrics_raw = await metrics_tool.handler(
        MetricsReportArgs(samples=[sample.model_dump(mode="json") for sample in _metric_samples()]),
        context,
    )
    metrics_payload = json.loads(metrics_raw)
    assert metrics_payload["ok"] is True
    assert set(metrics_payload["groups"]) == {"control", "adapted", "collaborative"}

    invalid_metrics_raw = await metrics_tool.handler(
        MetricsReportArgs(samples=[{"task_id": "x", "group": "unknown"}]), context
    )
    invalid_metrics = json.loads(invalid_metrics_raw)
    assert invalid_metrics["ok"] is False
    assert invalid_metrics["error"]["code"] == "METRICS_INVALID"
