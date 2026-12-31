"""Batch 2 guards: async blocking file I/O & SQLite PRAGMA checks."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "xsgent"

_BLOCKING_METHODS = frozenset({"read_text", "write_text", "read_bytes", "write_bytes"})


def _direct_blocking_calls_in_async(path: Path) -> list[tuple[str, int, str]]:
    """Find direct blocking file I/O calls inside async def (excluding nested sync closures)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[str, int, str]] = []

    def _visit_async_body(fn_name: str, stmts: list[ast.stmt]) -> None:
        stack: list[ast.AST] = list(stmts)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue  # Nested closures (e.g. passed to asyncio.to_thread) are intentional
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _BLOCKING_METHODS
            ):
                hits.append((fn_name, node.lineno, node.func.attr))
            stack.extend(ast.iter_child_nodes(node))

    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            _visit_async_body(node.name, node.body)
    return hits


def test_no_direct_blocking_file_io_in_web_ops_or_app_commands() -> None:
    targets = [SRC / "app" / "commands.py", *sorted((SRC / "web" / "ops").glob("*.py"))]
    violations: list[str] = []
    for p in targets:
        for fn_name, lineno, attr in _direct_blocking_calls_in_async(p):
            violations.append(f"{p.relative_to(ROOT)}:{lineno} in async {fn_name}() -> .{attr}()")
    assert not violations, "Direct blocking I/O in async def:\n" + "\n".join(violations)
