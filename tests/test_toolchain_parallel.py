"""工具链阶段 2「并行集成」测试：任务契约、隔离检查、本地合并队列与工具入口。

所有 git 操作都在 ``tmp_path`` 的临时仓库里完成，不依赖网络、真实等待或主工作区。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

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
