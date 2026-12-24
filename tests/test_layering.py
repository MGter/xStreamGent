"""分层架构守卫测试（对照 0008）：禁止新增逆向跨层依赖，存量例外只减不增。"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "xsgent"

# 存量待迁移例外（0008 重构中）：web 层已完全清零对 cli/tui 的直接依赖。
_WEB_LEGACY_UI_IMPORTS: frozenset[str] = frozenset()


def _imports_in_file(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def _iter_py(subdir: str) -> list[tuple[str, Path]]:
    base = SRC_ROOT / subdir
    if not base.is_dir():
        return []
    return [
        (p.relative_to(SRC_ROOT).as_posix(), p)
        for p in sorted(base.rglob("*.py"))
        if "__pycache__" not in p.parts
    ]


def _matches_prefix(mod: str, prefixes: tuple[str, ...]) -> bool:
    return any(mod == pf or mod.startswith(f"{pf}.") for pf in prefixes)


def test_agent_does_not_import_upper_layers() -> None:
    """核心 agent 层不得反向依赖 app / cli / tui / web / extensions。"""
    forbidden = ("xsgent.app", "xsgent.cli", "xsgent.tui", "xsgent.web", "xsgent.extensions")
    violations: list[str] = []
    for rel, path in _iter_py("agent"):
        for mod in _imports_in_file(path):
            if _matches_prefix(mod, forbidden):
                violations.append(f"{rel} -> {mod}")
    assert not violations, "agent 层出现逆向依赖：\n" + "\n".join(violations)


def test_app_does_not_import_ui_layers() -> None:
    """app 层不得反向依赖 cli / tui / web / textual。"""
    forbidden = ("xsgent.cli", "xsgent.tui", "xsgent.web", "textual")
    violations: list[str] = []
    for rel, path in _iter_py("app"):
        for mod in _imports_in_file(path):
            if _matches_prefix(mod, forbidden):
                violations.append(f"{rel} -> {mod}")
    assert not violations, "app 层出现逆向依赖：\n" + "\n".join(violations)


def test_web_does_not_add_new_cli_or_tui_dependencies() -> None:
    """web 层除存量白名单文件外，不得新增对 cli / tui 的直接依赖。"""
    forbidden = ("xsgent.cli", "xsgent.tui")
    violations: list[str] = []
    for rel, path in _iter_py("web"):
        if rel in _WEB_LEGACY_UI_IMPORTS:
            continue
        for mod in _imports_in_file(path):
            if _matches_prefix(mod, forbidden):
                violations.append(f"{rel} -> {mod}")
    assert not violations, "web 层出现新增 cli/tui 依赖：\n" + "\n".join(violations)


def test_web_imports_do_not_load_textual() -> None:
    """在全新进程中导入 web.hub 与 web.transcript 时不得触发 textual 加载。"""
    script = (
        "import sys; "
        "import xsgent.web.hub; "
        "import xsgent.web.transcript; "
        "assert 'textual' not in sys.modules, 'textual was unexpectedly imported'; "
        "assert 'xsgent.cli' not in sys.modules, 'xsgent.cli was unexpectedly imported'; "
        "assert not any(m == 'xsgent.tui' or m.startswith('xsgent.tui.') for m in sys.modules), "
        "'xsgent.tui was unexpectedly imported'"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
