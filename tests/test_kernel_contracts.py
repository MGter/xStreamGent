"""内核架构契约、单向依赖边界（DAG）与核心子系统实现测试。"""

from __future__ import annotations

import ast
import json
from pathlib import Path

from xsgent.agent.kernel import (
    AssembledContext,
    BudgetController,
    BudgetControllerProtocol,
    ContextPipeline,
    ContextPipelineProtocol,
    FileStamp,
    ReadRequest,
    WorkspaceVFS,
    WorkspaceVFSProtocol,
)

FORBIDDEN_IMPORT_PREFIXES = (
    "xsgent.agent.loop",
    "xsgent.web",
    "xsgent.cli",
)


def test_kernel_package_respects_dag_import_boundary() -> None:
    """src/xsgent/agent/kernel/ 下任何模块严禁反向导入 loop/web/cli。"""
    kernel_dir = Path(__file__).resolve().parents[1] / "src" / "xsgent" / "agent" / "kernel"
    assert kernel_dir.is_dir()
    py_files = sorted(kernel_dir.rglob("*.py"))
    assert len(py_files) >= 5

    violations: list[str] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(FORBIDDEN_IMPORT_PREFIXES):
                        violations.append(f"{py_file.name}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith(FORBIDDEN_IMPORT_PREFIXES):
                    violations.append(f"{py_file.name}:{node.lineno} imports from {mod}")
    assert violations == [], f"Kernel DAG boundary violated: {violations}"


def test_subsystems_conform_to_runtime_protocols(tmp_path: Path) -> None:
    """WorkspaceVFS / ContextPipeline / BudgetController 均满足运行时 Protocol 契约。"""
    vfs = WorkspaceVFS(root=tmp_path)
    pipeline = ContextPipeline(rolling_keep_recent_tools=4)
    budget = BudgetController()

    assert isinstance(vfs, WorkspaceVFSProtocol)
    assert isinstance(pipeline, ContextPipelineProtocol)
    assert isinstance(budget, BudgetControllerProtocol)


def test_workspace_vfs_subrange_hit_and_scoped_invalidation(tmp_path: Path) -> None:
    """WorkspaceVFS 支持子范围覆盖命中、路径级写失效与按 call_id 驱逐。"""
    a = tmp_path / "a.py"
    b = tmp_path / "b.py"
    a.write_text("a = 1\n", encoding="utf-8")
    b.write_text("\n".join(f"b{i} = {i}" for i in range(20)), encoding="utf-8")

    vfs = WorkspaceVFS(root=tmp_path)
    req_a, stamp_a = vfs.resolve_read_call("read_file", json.dumps({"path": "a.py"})) or (
        None,
        None,
    )
    req_b, stamp_b = vfs.resolve_read_call("read_file", json.dumps({"path": "b.py"})) or (
        None,
        None,
    )
    assert req_a is not None and stamp_a is not None
    assert req_b is not None and stamp_b is not None

    vfs.record_read_cache(req_a, stamp_a, "call_a")
    vfs.record_read_cache(req_b, stamp_b, "call_b")

    # 写 a.py 仅失效 a.py，保留 b.py
    vfs.invalidate_for_write_args(json.dumps({"path": "a.py"}))
    assert vfs.lookup_read_cache(req_a, stamp_a, is_result_live=lambda _: True) is None

    sub_b = ReadRequest(resolved_path=req_b.resolved_path, offset=5, limit=5)
    hit_b = vfs.lookup_read_cache(sub_b, stamp_b, is_result_live=lambda _: True)
    assert hit_b is not None
    assert hit_b.call_id == "call_b"
    assert hit_b.is_subrange is True

    # 按 call_id 驱逐后不再命中
    vfs.evict_call_ids(["call_b"])
    assert vfs.lookup_read_cache(sub_b, stamp_b, is_result_live=lambda _: True) is None


def test_budget_controller_and_context_pipeline_contract() -> None:
    """BudgetController 与 ContextPipeline 独立运行时遵循契约。"""
    budget = BudgetController()
    budget.reset_turn(prompt_chars=40)
    d0 = budget.select_effort("high", budget.build_step_signals(phase="locate", step=1))
    assert d0.direction == "down" and d0.chosen_effort == "medium"

    budget.record_tool_outcome("run_command", failed=True)
    budget.record_tool_outcome("run_command", failed=True)
    d1 = budget.select_effort("low", budget.build_step_signals(phase="work", step=2))
    assert d1.direction == "up" and d1.chosen_effort == "high"

    rolling_only = AssembledContext(
        messages=[],
        shortened_tool_messages=2,
        rolling_compacted_tools=2,
        compacted_tool_call_ids=("c1", "c2"),
    )
    assert rolling_only.hard_trimmed is False
    assert rolling_only.was_trimmed is True
    assert FileStamp(mtime_ns=1, size=2).as_pair() == (1, 2)
