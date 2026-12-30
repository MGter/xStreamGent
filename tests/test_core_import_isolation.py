"""PR-0 baseline import-isolation inventory and guards (loop-core-consolidation-PLAN.md).

In PR-0 this module freezes the observed static import edges to ``branch.engine``
and ``branch.router``. PR-3a breaks those edges and flips the xfailed guards to pass.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "xsgent"

_HEAVY_MODULES = (
    "xsgent.agent.branch.engine",
    "xsgent.agent.branch.router",
)


def _loaded_heavy_modules(import_stmt: str) -> list[str]:
    """Run ``import_stmt`` in a fresh Python process and return loaded heavy modules."""
    code = (
        f"{import_stmt}\n"
        "import json, sys\n"
        f"heavy = [m for m in {_HEAVY_MODULES!r} if m in sys.modules]\n"
        "print(json.dumps(heavy))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _static_heavy_imports(rel_path: str) -> list[tuple[int, str]]:
    """Return ``(lineno, module)`` pairs for top-level imports of heavy branch modules."""
    path = SRC / rel_path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[int, str]] = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            if any(
                node.module == target or node.module.endswith((".branch.engine", ".branch.router"))
                for target in ("xsgent.agent.branch.engine", "xsgent.agent.branch.router")
            ):
                hits.append((node.lineno, node.module))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _HEAVY_MODULES:
                    hits.append((node.lineno, alias.name))
    return hits


@pytest.mark.xfail(
    strict=True,
    reason="PR-3a pending: branch/__init__.py eagerly imports engine/router",
)
def test_pr0_branch_leaf_modules_never_load_engine_or_router() -> None:
    """Leaf model/schema modules must stay free of runtime engine/router imports."""
    for stmt in (
        "import xsgent.agent.branch.models",
        "import xsgent.agent.branch.schemas",
    ):
        assert _loaded_heavy_modules(stmt) == [], stmt


def test_pr0_static_heavy_import_inventory_is_bounded() -> None:
    """Freeze the known top-level heavy import sites so no new site sneaks in."""
    allowed_files = {
        "agent/loop.py",
        "agent/runtime_config.py",
        "app/commands.py",
        "app/turns.py",
    }
    observed: dict[str, list[tuple[int, str]]] = {}
    for py_file in sorted(SRC.rglob("*.py")):
        rel = py_file.relative_to(SRC).as_posix()
        if rel.startswith("agent/branch/"):
            continue
        hits = _static_heavy_imports(rel)
        if hits:
            observed[rel] = hits
    unexpected = set(observed) - allowed_files
    assert not unexpected, f"Unexpected top-level branch.engine/router imports: {unexpected}"
