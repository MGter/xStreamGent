"""PR-3a import-isolation guards (loop-core-consolidation-PLAN.md).

Verifies that importing lightweight branch leaf modules, ``runtime_config``,
``loop``, ``app.commands``, and ``app.turns`` never eagerly loads
``branch.engine`` or ``branch.router`` in a fresh Python process, while explicit
imports of ``BranchEngine`` / ``SignalRouter`` continue to work.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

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


def test_pr3a_regular_entries_never_load_engine_or_router() -> None:
    """Leaf modules, runtime_config, loop, and app entries must stay isolated."""
    for stmt in (
        "import xsgent.agent.branch.models",
        "import xsgent.agent.branch.schemas",
        "import xsgent.agent.runtime_config",
        "import xsgent.agent.loop",
        "import xsgent.app.commands",
        "import xsgent.app.turns",
    ):
        assert _loaded_heavy_modules(stmt) == [], stmt


def test_pr3a_explicit_lazy_exports_still_resolve() -> None:
    """Lazy PEP 562 exports from xsgent.agent.branch remain directly importable."""
    from xsgent.agent.branch import BranchEngine, SignalRouter

    assert BranchEngine is not None
    assert SignalRouter is not None


def test_pr3a_no_static_top_level_heavy_imports_outside_branch_pkg() -> None:
    """No module outside src/xsgent/agent/branch/ may statically import engine/router."""
    observed: dict[str, list[tuple[int, str]]] = {}
    for py_file in sorted(SRC.rglob("*.py")):
        rel = py_file.relative_to(SRC).as_posix()
        if rel.startswith("agent/branch/"):
            continue
        hits = _static_heavy_imports(rel)
        if hits:
            observed[rel] = hits
    assert not observed, f"Unexpected top-level branch.engine/router imports: {observed}"
