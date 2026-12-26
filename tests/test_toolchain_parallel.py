"""工具链阶段 2「并行集成」测试：任务契约、隔离检查、本地合并队列与工具入口。

所有 git 操作都在 ``tmp_path`` 的临时仓库里完成，不依赖网络、真实等待或主工作区。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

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
