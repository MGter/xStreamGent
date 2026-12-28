"""模块化内核契约、单向依赖边界（DAG）与 WorkspaceState 双正交状态测试。"""

from __future__ import annotations

import ast
import json
from pathlib import Path

from xsgent.agent.kernel import (
    AssembledContext,
    BudgetController,
    FileStamp,
    ReadRequest,
    WorkspaceState,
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
    assert len(py_files) >= 6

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


def test_workspace_state_separates_disk_valid_and_in_context(tmp_path: Path) -> None:
    """磁盘快照有效（disk_valid）与上下文可见（in_context）正交：缺一不可短路。"""
    a = tmp_path / "a.py"
    b = tmp_path / "b.py"
    a.write_text("a = 1\n", encoding="utf-8")
    b.write_text("\n".join(f"b{i} = {i}" for i in range(20)), encoding="utf-8")

    ws = WorkspaceState(root=tmp_path)
    req_a, stamp_a = ws.resolve_read_call("read_file", json.dumps({"path": "a.py"})) or (
        None,
        None,
    )
    req_b, stamp_b = ws.resolve_read_call("read_file", json.dumps({"path": "b.py"})) or (
        None,
        None,
    )
    assert req_a is not None and stamp_a is not None
    assert req_b is not None and stamp_b is not None

    ws.tracker.record(a, root=tmp_path, total_lines=1)
    ws.tracker.record(b, root=tmp_path, total_lines=20)
    ws.record_read_cache(req_a, stamp_a, "call_a", range_end=1, total_lines=1)
    ws.record_read_cache(req_b, stamp_b, "call_b", range_end=20, total_lines=20)

    # 1. 磁盘未改，但上下文已被压缩淘汰 -> disk_valid=True, in_context=False -> 禁止短路
    vis_evicted = ws.inspect_read_visibility(req_a, stamp_a, is_in_context=lambda _: False)
    assert vis_evicted.disk_valid is True
    assert vis_evicted.in_context is False
    assert vis_evicted.can_short_circuit is False
    assert not ws.inspect_read_visibility(
        req_a, stamp_a, is_in_context=lambda _: False
    ).can_short_circuit

    # 2. 写 a.py 仅失效 a.py，保留 b.py
    ws.invalidate_for_write_args(json.dumps({"path": "a.py"}))
    assert not ws.inspect_read_visibility(
        req_a, stamp_a, is_in_context=lambda _: True
    ).can_short_circuit

    sub_b = ReadRequest(resolved_path=req_b.resolved_path, offset=5, limit=5)
    vis_b = ws.inspect_read_visibility(sub_b, stamp_b, is_in_context=lambda _: True)
    assert vis_b.disk_valid is True
    assert vis_b.in_context is True
    assert vis_b.can_short_circuit is True
    assert vis_b.is_subrange is True
    assert vis_b.call_id == "call_b"

    # 3. 按 call_id 驱逐后不再命中
    ws.evict_call_ids(["call_b"])
    assert not ws.inspect_read_visibility(
        sub_b, stamp_b, is_in_context=lambda _: True
    ).can_short_circuit


def test_budget_controller_effort_decisions() -> None:
    """BudgetController 依据回合信号调频，不依赖文件账本或子代理 Session。"""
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
    assert FileStamp(mtime_ns=1, size=2).as_version() == (1, 2, None, None)
