"""Git 感知的静态 AST 反向依赖选测引擎（设计 0031 §4.2）。

位于 L1 ``agent/verification/`` 层：仅依赖标准库做文件系统读取与 AST 导入解析，
不调用 ``git`` 子进程，不反向依赖 L2/L3。
"""

from __future__ import annotations

import ast
import contextlib
import json
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from xsgent.agent.verification.protocol import VerificationContext

IMPACT_CACHE_VERSION = 1
IMPACT_CACHE_FILENAME = "xsgent-impact-cache.json"
HIGH_COVERAGE_RATIO = 0.60
HIGH_COVERAGE_MIN_TESTS = 10

GLOBAL_FALLBACK_FILES: frozenset[str] = frozenset(
    {
        "tests/conftest.py",
        "pyproject.toml",
        "uv.lock",
        "src/xsgent/__init__.py",
        "src/xsgent/paths.py",
    }
)


@dataclass(frozen=True)
class ImpactPlan:
    """一次 pytest 选测计算结果。"""

    mode: Literal["targeted", "full"]
    targets: tuple[str, ...]
    reasons: tuple[str, ...] = ()
    fallback_reason: str | None = None
    total_test_files: int = 0


def _norm_rel(path: str) -> str:
    return path.strip().replace("\\", "/").lstrip("./")


def _looks_like_test(rel: str) -> bool:
    name = Path(rel).name
    return rel.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _resolve_git_dir(root: Path) -> Path | None:
    """解析仓库（含 git worktree）对应的 gitdir；非 git 仓库返回 None。"""
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        with contextlib.suppress(OSError):
            first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()
            if first and first[0].startswith("gitdir:"):
                raw = first[0].split(":", 1)[1].strip()
                target = Path(raw)
                if not target.is_absolute():
                    target = (root / target).resolve()
                if target.is_dir():
                    return target
    return None


def _cache_path(root: Path) -> Path | None:
    git_dir = _resolve_git_dir(root)
    return (git_dir / IMPACT_CACHE_FILENAME) if git_dir is not None else None


def _file_to_module(rel: str) -> str | None:
    """将相对路径转为 Python 模块名（支持 ``src/<pkg>/...`` 与根级包）。"""
    if not rel.endswith(".py"):
        return None
    parts = list(Path(rel).with_suffix("").parts)
    if not parts:
        return None
    if parts[0] == "src" and len(parts) >= 2:
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return None
    return ".".join(parts)


def _extract_imports(source: str, module_name: str | None, is_package: bool) -> list[str]:
    """用 AST 提取文件依赖的模块名集合（含相对导入规范化）。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    pkg_parts: list[str] = []
    if module_name:
        parts = module_name.split(".")
        pkg_parts = parts if is_package else parts[:-1]

    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name.strip()
                if not name:
                    continue
                found.add(name)
                segs = name.split(".")
                for i in range(1, len(segs)):
                    found.add(".".join(segs[:i]))
        elif isinstance(node, ast.ImportFrom):
            base: str | None = None
            if node.level == 0:
                base = (node.module or "").strip() or None
            else:
                # level=1 表示当前包，level=2 表示父包
                trim = node.level - 1
                if trim <= len(pkg_parts):
                    prefix = pkg_parts[: len(pkg_parts) - trim] if trim else list(pkg_parts)
                    if node.module:
                        prefix.extend(node.module.split("."))
                    if prefix:
                        base = ".".join(prefix)
            if not base:
                continue
            found.add(base)
            segs = base.split(".")
            for i in range(1, len(segs)):
                found.add(".".join(segs[:i]))
            for alias in node.names:
                if alias.name and alias.name != "*":
                    found.add(f"{base}.{alias.name}")
    return sorted(found)


def _load_cache(path: Path | None) -> dict[str, dict[str, object]]:
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict) or raw.get("version") != IMPACT_CACHE_VERSION:
        return {}
    files = raw.get("files")
    return files if isinstance(files, dict) else {}


def _save_cache(path: Path | None, entries: dict[str, dict[str, object]]) -> None:
    if path is None:
        return
    payload = {"version": IMPACT_CACHE_VERSION, "files": entries}
    tmp = path.with_suffix(".json.tmp")
    with contextlib.suppress(OSError):
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)


def _collect_python_files(root: Path) -> list[str]:
    rels: list[str] = []
    for sub in ("src", "tests"):
        base = root / sub
        if not base.is_dir():
            continue
        for file in base.rglob("*.py"):
            if "__pycache__" in file.parts:
                continue
            with contextlib.suppress(ValueError):
                rels.append(file.relative_to(root).as_posix())
    return sorted(rels)


def build_reverse_import_graph(
    root: Path,
) -> tuple[dict[str, set[str]], dict[str, str], list[str]]:
    """构建 ``imported_module -> set[importer_rel]`` 反向依赖图，带增量文件缓存。

    返回 ``(reverse_graph, rel_to_module, all_test_files)``。
    """
    cache_file = _cache_path(root)
    old_cache = _load_cache(cache_file)
    new_cache: dict[str, dict[str, object]] = {}
    cache_dirty = False

    py_files = _collect_python_files(root)
    reverse_graph: dict[str, set[str]] = {}
    rel_to_module: dict[str, str] = {}
    all_test_files: list[str] = []

    for rel in py_files:
        abs_path = root / rel
        if _looks_like_test(rel):
            all_test_files.append(rel)
        mod_name = _file_to_module(rel)
        if mod_name:
            rel_to_module[rel] = mod_name

        try:
            st = abs_path.stat()
        except OSError:
            continue

        cached = old_cache.get(rel)
        imports: list[str] | None = None
        cached_imports = cached.get("imports") if isinstance(cached, dict) else None
        if (
            isinstance(cached, dict)
            and cached.get("mtime_ns") == st.st_mtime_ns
            and cached.get("size") == st.st_size
            and isinstance(cached_imports, list)
        ):
            imports = [str(item) for item in cached_imports]
        else:
            cache_dirty = True
            try:
                source = abs_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                imports = []
            else:
                imports = _extract_imports(
                    source,
                    mod_name,
                    is_package=(abs_path.name == "__init__.py"),
                )

        new_cache[rel] = {
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "imports": imports,
        }
        for imp in imports:
            reverse_graph.setdefault(imp, set()).add(rel)

    if cache_dirty or len(new_cache) != len(old_cache):
        _save_cache(cache_file, new_cache)

    return reverse_graph, rel_to_module, all_test_files


def _apply_asset_rules(
    root: Path,
    changed: tuple[str, ...],
    selected: set[str],
    reasons: list[str],
) -> None:
    """静态资源、TUI、evals 与架构守卫的显式映射规则。"""
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return

    web_static_hit = any(rel.startswith("src/xsgent/web/static/") for rel in changed)
    if web_static_hit:
        for p in sorted(tests_dir.glob("test_web*.py")):
            selected.add(f"tests/{p.name}")
        for extra in ("tests/test_mobile_swipe_js.py", "tests/test_session_tree_js.py"):
            if (root / extra).is_file():
                selected.add(extra)
        reasons.append("asset:web_static")

    if any(rel.startswith("src/xsgent/tui/") for rel in changed):
        if (root / "tests/test_tui_commands.py").is_file():
            selected.add("tests/test_tui_commands.py")
        reasons.append("asset:tui")

    if any(rel.startswith("evals/") and rel.endswith(".py") for rel in changed):
        for extra in ("tests/test_evals.py", "tests/test_paired_benchmark.py"):
            if (root / extra).is_file():
                selected.add(extra)
        reasons.append("asset:evals")

    if (
        any(rel.startswith("src/xsgent/") and rel.endswith(".py") for rel in changed)
        and (root / "tests/test_layering.py").is_file()
    ):
        selected.add("tests/test_layering.py")
        reasons.append("guard:layering")


def _merge_module_guards(
    root: Path,
    changed: tuple[str, ...],
    module_paths: Mapping[str, str],
    module_guards: Mapping[str, tuple[str, ...]],
    shared_core_modules: frozenset[str],
    selected: set[str],
    reasons: list[str],
) -> None:
    """当改动命中 module-map.toml 中共享核心模块路径时，强制并入其 guards。"""
    for name, mod_path in module_paths.items():
        if shared_core_modules and name not in shared_core_modules:
            continue
        prefix = _norm_rel(mod_path).rstrip("/")
        if not prefix:
            continue
        hit = any(rel == prefix or rel.startswith(prefix + "/") for rel in changed)
        if not hit:
            continue
        guards = module_guards.get(name, ())
        added = False
        for guard in guards:
            norm_g = _norm_rel(guard)
            if (root / norm_g).exists():
                selected.add(norm_g)
                added = True
        if added:
            reasons.append(f"shared_core:{name}")


def resolve_impact_plan(context: VerificationContext) -> ImpactPlan:
    """根据 scope、Git 改动列表与静态 AST 反向依赖图计算本次 pytest 选测计划。"""
    root = context.root
    args = context.args
    tests_dir = root / "tests"

    if args.scope == "all":
        if not tests_dir.is_dir():
            return ImpactPlan(mode="full", targets=(), reasons=("scope:all",))
        all_tests = [
            p.relative_to(root).as_posix()
            for p in tests_dir.rglob("*.py")
            if _looks_like_test(p.relative_to(root).as_posix())
        ]
        return ImpactPlan(
            mode="full",
            targets=("tests",),
            reasons=("scope:all",),
            total_test_files=len(all_tests),
        )

    if args.scope == "module":
        selected_mod: list[str] = []
        seen: set[str] = set()
        for name in args.modules:
            guards = context.module_guards.get(name, ())
            matched_guard = False
            for guard in guards:
                norm_g = _norm_rel(guard)
                if norm_g not in seen and (root / norm_g).exists():
                    seen.add(norm_g)
                    selected_mod.append(norm_g)
                    matched_guard = True
            if not matched_guard:
                rel = context.module_paths.get(name)
                if rel:
                    norm_r = _norm_rel(rel)
                    if norm_r not in seen and (root / norm_r).exists():
                        seen.add(norm_r)
                        selected_mod.append(norm_r)
        return ImpactPlan(
            mode="targeted",
            targets=tuple(selected_mod),
            reasons=tuple(f"module:{m}" for m in args.modules),
        )

    # scope == "changed"
    changed = tuple(_norm_rel(p) for p in context.changed_files if _norm_rel(p))
    if not changed:
        if tests_dir.is_dir():
            return ImpactPlan(
                mode="full",
                targets=("tests",),
                fallback_reason="no_changed_files",
            )
        return ImpactPlan(mode="full", targets=(), fallback_reason="no_tests_dir")

    for rel in changed:
        if rel in GLOBAL_FALLBACK_FILES:
            return ImpactPlan(
                mode="full",
                targets=("tests",) if tests_dir.is_dir() else (),
                fallback_reason=f"global_file:{rel}",
            )

    reverse_graph, rel_to_module, all_test_files = build_reverse_import_graph(root)
    total_tests = len(all_test_files)
    selected: set[str] = set()
    reasons: list[str] = []

    # 1. 直接改动的测试文件
    direct_tests = [rel for rel in changed if _looks_like_test(rel) and (root / rel).is_file()]
    if direct_tests:
        selected.update(direct_tests)
        reasons.append(f"direct_tests:{len(direct_tests)}")

    # 2. AST 反向依赖 BFS
    seed_modules: deque[str] = deque()
    visited_modules: set[str] = set()
    for rel in changed:
        if not rel.endswith(".py") or _looks_like_test(rel):
            continue
        mod = rel_to_module.get(rel) or _file_to_module(rel)
        if mod and mod not in visited_modules:
            visited_modules.add(mod)
            seed_modules.append(mod)

    ast_hits: set[str] = set()
    while seed_modules:
        mod = seed_modules.popleft()
        for dependent_rel in reverse_graph.get(mod, ()):
            if _looks_like_test(dependent_rel) and (root / dependent_rel).is_file():
                ast_hits.add(dependent_rel)
            else:
                dep_mod = rel_to_module.get(dependent_rel)
                if dep_mod and dep_mod not in visited_modules:
                    visited_modules.add(dep_mod)
                    seed_modules.append(dep_mod)

    if ast_hits:
        selected.update(ast_hits)
        reasons.append(f"ast_impact:{len(ast_hits)}")

    # 3. 共享核心模块 guards 合并
    _merge_module_guards(
        root,
        changed,
        context.module_paths,
        context.module_guards,
        context.shared_core_modules,
        selected,
        reasons,
    )

    # 4. 静态资源与架构守卫规则
    _apply_asset_rules(root, changed, selected, reasons)

    # 5. fail-closed 兜底：无命中测试时退回全量
    if not selected:
        return ImpactPlan(
            mode="full",
            targets=("tests",) if tests_dir.is_dir() else (),
            fallback_reason="no_direct_mapping",
            total_test_files=total_tests,
        )

    # 6. 高覆盖率自动升级全量
    if (
        tests_dir.is_dir()
        and total_tests >= HIGH_COVERAGE_MIN_TESTS
        and (len(selected) / total_tests) > HIGH_COVERAGE_RATIO
    ):
        return ImpactPlan(
            mode="full",
            targets=("tests",),
            reasons=tuple(reasons),
            fallback_reason=f"high_coverage:{len(selected)}/{total_tests}",
            total_test_files=total_tests,
        )

    return ImpactPlan(
        mode="targeted",
        targets=tuple(sorted(selected)),
        reasons=tuple(reasons),
        total_test_files=total_tests,
    )
