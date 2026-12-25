"""分层架构守卫测试（对照 0008）：禁止新增逆向跨层依赖与跨模块私有导入，存量白名单只减不增。"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "xsgent"

# 存量待迁移例外（0008 重构中）：web 层已完全清零对 cli/tui 的直接依赖。
_WEB_LEGACY_UI_IMPORTS: frozenset[str] = frozenset()

# 0008 §3 模块前缀 → 层号（service/ 为独立 HTTP 练习服务，不纳入 L0–L4）。
LAYER: tuple[tuple[str, int], ...] = (
    ("xsgent.paths", 0),
    ("xsgent.winconsole", 0),
    ("xsgent.config", 0),
    ("xsgent.persona", 0),
    ("xsgent.identity", 0),
    ("xsgent.llm", 0),
    ("xsgent.model_catalog", 0),
    ("xsgent.logs", 0),
    ("xsgent.errors", 0),
    ("xsgent.status", 0),
    ("xsgent.attachments", 0),
    ("xsgent.protocols", 0),
    ("xsgent.agent", 1),
    ("xsgent.prompt", 1),
    ("xsgent.project_context", 1),
    ("xsgent.extensions", 2),
    ("xsgent.remote", 2),
    ("xsgent.terminal", 2),
    ("xsgent.app", 3),
    ("xsgent.render", 3),
    ("xsgent.cli", 4),
    ("xsgent.tui", 4),
    ("xsgent.web", 4),
    ("xsgent.desktop", 4),
)

# R1 存量白名单（只减不增：条目消失必须同步删除）。
KNOWN_R1_DEBT: frozenset[tuple[str, str]] = frozenset(
    {
        ("model_catalog.py", "xsgent.agent.compaction"),
    }
)

# R3 前端横向依赖存量白名单（已清零）。
KNOWN_R3_DEBT: frozenset[tuple[str, str]] = frozenset()

# R4 跨模块私有符号导入存量白名单（只减不增：条目消失必须同步删除）。
KNOWN_R4_DEBT: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("agent/background.py", "xsgent.agent.tools", "_terminate_process_tree"),
        ("agent/loop.py", "xsgent.agent.tools", "_CURRENT_BG_EXIT"),
        ("agent/loop.py", "xsgent.agent.tools", "_CURRENT_TELEMETRY"),
        ("agent/loop.py", "xsgent.agent.worktrees", "_format_worktree_list"),
        ("agent/ssh_tool.py", "xsgent.agent.tools", "_combine_output"),
        ("agent/ssh_tool.py", "xsgent.agent.tools", "_compact_command_output"),
        ("agent/ssh_tool.py", "xsgent.agent.tools", "_decode"),
        ("agent/ssh_tool.py", "xsgent.agent.tools", "_restore_windows_labels"),
        ("agent/ssh_tool.py", "xsgent.agent.tools", "_spawn_options"),
        ("agent/ssh_tool.py", "xsgent.agent.tools", "_terminate_process_tree"),
        ("agent/syntax_check.py", "xsgent.agent.symbols.languages", "_parser"),
        ("app/view/formatting.py", "xsgent.agent.tools", "_apply_edit"),
        ("cli.py", "xsgent.agent.worktrees", "_format_worktree_list"),
    }
)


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


def _iter_py(subdir: str = "") -> list[tuple[str, Path]]:
    base = SRC_ROOT / subdir if subdir else SRC_ROOT
    if not base.is_dir():
        return []
    return [
        (p.relative_to(SRC_ROOT).as_posix(), p)
        for p in sorted(base.rglob("*.py"))
        if "__pycache__" not in p.parts
    ]


def _matches_prefix(mod: str, prefixes: tuple[str, ...]) -> bool:
    return any(mod == pf or mod.startswith(f"{pf}.") for pf in prefixes)


def _layer_of(mod: str) -> int | None:
    if mod == "xsgent":
        return 0
    for prefix, level in LAYER:
        if mod == prefix or mod.startswith(f"{prefix}."):
            return level
    return None


def _file_module(rel: str) -> str:
    stem = rel[:-3].replace("/", ".")
    if stem.endswith(".__init__"):
        prefix = stem[:-9]
        return f"xsgent.{prefix}" if prefix != "__init__" else "xsgent"
    return f"xsgent.{stem}"


def _scan_all_rules() -> tuple[
    set[tuple[str, str]],
    set[tuple[str, str]],
    set[tuple[str, str, str]],
]:
    """扫描全仓（含函数体内延迟导入与 TYPE_CHECKING 分支），返回 (R1, R3, R4) 命中集合。"""
    r1: set[tuple[str, str]] = set()
    r3: set[tuple[str, str]] = set()
    r4: set[tuple[str, str, str]] = set()

    for rel, path in _iter_py():
        src_mod = _file_module(rel)
        src_level = _layer_of(src_mod)
        if src_level is None:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
                if node.module.startswith("xsgent"):
                    for alias in node.names:
                        name = alias.name
                        if name.startswith("_") and not (
                            name.startswith("__") and name.endswith("__")
                        ):
                            r4.add((rel, node.module, name))
            else:
                continue

            for mod in mods:
                if not mod.startswith("xsgent"):
                    continue
                dst_level = _layer_of(mod)
                if dst_level is not None and dst_level > src_level:
                    r1.add((rel, mod))
                is_tui = _matches_prefix(src_mod, ("xsgent.tui",))
                is_web = _matches_prefix(src_mod, ("xsgent.web",))
                if is_tui and _matches_prefix(mod, ("xsgent.web", "xsgent.cli", "xsgent.desktop")):
                    r3.add((rel, mod))
                if is_web and _matches_prefix(mod, ("xsgent.tui", "xsgent.cli", "xsgent.desktop")):
                    r3.add((rel, mod))

    return r1, r3, r4


def test_agent_does_not_import_upper_layers() -> None:
    """核心 agent 层不得反向依赖 app / cli / tui / web / extensions / remote。"""
    forbidden = (
        "xsgent.app",
        "xsgent.cli",
        "xsgent.tui",
        "xsgent.web",
        "xsgent.extensions",
        "xsgent.remote",
    )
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


def test_layering_r1_no_upward_imports() -> None:
    """R1：全仓不得新增向上层依赖，且存量白名单条目必须仍然存在（只减不增）。"""
    found, _, _ = _scan_all_rules()
    new_violations = sorted(found - KNOWN_R1_DEBT)
    stale_debt = sorted(KNOWN_R1_DEBT - found)
    assert not new_violations, "发现新增 R1 向上依赖：\n" + "\n".join(
        f"{rel} -> {mod}" for rel, mod in new_violations
    )
    assert not stale_debt, "以下 KNOWN_R1_DEBT 已不存在，请从白名单删除：\n" + "\n".join(
        f"{rel} -> {mod}" for rel, mod in stale_debt
    )


def test_layering_r3_no_lateral_frontend_imports() -> None:
    """R3：tui 与 web 不得互相依赖，也不得依赖 cli。"""
    _, found, _ = _scan_all_rules()
    new_violations = sorted(found - KNOWN_R3_DEBT)
    stale_debt = sorted(KNOWN_R3_DEBT - found)
    assert not new_violations, "发现新增 R3 前端横向依赖：\n" + "\n".join(
        f"{rel} -> {mod}" for rel, mod in new_violations
    )
    assert not stale_debt, "以下 KNOWN_R3_DEBT 已不存在，请从白名单删除：\n" + "\n".join(
        f"{rel} -> {mod}" for rel, mod in stale_debt
    )


def test_layering_r4_no_new_cross_module_private_imports() -> None:
    """R4：禁止新增跨模块导入下划线私有符号，且白名单条目必须仍然存在（只减不增）。"""
    _, _, found = _scan_all_rules()
    new_violations = sorted(found - KNOWN_R4_DEBT)
    stale_debt = sorted(KNOWN_R4_DEBT - found)
    assert not new_violations, "发现新增 R4 跨模块私有导入：\n" + "\n".join(
        f"{rel}: from {mod} import {name}" for rel, mod, name in new_violations
    )
    assert not stale_debt, "以下 KNOWN_R4_DEBT 已不存在，请从白名单删除：\n" + "\n".join(
        f"{rel}: from {mod} import {name}" for rel, mod, name in stale_debt
    )


def test_config_persona_cycle_broken() -> None:
    """config.py 与 persona.py 不再循环依赖：persona 只运行时依赖 paths.py。"""
    persona_imports = _imports_in_file(SRC_ROOT / "persona.py")
    assert "xsgent.paths" in persona_imports
    tree = ast.parse((SRC_ROOT / "persona.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "xsgent.config":
            raise AssertionError("persona.py 顶层不得再导入 xsgent.config")
