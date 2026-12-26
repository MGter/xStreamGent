"""工具链阶段 2「并行集成」测试：任务契约、隔离检查、本地合并队列与工具入口。

所有 git 操作都在 ``tmp_path`` 的临时仓库里完成，不依赖网络、真实等待或主工作区。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from xsgent.agent.toolchain.isolation import (
    WORKTREE_REF,
    CandidateSubmissionReport,
    analyze_dependency_changes,
    check_candidate_submission,
    check_write_scope,
    compute_critical_fingerprint,
    fingerprint_contracts,
    path_in_scope,
)
from xsgent.agent.toolchain.merge_queue import (
    AcceptanceFailure,
    AcceptanceOutcome,
    AcceptanceRequest,
    MergeQueue,
    QueueRound,
    render_rounds_table,
)
from xsgent.agent.toolchain.queue_tools import (
    MergeQueueDeliverArgs,
    MergeQueueProcessArgs,
    MergeQueueStatusArgs,
    MergeQueueSubmitArgs,
    TaskContractPlanArgs,
    register_queue_tools,
)
from xsgent.agent.toolchain.task_contract import (
    ERR_DEPENDENCY_CYCLE,
    ERR_DEPENDENCY_MISSING,
    ERR_TASK_DUPLICATE,
    TaskContract,
    TaskContractError,
    build_task_graph,
    load_task_contract,
    parallel_groups,
    parse_task_contract,
    parse_task_contract_json,
    parse_task_contract_yaml,
)
from xsgent.agent.tools import ToolContext, ToolRegistry, build_default_registry


def _git(repo: Path, *args: str) -> str:
    """在临时仓库执行 git 命令并返回标准输出。"""
    proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return proc.stdout


def _init_git_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """在 tmp_path 下构造带初始提交的确定性测试仓库。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "test@localhost")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _write_files(repo: Path, files: dict[str, str | None]) -> None:
    """写入/删除工作区文件（None 表示删除）。"""
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            if path.exists():
                path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _commit_branch(repo: Path, branch: str, files: dict[str, str | None], message: str) -> str:
    """从当前分支切出候选分支提交改动，然后切回原分支并返回候选提交哈希。"""
    base_branch = _git(repo, "branch", "--show-current").strip()
    _git(repo, "checkout", "-q", "-b", branch)
    _write_files(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", base_branch)
    return sha


# ---------------------------------------------------------------------------
# 任务契约：解析、校验、依赖图与并行分组
# ---------------------------------------------------------------------------


def test_task_contract_json_and_file_roundtrip(tmp_path: Path) -> None:
    """任务契约可从 JSON 字典与文件读取，字段规范化且保留示例语义。"""
    payload = {
        "task_id": "summary-v2",
        "goal": " 诊断摘要能准确报告超时和部分失败 ",
        "base_commit": "b17",
        "contract": "execution-result-v2",
        "depends_on": ["contract-v2", "contract-v2"],
        "critical_inputs": ["./contracts/execution-result-v2.json", "tests\\fixtures\\execution"],
        "write_scope": ["src/render.py", "tests/test_render.py"],
        "acceptance": ["C1", "C2", "C3", "C4", "C5", "C6", "C7"],
        "deliverables": ["candidate_commit", "test_report", "unresolved_questions"],
    }
    contract = parse_task_contract(payload)
    assert contract.task_id == "summary-v2"
    assert contract.goal == "诊断摘要能准确报告超时和部分失败"
    assert contract.contract == "execution-result-v2"
    assert contract.depends_on == ["contract-v2"]
    assert contract.critical_inputs == [
        "contracts/execution-result-v2.json",
        "tests/fixtures/execution",
    ]
    assert contract.acceptance == ["C1", "C2", "C3", "C4", "C5", "C6", "C7"]

    path = tmp_path / "summary-v2.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    loaded = load_task_contract(path)
    assert loaded.to_dict() == contract.to_dict()


def test_task_contract_rejects_invalid_fields() -> None:
    """非法 task_id、空目标、越界路径与未知字段都被校验拒绝。"""
    base = {
        "task_id": "task-a",
        "goal": "goal",
        "base_commit": "abc123",
        "contract": "execution-result-v2",
    }
    for bad in (
        {"task_id": "bad id"},
        {"task_id": ""},
        {"goal": "   "},
        {"contract": ""},
        {"write_scope": ["../outside.py"]},
        {"critical_inputs": ["/abs/path.py"]},
        {"unknown_field": 1},
    ):
        with pytest.raises(TaskContractError) as exc_info:
            parse_task_contract({**base, **bad})
        assert exc_info.value.code == "TASK_CONTRACT_INVALID"


def test_task_contract_json_parse_error_reports_invalid() -> None:
    """损坏的 JSON 文本返回契约错误，不抛出未处理异常。"""
    with pytest.raises(TaskContractError) as exc_info:
        parse_task_contract_json("{broken")
    assert exc_info.value.code == "TASK_CONTRACT_INVALID"
    assert "JSON" in exc_info.value.message


def test_task_contract_yaml_optional_dependency_hint(tmp_path: Path) -> None:
    """YAML 契约在未装 PyYAML 时给出安装提示；已装时能正确解析。"""
    text = (
        "task_id: summary-v2\n"
        "goal: 诊断摘要能准确报告超时和部分失败\n"
        "base_commit: b17\n"
        "contract: execution-result-v2\n"
        "depends_on: [contract-v2]\n"
        "acceptance: [C1, C2]\n"
    )
    path = tmp_path / "summary-v2.yaml"
    path.write_text(text, encoding="utf-8")
    if importlib.util.find_spec("yaml") is None:
        with pytest.raises(TaskContractError) as exc_info:
            load_task_contract(path)
        assert exc_info.value.code == "TASK_CONTRACT_YAML_UNAVAILABLE"
        assert "PyYAML" in (exc_info.value.next_action or "")
        with pytest.raises(TaskContractError):
            parse_task_contract_yaml(text)
    else:
        contract = load_task_contract(path)
        assert contract.task_id == "summary-v2"
        assert contract.depends_on == ["contract-v2"]
        assert contract.acceptance == ["C1", "C2"]


def _contract(task_id: str, depends_on: list[str] | None = None) -> TaskContract:
    """构造最小测试契约。"""
    return TaskContract(
        task_id=task_id,
        goal=f"goal {task_id}",
        base_commit="base",
        contract="execution-result-v2",
        depends_on=depends_on or [],
    )


def test_task_graph_parallel_groups_expand_and_contract() -> None:
    """拓扑分层把协议前置、生产者/消费者并行与最终组合验证分开。"""
    contracts = [
        _contract("producer", ["contract-v2"]),
        _contract("consumer", ["contract-v2"]),
        _contract("e2e", ["contract-v2"]),
        _contract("contract-v2"),
        _contract("final", ["producer", "consumer", "e2e"]),
    ]
    graph = build_task_graph(contracts)
    assert graph.groups == [
        ["contract-v2"],
        ["consumer", "e2e", "producer"],
        ["final"],
    ]
    assert graph.order == ["contract-v2", "consumer", "e2e", "producer", "final"]
    assert parallel_groups(contracts) == graph.groups
    assert graph.group_for("producer") == 2
    assert graph.missing_dependencies == {}


def test_task_graph_detects_cycle_with_path_and_duplicate_and_missing() -> None:
    """环依赖给出具体环路径；重复 id 与未知依赖分别报错。"""
    with pytest.raises(TaskContractError) as cycle_exc:
        build_task_graph([_contract("a", ["b"]), _contract("b", ["c"]), _contract("c", ["a"])])
    assert cycle_exc.value.code == ERR_DEPENDENCY_CYCLE
    cycle = cycle_exc.value.data.get("cycle")
    assert isinstance(cycle, list) and cycle[0] == cycle[-1]
    assert set(cycle) == {"a", "b", "c"}

    with pytest.raises(TaskContractError) as dup_exc:
        build_task_graph([_contract("a"), _contract("a")])
    assert dup_exc.value.code == ERR_TASK_DUPLICATE

    with pytest.raises(TaskContractError) as missing_exc:
        build_task_graph([_contract("b", ["a"])])
    assert missing_exc.value.code == ERR_DEPENDENCY_MISSING
    assert missing_exc.value.data["missing"] == {"b": ["a"]}

    partial = build_task_graph([_contract("b", ["a"])], allow_missing_dependencies=True)
    assert partial.groups == [["b"]]
    assert partial.missing_dependencies == {"b": ["a"]}


# ---------------------------------------------------------------------------
# 隔离写入与过期依赖检查
# ---------------------------------------------------------------------------


def test_write_scope_detects_out_of_scope_including_new_files(tmp_path: Path) -> None:
    """git diff 核对实际改动：新增文件与越界文件单列，工作区未跟踪文件同样计入。"""
    repo = _init_git_repo(
        tmp_path,
        {
            "src/a.py": "a = 1\n",
            "src/b.py": "b = 1\n",
            "tests/test_a.py": "def test_a() -> None:\n    assert True\n",
        },
    )
    base = _git(repo, "rev-parse", "HEAD").strip()
    assert path_in_scope("src/a.py", ["src/a.py"]) is True
    assert path_in_scope("src/sub/x.py", ["src/sub"]) is True
    assert path_in_scope("src/a.py", []) is False

    candidate = _commit_branch(
        repo,
        "task-a",
        {
            "src/a.py": "a = 2\n",
            "src/new.py": "new = 1\n",
            "tests/test_a.py": "def test_a() -> None:\n    assert False\n",
        },
        "task a",
    )
    result = check_write_scope(repo, base, candidate, ["src/a.py", "src/new.py"])
    assert result.changed_files == ["src/a.py", "src/new.py", "tests/test_a.py"]
    assert result.in_scope_files == ["src/a.py", "src/new.py"]
    assert result.out_of_scope_files == ["tests/test_a.py"]
    assert result.ok is False

    _write_files(repo, {"src/b.py": "b = 2\n", "notes.txt": "untracked\n"})
    worktree = check_write_scope(repo, base, WORKTREE_REF, ["src/b.py"])
    assert worktree.changed_files == ["notes.txt", "src/b.py"]
    assert worktree.untracked_files == ["notes.txt"]
    assert worktree.in_scope_files == ["src/b.py"]
    assert worktree.out_of_scope_files == ["notes.txt"]
    assert worktree.ok is False


def test_dependency_fingerprint_changes_identify_files_and_affected_tasks(tmp_path: Path) -> None:
    """关键读取依赖变化时指出具体变化文件，并标记需要重跑检查的任务。"""
    repo = _init_git_repo(
        tmp_path,
        {
            "contracts/execution-result-v2.json": '{"version": 1}\n',
            "tests/fixtures/execution/timeout.json": '{"timeout": false}\n',
            "src/render.py": "render = 1\n",
            "docs/notes.md": "notes\n",
        },
    )
    base = _git(repo, "rev-parse", "HEAD").strip()
    producer = TaskContract(
        task_id="producer",
        goal="迁移执行器生产者",
        base_commit=base,
        contract="execution-result-v2",
        critical_inputs=[
            "contracts/execution-result-v2.json",
            "tests/fixtures/execution",
        ],
        write_scope=["src/executor.py"],
    )
    consumer = TaskContract(
        task_id="consumer",
        goal="迁移摘要消费者",
        base_commit=base,
        contract="execution-result-v2",
        critical_inputs=[
            "contracts/execution-result-v2.json",
            "tests/fixtures/execution/timeout.json",
        ],
        write_scope=["src/render.py"],
    )
    unrelated = TaskContract(
        task_id="docs",
        goal="更新文档",
        base_commit=base,
        contract="execution-result-v2",
        critical_inputs=["docs/notes.md"],
        write_scope=["docs/notes.md"],
    )
    contracts = [producer, consumer, unrelated]
    recorded = fingerprint_contracts(repo, contracts)
    assert sorted(recorded.entries) == [
        "contracts/execution-result-v2.json",
        "docs/notes.md",
        "tests/fixtures/execution",
        "tests/fixtures/execution/timeout.json",
    ]
    stable = analyze_dependency_changes(repo, contracts, recorded)
    assert stable.unchanged is True
    assert stable.affected_tasks == {}
    assert any("动态依赖" in note for note in stable.notes)

    _write_files(
        repo,
        {
            "contracts/execution-result-v2.json": '{"version": 2}\n',
            "tests/fixtures/execution/timeout.json": '{"timeout": true}\n',
        },
    )
    impact = analyze_dependency_changes(repo, contracts, recorded)
    assert impact.unchanged is False
    assert impact.changed_files == [
        "contracts/execution-result-v2.json",
        "tests/fixtures/execution/timeout.json",
    ]
    assert impact.affected_tasks == {
        "consumer": [
            "contracts/execution-result-v2.json",
            "tests/fixtures/execution/timeout.json",
        ],
        "producer": [
            "contracts/execution-result-v2.json",
            "tests/fixtures/execution/timeout.json",
        ],
    }
    assert impact.requires_rerun == ["consumer", "producer"]
    hints = "\n".join(impact.downstream_hints)
    assert "任务 consumer" in hints
    assert "tests/fixtures/execution/timeout.json" in hints
    assert "重跑受影响检查" in hints
    assert any("动态依赖" in note for note in impact.notes)


def test_candidate_submission_checks_start_scope_and_dependency_impact(tmp_path: Path) -> None:
    """候选提交检查同时覆盖起点一致性、写入越界与依赖指纹变化影响。"""
    repo = _init_git_repo(
        tmp_path,
        {
            "contracts/execution-result-v2.json": '{"version": 1}\n',
            "tests/fixtures/execution/timeout.json": '{"timeout": false}\n',
            "src/render.py": "render = 1\n",
        },
    )
    base = _git(repo, "rev-parse", "HEAD").strip()
    advanced = _commit_branch(repo, "advance", {"src/render.py": "render = 2\n"}, "advance")
    contract = TaskContract(
        task_id="consumer",
        goal="迁移摘要消费者",
        base_commit=base,
        contract="execution-result-v2",
        critical_inputs=[
            "contracts/execution-result-v2.json",
            "tests/fixtures/execution/timeout.json",
        ],
        write_scope=["src/render.py", "src/helper.py"],
    )
    recorded = fingerprint_contracts(repo, [contract])

    _write_files(
        repo,
        {
            "src/render.py": "render = 3\n",
            "src/helper.py": "helper = 1\n",
            "src/extra.py": "extra = 1\n",
            "contracts/execution-result-v2.json": '{"version": 2}\n',
        },
    )
    report: CandidateSubmissionReport = check_candidate_submission(
        repo,
        contract,
        WORKTREE_REF,
        expected_base=base,
        previous_fingerprint=recorded,
    )
    assert report.start.base_is_ancestor is True
    assert report.start.matches_expected is True
    assert report.start.stale is False
    assert report.write_scope.in_scope_files == ["src/helper.py", "src/render.py"]
    assert report.write_scope.out_of_scope_files == [
        "contracts/execution-result-v2.json",
        "src/extra.py",
    ]
    assert report.affected_tasks == {"consumer": ["contracts/execution-result-v2.json"]}
    assert report.requires_rerun == ["consumer"]
    assert report.integration_verification_required is True
    assert report.ok is False
    assert any("即使关键读取依赖指纹未变" in note for note in report.notes)

    stale_report = check_candidate_submission(
        repo,
        contract,
        WORKTREE_REF,
        expected_base=advanced,
        previous_fingerprint=recorded,
    )
    assert stale_report.start.matches_expected is False
    assert stale_report.start.stale is True
    assert any("与目标基线" in note for note in stale_report.notes)

    current = compute_critical_fingerprint(repo, contract.critical_inputs)
    assert (
        current.entries["contracts/execution-result-v2.json"]
        != recorded.entries["contracts/execution-result-v2.json"]
    )
    assert "tests/fixtures/execution/timeout.json" in current.files


# ---------------------------------------------------------------------------
# 本地合并队列：组合失败、依赖等待、目标前进重验、交付核对与轮次表
# ---------------------------------------------------------------------------

_BASE_PRODUCER = (
    "def produce(timeout: bool) -> dict[str, object]:\n"
    '    return {"status": "timeout" if timeout else "ok"}\n'
)
_BASE_CONSUMER = (
    "def render(result: dict[str, object]) -> str:\n"
    '    if result.get("status") == "timeout":\n'
    '        return "已超时，结论未知"\n'
    '    return "未发现问题"\n'
)
_PRODUCER_V2 = (
    "def produce(timeout: bool) -> dict[str, object]:\n"
    "    # execution-state-v2：执行器改为输出结构化执行状态\n"
    '    return {"execution": {"state": "timeout" if timeout else "completed"}, '
    '"timeout": timeout}\n'
)
_CONSUMER_V2 = (
    "def render(result: dict[str, object]) -> str:\n"
    "    # execution-state-v2：展示层改为读取结构化执行状态\n"
    '    execution = result.get("execution") or {}\n'
    '    if execution.get("state") == "timeout":\n'
    '        return "已超时，结论未知"\n'
    '    return "未发现问题"\n'
)


def _phase2_contract(
    task_id: str,
    base_commit: str,
    *,
    depends_on: list[str] | None = None,
    write_scope: list[str] | None = None,
    acceptance: list[str] | None = None,
) -> TaskContract:
    """构造合并队列测试用的最小任务契约。"""
    return TaskContract(
        task_id=task_id,
        goal=f"任务 {task_id} 的迁移目标",
        base_commit=base_commit,
        contract="execution-result-v2",
        depends_on=depends_on or [],
        write_scope=write_scope or [],
        acceptance=acceptance or ["C1"],
    )


def _advance_target(repo: Path, files: dict[str, str | None], message: str) -> str:
    """在当前检出分支上提交一次目标分支前进，并返回新提交哈希。"""
    _write_files(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


class _FakeAcceptanceRunner:
    """注入的验收回调：单任务组合通过，生产者+消费者组合触发 C2 超时误报失败。"""

    def __init__(self, *, fail_on_combined: bool = True) -> None:
        self.fail_on_combined = fail_on_combined
        self.requests: list[AcceptanceRequest] = []
        self.snapshots: list[dict[str, str]] = []

    async def run(self, request: AcceptanceRequest) -> AcceptanceOutcome:
        """读取隔离组合工作区文件，模拟单任务通过而组合验收失败。"""
        self.requests.append(request)
        root = request.combo_root
        producer = (root / "src/executor.py").read_text(encoding="utf-8")
        consumer = (root / "src/render.py").read_text(encoding="utf-8")
        snapshot = {"producer": producer, "consumer": consumer}
        release = root / "release.txt"
        if release.exists():
            snapshot["release.txt"] = release.read_text(encoding="utf-8")
        self.snapshots.append(snapshot)
        combined = "execution-state-v2" in producer and "execution-state-v2" in consumer
        items = list(request.acceptance_items)
        if self.fail_on_combined and combined:
            raw = (
                "FAILED tests/test_e2e.py::test_c2_timeout_diagnosis\n"
                "AssertionError: 超时诊断应提示“已超时，结论未知”，实际显示“未发现问题”\n"
                "1 failed, 2 passed"
            )
            failure = AcceptanceFailure(
                test="tests/test_e2e.py::test_c2_timeout_diagnosis",
                file="tests/test_e2e.py",
                line=42,
                outcome="failed",
                message="超时状态在中间序列化步骤丢失，展示层误报未发现问题",
                input="执行器超时（timeout=true）经真实序列化进入展示层",
                expected="已超时，结论未知",
                actual="未发现问题",
                raw_output=raw,
            )
            return AcceptanceOutcome(
                passed=False,
                summary="端到端 C2 显示“未发现问题”",
                item_results={item: False for item in items},
                failures=[failure],
                checks=[
                    {
                        "name": "pytest",
                        "source": "pytest",
                        "kind": "test",
                        "execution": "completed",
                        "coverage": "complete",
                        "issue_count": 1,
                        "exit_code": 1,
                    }
                ],
                verdict="issues_found",
                execution="completed",
                coverage="complete",
                raw_output=raw,
                suspected_files=["src/render.py"],
            )
        return AcceptanceOutcome(
            passed=True,
            summary="单元检查与集成检查通过",
            item_results={item: True for item in items},
            checks=[
                {
                    "name": "pytest",
                    "source": "pytest",
                    "kind": "test",
                    "execution": "completed",
                    "coverage": "complete",
                    "issue_count": 0,
                    "exit_code": 0,
                }
            ],
            verdict="clean",
            execution="completed",
            coverage="complete",
        )


def _init_queue_repo(tmp_path: Path) -> tuple[Path, str]:
    """构造带生产者/消费者基线文件的临时仓库，返回仓库路径与基线提交。"""
    repo = _init_git_repo(
        tmp_path,
        {
            "src/executor.py": _BASE_PRODUCER,
            "src/render.py": _BASE_CONSUMER,
        },
    )
    base = _git(repo, "rev-parse", "HEAD").strip()
    return repo, base


async def test_merge_queue_detects_combo_only_failure_and_routes_minimal_repro(
    tmp_path: Path,
) -> None:
    """单独候选通过、合并组合失败：保留最小失败用例、真实输出与候选标识并生成最小复现。"""
    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    consumer_commit = _commit_branch(
        repo, "task-consumer", {"src/render.py": _CONSUMER_V2}, "consumer v2"
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    consumer = _phase2_contract(
        "consumer",
        base,
        depends_on=["producer"],
        write_scope=["src/render.py"],
        acceptance=["C2"],
    )
    enqueued = queue.enqueue(producer, producer_commit, worktree_id="wt-producer")
    assert enqueued.state == "queued"
    assert enqueued.changed_files == ["src/executor.py"]
    assert enqueued.out_of_scope_files == []

    runner = _FakeAcceptanceRunner()
    first = await queue.process(runner)
    assert first.passed is True
    assert [item.task_id for item in first.rounds[-1].candidates] == ["producer"]
    assert len(runner.requests) == 1
    assert runner.requests[0].acceptance_items == ["C1"]

    queue.enqueue(consumer, consumer_commit, worktree_id="wt-consumer")
    failed = await queue.process(runner)
    assert failed.passed is False
    assert len(runner.requests) == 2
    combo_request = runner.requests[1]
    assert [item.task_id for item in combo_request.contracts] == ["producer", "consumer"]
    assert combo_request.acceptance_items == ["C1", "C2"]
    assert combo_request.candidate_commits == {
        "producer": producer_commit,
        "consumer": consumer_commit,
    }
    assert combo_request.combo_commit is not None
    assert not combo_request.combo_root.exists()  # 隔离组合 worktree 验收后已回收

    failed_round = failed.rounds[-1]
    assert failed_round.round == 2
    assert failed_round.passed is False
    assert [item.task_id for item in failed_round.candidates] == ["producer", "consumer"]
    assert failed_round.combo_commit == combo_request.combo_commit
    assert "端到端 C2 显示“未发现问题”" in failed_round.actual_observation
    assert (
        "失败用例：tests/test_e2e.py::test_c2_timeout_diagnosis" in failed_round.actual_observation
    )
    assert "保留失败输入、真实输出和候选标识" in failed_round.scheduler_action
    assert "最小复现交给任务 consumer" in failed_round.scheduler_action
    assert failed_round.failure is not None
    assert failed_round.failure.test == "tests/test_e2e.py::test_c2_timeout_diagnosis"

    repro = failed_round.reproduction
    assert repro is not None
    assert repro.task_id == "consumer"
    assert repro.addressed_to == ["consumer"]
    assert repro.failing_test == "tests/test_e2e.py::test_c2_timeout_diagnosis"
    assert repro.failing_file == "tests/test_e2e.py"
    assert repro.expected == "已超时，结论未知"
    assert repro.actual == "未发现问题"
    assert repro.repro_command == "pytest -q tests/test_e2e.py::test_c2_timeout_diagnosis"
    assert repro.candidate_ids == {"producer": producer_commit, "consumer": consumer_commit}
    assert "FAILED tests/test_e2e.py::test_c2_timeout_diagnosis" in repro.observed_output
    assert "AssertionError" in repro.observed_output
    assert repro.suspected_files == ["src/render.py"]
    assert "最小失败用例：tests/test_e2e.py::test_c2_timeout_diagnosis" in repro.message
    assert producer_commit in repro.message
    assert consumer_commit in repro.message
    assert combo_request.combo_commit in repro.message

    assert queue.state.candidates["consumer"].state == "failed"
    assert queue.state.candidates["consumer"].failure is not None
    assert queue.state.candidates["producer"].state == "queued"
    assert queue.state.round == 2
    assert len(queue.state.rounds) == 2


async def test_merge_queue_waits_for_missing_dependency_instead_of_failing(
    tmp_path: Path,
) -> None:
    """依赖未齐备时候选处于 waiting，不执行验收也不误判为独立缺陷；依赖齐备后组合通过。"""
    repo, base = _init_queue_repo(tmp_path)
    consumer_commit = _commit_branch(
        repo, "task-consumer", {"src/render.py": _CONSUMER_V2}, "consumer v2"
    )
    consumer = _phase2_contract(
        "consumer",
        base,
        depends_on=["producer"],
        write_scope=["src/render.py"],
        acceptance=["C2"],
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    candidate = queue.enqueue(consumer, consumer_commit)
    assert candidate.state == "waiting"
    assert candidate.waiting_for == ["producer"]
    assert candidate.blocking_reason is not None
    assert "producer（队列中不存在）" in candidate.blocking_reason

    runner = _FakeAcceptanceRunner(fail_on_combined=False)
    report = await queue.process(runner)
    assert report.rounds == []
    assert report.passed is None
    assert runner.requests == []
    assert len(report.waiting) == 1
    assert report.waiting[0]["task_id"] == "consumer"
    assert report.waiting[0]["state"] == "waiting"
    assert any("waiting" in message and "未标记失败" in message for message in report.messages)
    assert queue.state.candidates["consumer"].state == "waiting"
    assert queue.state.candidates["consumer"].failure is None
    assert queue.state.round == 0

    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    queue.enqueue(producer, producer_commit)
    assert queue.state.candidates["producer"].state == "queued"
    assert queue.state.candidates["consumer"].state == "queued"
    assert queue.state.candidates["consumer"].waiting_for == []

    passed = await queue.process(runner)
    assert passed.passed is True
    assert [item.task_id for item in passed.rounds[-1].candidates] == ["producer", "consumer"]
    assert all(
        queue.state.candidates[task_id].state == "passed" for task_id in ("producer", "consumer")
    )


async def test_merge_queue_rebuilds_and_reverifies_candidates_after_target_moves(
    tmp_path: Path,
) -> None:
    """目标分支前进（M→M′）后已通过候选标为 stale，并在新基线上重建组合、重新验证。"""
    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    queue.enqueue(producer, producer_commit)
    runner = _FakeAcceptanceRunner()
    first = await queue.process(runner)
    assert first.passed is True
    assert first.rounds[0].target_head == base
    assert first.rounds[0].previous_target_head is None
    assert first.rounds[0].rebuilt_on_new_target is False
    first_combo = first.rounds[0].combo_commit
    assert first_combo is not None
    assert queue.state.candidates["producer"].verified_target_head == base
    assert queue.state.candidates["producer"].verified_round == 1

    new_head = _advance_target(repo, {"release.txt": "目标分支前进到 M′\n"}, "advance target")
    assert new_head != base
    assert not (runner.requests[0].combo_root / "release.txt").exists()

    second = await queue.process(runner)
    assert second.target_moved is True
    assert second.target_previous_head == base
    assert second.target_head == new_head
    assert second.passed is True
    assert len(runner.requests) == 2
    second_request = runner.requests[1]
    assert second_request.target_head == new_head
    assert runner.snapshots[1]["release.txt"] == "目标分支前进到 M′\n"
    assert "execution-state-v2" in runner.snapshots[1]["producer"]

    round2 = second.rounds[-1]
    assert round2.round == 2
    assert round2.target_head == new_head
    assert round2.previous_target_head == base
    assert round2.rebuilt_on_new_target is True
    assert round2.candidates[0].task_id == "producer"
    assert round2.candidates[0].candidate_commit == producer_commit
    assert round2.candidates[0].rebuilt is True
    assert round2.candidates[0].applied_commit not in (None, producer_commit)
    assert round2.combo_commit != first_combo
    assert "目标分支前进" in round2.actual_observation
    assert "在新基线上重建候选并重新验证" in round2.actual_observation
    assert "已完成新基线重建与重新验证" in round2.scheduler_action
    candidate = queue.state.candidates["producer"]
    assert candidate.state == "passed"
    assert candidate.verified_target_head == new_head
    assert candidate.verified_round == 2
    assert queue.state.round == 2
    assert len(queue.state.rounds) == 2


async def test_deliver_blocks_on_target_mismatch_then_delivers_patch_without_merge_permission(
    tmp_path: Path,
) -> None:
    """交付前核对实际目标 HEAD 与已验证候选起点；无合并权限只交付补丁、报告与剩余风险。"""
    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    queue.enqueue(producer, producer_commit)
    runner = _FakeAcceptanceRunner()
    first = await queue.process(runner)
    assert first.passed is True
    assert queue.state.candidates["producer"].verified_target_head == base

    new_head = _advance_target(repo, {"release.txt": "M2\n"}, "advance before deliver")
    blocked = queue.deliver(merge_permission=False)
    assert blocked.ready is False
    assert blocked.consistent is False
    assert blocked.mode == "blocked"
    assert blocked.actual_target_head == new_head
    assert blocked.verified_target_head == base
    assert "不一致" in blocked.message
    assert "merge_queue_process" in blocked.message
    assert any("交付前一致性校验失败" in risk for risk in blocked.remaining_risks)
    candidate = queue.state.candidates["producer"]
    assert candidate.state == "stale"
    assert candidate.stale_reason is not None
    assert "候选过期" in candidate.stale_reason
    assert _git(repo, "rev-parse", "HEAD").strip() == new_head

    rebuilt = await queue.process(runner)
    assert rebuilt.passed is True
    assert rebuilt.rounds[-1].rebuilt_on_new_target is True

    delivered = queue.deliver(merge_permission=False)
    assert delivered.ready is True
    assert delivered.consistent is True
    assert delivered.mode == "patch_only"
    assert delivered.tasks == ["producer"]
    assert delivered.actual_target_head == new_head
    assert delivered.verified_target_head == new_head
    assert delivered.verified_combo_commit == (
        queue.state.candidates["producer"].verified_combo_commit
    )
    assert "diff --git a/src/executor.py b/src/executor.py" in delivered.patch
    assert "execution-state-v2" in delivered.patch
    assert delivered.test_report["passed"] is True
    assert delivered.test_report["tasks"] == ["producer"]
    assert delivered.test_report["round"] == 2
    assert delivered.test_report["combo_commit"] == delivered.verified_combo_commit
    risks = "\n".join(delivered.remaining_risks)
    assert "无合并权限" in risks
    assert "未执行 push" in risks
    assert "未修改目标分支" in delivered.message
    assert "未 push" in delivered.message
    assert _git(repo, "rev-parse", "HEAD").strip() == new_head
    assert queue.state.candidates["producer"].state == "passed"
    assert len(queue.state.deliveries) == 1


async def test_deliver_with_merge_permission_fast_forwards_and_marks_delivered(
    tmp_path: Path,
) -> None:
    """显式合并权限下只在目标为当前干净分支时快进合并，标记 delivered 且不 push。"""
    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    queue.enqueue(producer, producer_commit)
    runner = _FakeAcceptanceRunner()
    passed = await queue.process(runner)
    assert passed.passed is True

    report = queue.deliver(merge_permission=True)
    assert report.ready is True
    assert report.consistent is True
    assert report.mode == "merge"
    assert _git(repo, "rev-parse", "HEAD").strip() == report.verified_combo_commit
    assert "execution-state-v2" in (repo / "src/executor.py").read_text(encoding="utf-8")
    assert "未执行 push" in "\n".join(report.remaining_risks)
    assert queue.state.candidates["producer"].state == "delivered"
    again = queue.deliver()
    assert again.ready is False
    assert again.mode == "blocked"


async def test_deliver_blocks_out_of_scope_writes_without_expanding_authorization(
    tmp_path: Path,
) -> None:
    """候选改动超出 write_scope 时交付被拦截，不自行扩大授权。"""
    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo,
        "task-producer",
        {"src/executor.py": _PRODUCER_V2, "docs/notes.md": "越界改动\n"},
        "producer with out of scope file",
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    enqueued = queue.enqueue(producer, producer_commit)
    assert enqueued.out_of_scope_files == ["docs/notes.md"]
    assert any("超出 write_scope" in note for note in enqueued.submission_notes)

    passed = await queue.process(_FakeAcceptanceRunner())
    assert passed.passed is True
    report = queue.deliver(merge_permission=True)
    assert report.ready is False
    assert report.mode == "blocked"
    assert "授权写入范围" in report.message
    assert "docs/notes.md" in report.message
    assert any("docs/notes.md" in risk for risk in report.remaining_risks)
    assert _git(repo, "rev-parse", "HEAD").strip() == base
    assert queue.state.candidates["producer"].state == "passed"


async def test_merge_queue_recovers_interrupted_verifying_candidates_as_queued(
    tmp_path: Path,
) -> None:
    """中断残留的 verifying 状态重载后按待验收候选恢复，并在下一轮正常完成验收。"""
    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    queue.enqueue(producer, producer_commit)
    # 模拟进程在隔离验收中途退出：状态已落盘为 verifying，但轮次尚未记录。
    queue.state.candidates["producer"].state = "verifying"
    queue._save()

    reloaded = MergeQueue(repo, target_ref="HEAD")
    assert reloaded.state.candidates["producer"].state == "verifying"
    runner = _FakeAcceptanceRunner()
    report = await reloaded.process(runner)
    assert report.passed is True
    assert len(runner.requests) == 1
    assert len(report.rounds) == 1
    assert report.rounds[0].round == 1
    candidate = reloaded.state.candidates["producer"]
    assert candidate.state == "passed"
    assert candidate.failure is None
    assert candidate.verified_round == 1


async def test_merge_queue_retry_failed_resets_failed_candidate_and_reverifies(
    tmp_path: Path,
) -> None:
    """retry_failed=True 将失败候选重置为 queued，清除最小复现并重新组合验收。"""
    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    consumer_commit = _commit_branch(
        repo, "task-consumer", {"src/render.py": _CONSUMER_V2}, "consumer v2"
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    consumer = _phase2_contract(
        "consumer",
        base,
        depends_on=["producer"],
        write_scope=["src/render.py"],
        acceptance=["C2"],
    )
    queue.enqueue(producer, producer_commit)
    fail_runner = _FakeAcceptanceRunner()
    await queue.process(fail_runner)
    queue.enqueue(consumer, consumer_commit)
    failed = await queue.process(fail_runner)
    assert failed.passed is False
    assert queue.state.candidates["consumer"].state == "failed"
    assert queue.state.candidates["consumer"].failure is not None
    assert queue.state.candidates["producer"].state == "queued"

    fixed_runner = _FakeAcceptanceRunner(fail_on_combined=False)
    retried = await queue.process(fixed_runner, retry_failed=True)
    assert retried.passed is True
    assert len(fixed_runner.requests) == 1
    assert [item.task_id for item in fixed_runner.requests[0].contracts] == [
        "producer",
        "consumer",
    ]
    assert retried.rounds[-1].round == 3
    assert len(queue.state.rounds) == 3
    retried_consumer = queue.state.candidates["consumer"]
    assert retried_consumer.state == "passed"
    assert retried_consumer.failure is None
    assert retried_consumer.verified_round == 3
    assert queue.state.candidates["producer"].state == "passed"


async def test_merge_queue_creates_verified_ref_for_passing_round(tmp_path: Path) -> None:
    """通过轮次创建 refs/xsgent/merge-queue/verified-NNN 指向组合提交并供交付核对。"""
    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    queue.enqueue(producer, producer_commit)
    report = await queue.process(_FakeAcceptanceRunner())
    assert report.passed is True
    round_record = report.rounds[0]
    combo_commit = round_record.combo_commit
    assert combo_commit is not None
    assert round_record.verified_ref == "refs/xsgent/merge-queue/verified-001"
    assert _git(repo, "rev-parse", "--verify", round_record.verified_ref).strip() == combo_commit
    candidate = queue.state.candidates["producer"]
    assert candidate.verified_combo_commit == combo_commit
    assert candidate.verified_round == 1
    delivery = queue.deliver()
    assert delivery.ready is True
    assert delivery.verified_combo_commit == combo_commit


async def test_rounds_table_records_combo_observation_and_scheduler_action(
    tmp_path: Path,
) -> None:
    """轮次表记录候选组合、实际观察与调度器动作，并转义竖线与换行。"""
    empty = render_rounds_table([])
    assert empty.splitlines()[0] == "| 轮次 | 候选组合 | 实际观察 | 调度器动作 |"
    assert "（无验收轮次）" in empty

    repo, base = _init_queue_repo(tmp_path)
    producer_commit = _commit_branch(
        repo, "task-producer", {"src/executor.py": _PRODUCER_V2}, "producer v2"
    )
    consumer_commit = _commit_branch(
        repo, "task-consumer", {"src/render.py": _CONSUMER_V2}, "consumer v2"
    )
    queue = MergeQueue(repo, target_ref="HEAD")
    producer = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    )
    consumer = _phase2_contract(
        "consumer",
        base,
        depends_on=["producer"],
        write_scope=["src/render.py"],
        acceptance=["C2"],
    )
    queue.enqueue(producer, producer_commit)
    runner = _FakeAcceptanceRunner()
    await queue.process(runner)
    queue.enqueue(consumer, consumer_commit)
    await queue.process(runner)

    table = queue.summary()["rounds_table"]
    lines = table.splitlines()
    assert len(lines) == 4
    assert lines[0] == "| 轮次 | 候选组合 | 实际观察 | 调度器动作 |"
    assert lines[2].startswith("| 1 |")
    assert f"M@{base[:12]} + producer@{producer_commit[:12]}" in lines[2]
    assert "单元检查与集成检查通过" in lines[2]
    assert "记录已验收候选与证据" in lines[2]
    assert lines[3].startswith("| 2 |")
    assert f"M@{base[:12]} + producer@{producer_commit[:12]}" in lines[3]
    assert f"consumer@{consumer_commit[:12]}" in lines[3]
    assert "端到端 C2" in lines[3]
    assert "最小复现交给任务 consumer" in lines[3]

    escaped = render_rounds_table(
        [
            QueueRound(
                round=3,
                target_head=base,
                actual_observation="观察 a | b",
                scheduler_action="动作 c\nd",
            )
        ]
    )
    assert "观察 a \\| b" in escaped
    assert "动作 c d" in escaped


# ---------------------------------------------------------------------------
# 阶段 2 工具入口：task_contract_plan 与 merge_queue_*
# ---------------------------------------------------------------------------


def test_register_queue_tools_and_default_registry(tmp_path: Path) -> None:
    """阶段 2 工具注册：命名、只读标记、参数模型默认值与校验。"""
    registry = ToolRegistry(root=tmp_path)
    register_queue_tools(registry)
    assert [tool.name for tool in registry.list_tools()] == [
        "task_contract_plan",
        "merge_queue_submit",
        "merge_queue_process",
        "merge_queue_status",
        "merge_queue_deliver",
    ]
    expected_readonly = {
        "task_contract_plan": True,
        "merge_queue_status": True,
        "merge_queue_submit": False,
        "merge_queue_process": False,
        "merge_queue_deliver": False,
    }
    for name, readonly in expected_readonly.items():
        tool = registry.get(name)
        assert tool is not None
        assert tool.read_only is readonly

    contract_payload = {
        "task_id": "a",
        "goal": "g",
        "base_commit": "b",
        "contract": "execution-result-v2",
    }
    plan_args = TaskContractPlanArgs.model_validate({"contracts": [contract_payload]})
    assert plan_args.allow_missing_dependencies is False
    with pytest.raises(ValidationError):
        TaskContractPlanArgs.model_validate({"contracts": []})
    process_args = MergeQueueProcessArgs.model_validate({})
    assert process_args.retry_failed is False
    assert process_args.detail == "summary"
    assert process_args.acceptance_map is None
    with pytest.raises(ValidationError):
        MergeQueueProcessArgs.model_validate({"timeout_seconds": 0})
    deliver_args = MergeQueueDeliverArgs.model_validate({})
    assert deliver_args.merge_permission is False
    assert deliver_args.include_patch is True
    status_args = MergeQueueStatusArgs.model_validate({})
    assert status_args.detail == "summary"
    with pytest.raises(ValidationError):
        MergeQueueSubmitArgs.model_validate({})

    default_registry = build_default_registry(tmp_path)
    for name in expected_readonly:
        assert default_registry.get(name) is not None


async def test_queue_tool_handlers_plan_submit_status_process_and_deliver(
    tmp_path: Path,
) -> None:
    """工具入口串联：契约校验/分组、提交登记、查询、等待态处理与交付核对。"""
    repo, base = _init_queue_repo(tmp_path)
    consumer_commit = _commit_branch(
        repo, "task-consumer", {"src/render.py": _CONSUMER_V2}, "consumer v2"
    )
    registry = ToolRegistry(root=repo)
    register_queue_tools(registry)
    plan_tool = registry.get("task_contract_plan")
    submit_tool = registry.get("merge_queue_submit")
    process_tool = registry.get("merge_queue_process")
    status_tool = registry.get("merge_queue_status")
    deliver_tool = registry.get("merge_queue_deliver")
    assert plan_tool is not None
    assert submit_tool is not None
    assert process_tool is not None
    assert status_tool is not None
    assert deliver_tool is not None
    context = ToolContext(root=repo, spill_dir=tmp_path / "spill")
    producer_dict = _phase2_contract(
        "producer", base, write_scope=["src/executor.py"], acceptance=["C1"]
    ).to_dict()
    consumer_dict = _phase2_contract(
        "consumer",
        base,
        depends_on=["producer"],
        write_scope=["src/render.py"],
        acceptance=["C2"],
    ).to_dict()

    status_before = json.loads(await status_tool.handler(MergeQueueStatusArgs(), context))
    assert status_before["ok"] is True
    assert status_before["initialized"] is False
    assert "| 轮次 | 候选组合 | 实际观察 | 调度器动作 |" in status_before["rounds_table"]

    plan_payload = json.loads(
        await plan_tool.handler(
            TaskContractPlanArgs(contracts=[consumer_dict, producer_dict]), context
        )
    )
    assert plan_payload["ok"] is True
    assert plan_payload["order"] == ["producer", "consumer"]
    assert plan_payload["groups"] == [["producer"], ["consumer"]]
    assert plan_payload["missing_dependencies"] == {}
    missing_payload = json.loads(
        await plan_tool.handler(TaskContractPlanArgs(contracts=[consumer_dict]), context)
    )
    assert missing_payload["ok"] is False
    assert missing_payload["error"]["code"] == ERR_DEPENDENCY_MISSING

    submit_payload = json.loads(
        await submit_tool.handler(
            MergeQueueSubmitArgs(
                contract=consumer_dict,
                candidate_commit=consumer_commit,
                target_ref="HEAD",
            ),
            context,
        )
    )
    assert submit_payload["ok"] is True
    assert submit_payload["task_id"] == "consumer"
    assert submit_payload["state"] == "waiting"
    assert submit_payload["waiting_for"] == ["producer"]
    assert submit_payload["changed_files"] == ["src/render.py"]
    bad_submit = json.loads(
        await submit_tool.handler(
            MergeQueueSubmitArgs(contract=producer_dict, candidate_commit="0" * 40),
            context,
        )
    )
    assert bad_submit["ok"] is False
    assert bad_submit["error"]["code"] == "QUEUE_CANDIDATE_INVALID"

    status_waiting = json.loads(await status_tool.handler(MergeQueueStatusArgs(), context))
    assert status_waiting["initialized"] is True
    assert status_waiting["candidates"]["consumer"]["state"] == "waiting"
    assert status_waiting["candidates"]["consumer"]["waiting_for"] == ["producer"]

    process_waiting = json.loads(await process_tool.handler(MergeQueueProcessArgs(), context))
    assert process_waiting["ok"] is True
    assert process_waiting["passed"] is None
    assert process_waiting["rounds"] == []
    assert process_waiting["waiting"][0]["task_id"] == "consumer"
    assert "无验收轮次" in process_waiting["rounds_table"]

    deliver_blocked = json.loads(await deliver_tool.handler(MergeQueueDeliverArgs(), context))
    assert deliver_blocked["ok"] is True
    assert deliver_blocked["ready"] is False
    assert deliver_blocked["mode"] == "blocked"
    assert "没有已通过的候选" in deliver_blocked["message"]
