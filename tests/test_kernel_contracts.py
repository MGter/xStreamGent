"""内核架构契约与单向依赖边界（DAG）守护测试。"""

from __future__ import annotations

import ast
from pathlib import Path

from xsgent.agent.kernel.contracts import AssembledContext, FileStamp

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
    assert py_files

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


def test_assembled_context_trim_flags() -> None:
    """验证硬裁剪与滚动压缩的边界标记互斥逻辑。"""
    rolling_only = AssembledContext(
        messages=[],
        shortened_tool_messages=2,
        rolling_compacted_tools=2,
        compacted_tool_call_ids=("c1", "c2"),
    )
    assert rolling_only.hard_trimmed is False
    assert rolling_only.was_trimmed is True

    hard = AssembledContext(
        messages=[],
        shortened_tool_messages=3,
        rolling_compacted_tools=2,
    )
    assert hard.hard_trimmed is True
    assert hard.was_trimmed is True

    stamp = FileStamp(mtime_ns=123, size=456)
    assert stamp.as_pair() == (123, 456)
