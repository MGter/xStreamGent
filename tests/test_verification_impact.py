"""设计 0031：Git 感知的静态 AST 反向依赖选测、xdist 并行与验证入口测试。"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from xsgent.agent.verification import (
    CompletedExecution,
    VerificationContext,
    VerificationReport,
    VerificationStatus,
    VerifyArgs,
    make_environment,
    make_report,
    resolve_impact_plan,
    run_adapters,
)
from xsgent.agent.verification.impact import IMPACT_CACHE_FILENAME
from xsgent.agent.verification.pyright_adapter import PyrightAdapter
from xsgent.agent.verification.pytest_adapter import PytestAdapter
from xsgent.app.verification import build_arg_parser, collect_changed_files


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _make_sample_project(tmp_path: Path) -> Path:
    _write(tmp_path, "src/xsgent/__init__.py", "")
    _write(tmp_path, "src/xsgent/core/__init__.py", "")
    _write(tmp_path, "src/xsgent/core/leaf.py", "def value() -> int:\n    return 1\n")
    _write(
        tmp_path,
        "src/xsgent/core/mid.py",
        "from .leaf import value\n\ndef doubled() -> int:\n    return value() * 2\n",
    )
    _write(
        tmp_path,
        "src/xsgent/other.py",
        "def noop() -> None:\n    pass\n",
    )
    _write(
        tmp_path,
        "tests/test_mid.py",
        "from xsgent.core.mid import doubled\n\n"
        "def test_doubled() -> None:\n    assert doubled() == 2\n",
    )
    _write(
        tmp_path,
        "tests/test_other.py",
        "from xsgent.other import noop\n\ndef test_noop() -> None:\n    noop()\n",
    )
    _write(tmp_path, "tests/test_layering.py", "def test_layering() -> None:\n    assert True\n")
    return tmp_path


def test_impact_transitive_ast_reverse_bfs_and_layering_guard(tmp_path: Path) -> None:
    """修改底层模块时，能沿相对导入与绝对导入传递命中下游测试并附带 test_layering.py。"""
    root = _make_sample_project(tmp_path)
    ctx = VerificationContext(
        root=root,
        args=VerifyArgs(level="L3", scope="changed"),
        changed_files=("src/xsgent/core/leaf.py",),
    )
    plan = resolve_impact_plan(ctx)
    assert plan.mode == "targeted"
    assert plan.targets == ("tests/test_layering.py", "tests/test_mid.py")
    assert "tests/test_other.py" not in plan.targets


def test_impact_global_fallback_files_force_full(tmp_path: Path) -> None:
    """修改 tests/conftest.py 或 pyproject.toml 时 fail-closed 升级为全量测试。"""
    root = _make_sample_project(tmp_path)
    _write(root, "tests/conftest.py", "")
    ctx = VerificationContext(
        root=root,
        args=VerifyArgs(level="L3", scope="changed"),
        changed_files=("tests/conftest.py",),
    )
    plan = resolve_impact_plan(ctx)
    assert plan.mode == "full"
    assert plan.targets == ("tests",)
    assert plan.fallback_reason == "global_file:tests/conftest.py"


def test_impact_module_scope_uses_guards_and_shared_core_merges(tmp_path: Path) -> None:
    """scope=module 直接使用 module_guards；changed 命中 shared_core 时强制并入 guards。"""
    root = _make_sample_project(tmp_path)
    ctx_mod = VerificationContext(
        root=root,
        args=VerifyArgs(level="L3", scope="module", modules=("core_mod",)),
        module_paths={"core_mod": "src/xsgent/core"},
        module_guards={"core_mod": ("tests/test_mid.py", "tests/test_layering.py")},
        shared_core_modules=frozenset({"core_mod"}),
    )
    plan_mod = resolve_impact_plan(ctx_mod)
    assert plan_mod.mode == "targeted"
    assert plan_mod.targets == ("tests/test_mid.py", "tests/test_layering.py")

    ctx_shared = VerificationContext(
        root=root,
        args=VerifyArgs(level="L3", scope="changed"),
        changed_files=("src/xsgent/core/unreferenced.txt",),
        module_paths={"core_mod": "src/xsgent/core"},
        module_guards={"core_mod": ("tests/test_mid.py",)},
        shared_core_modules=frozenset({"core_mod"}),
    )
    plan_shared = resolve_impact_plan(ctx_shared)
    assert plan_shared.mode == "targeted"
    assert "tests/test_mid.py" in plan_shared.targets


def test_impact_web_static_asset_and_unmapped_fail_closed(tmp_path: Path) -> None:
    """静态 JS 资产映射到 Web 测试；无映射文件改动 fail-closed 退回全量。"""
    root = _make_sample_project(tmp_path)
    _write(root, "tests/test_web.py", "def test_web() -> None:\n    assert True\n")
    _write(root, "tests/test_mobile_swipe_js.py", "def test_js() -> None:\n    assert True\n")

    ctx_js = VerificationContext(
        root=root,
        args=VerifyArgs(level="L3", scope="changed"),
        changed_files=("src/xsgent/web/static/js/app.js",),
    )
    plan_js = resolve_impact_plan(ctx_js)
    assert plan_js.mode == "targeted"
    assert "tests/test_web.py" in plan_js.targets
    assert "tests/test_mobile_swipe_js.py" in plan_js.targets

    ctx_unknown = VerificationContext(
        root=root,
        args=VerifyArgs(level="L3", scope="changed"),
        changed_files=("docs/unknown-note.txt",),
    )
    plan_unknown = resolve_impact_plan(ctx_unknown)
    assert plan_unknown.mode == "full"
    assert plan_unknown.targets == ("tests",)
    assert plan_unknown.fallback_reason == "no_direct_mapping"


def test_impact_cache_persists_in_git_dir_and_recovers_from_corruption(tmp_path: Path) -> None:
    """AST 缓存在 .git/ 下持久化，损坏时静默重建不报错。"""
    root = _make_sample_project(tmp_path)
    (root / ".git").mkdir()
    ctx = VerificationContext(
        root=root,
        args=VerifyArgs(level="L3", scope="changed"),
        changed_files=("src/xsgent/core/leaf.py",),
    )
    plan1 = resolve_impact_plan(ctx)
    cache_file = root / ".git" / IMPACT_CACHE_FILENAME
    assert cache_file.is_file()
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert "src/xsgent/core/mid.py" in data["files"]

    # 破坏缓存文件后应自动重建
    cache_file.write_text("{corrupt json", encoding="utf-8")
    plan2 = resolve_impact_plan(ctx)
    assert plan2.targets == plan1.targets
    rebuilt = json.loads(cache_file.read_text(encoding="utf-8"))
    assert rebuilt["version"] == 1


def test_pytest_adapter_xdist_serial_and_marker(tmp_path: Path) -> None:
    """全量自动开启 xdist worksteal；--serial 禁用并行；--marker 透传 -m。"""
    root = _make_sample_project(tmp_path)
    args_full = VerifyArgs(level="L3", scope="all", marker_expr="not slow")
    argv_full = PytestAdapter().build_argv(
        args_full, VerificationContext(root=root, args=args_full, artifact_dir=root)
    )
    assert "-n" in argv_full
    assert "worksteal" in argv_full
    assert "-m" in argv_full and "not slow" in argv_full
    assert argv_full[-1] == "tests"

    args_serial = VerifyArgs(level="L3", scope="all", serial=True)
    argv_serial = PytestAdapter().build_argv(
        args_serial, VerificationContext(root=root, args=args_serial, artifact_dir=root)
    )
    assert "-n" not in argv_serial


def test_pyright_adapter_runs_full_when_pyproject_changes(tmp_path: Path) -> None:
    """changed 范围包含 pyproject.toml 时 pyright 退回项目全量检查。"""
    _write(tmp_path, "pyproject.toml", "[project]\nname='x'\n")
    args = VerifyArgs(level="L2", scope="changed")
    argv = PyrightAdapter().build_argv(
        args,
        VerificationContext(root=tmp_path, args=args, changed_files=("pyproject.toml",)),
    )
    assert "--outputjson" in argv
    assert argv[-1] == "--outputjson"


def test_collect_changed_files_supports_custom_base_ref(tmp_path: Path) -> None:
    """collect_changed_files 支持相对指定 base_ref 收集改动。"""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True)
    _write(tmp_path, "a.py", "x = 1\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "c1"], cwd=tmp_path, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.strip()

    _write(tmp_path, "b.py", "y = 2\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "c2"], cwd=tmp_path, check=True)

    assert collect_changed_files(tmp_path) == ()
    assert collect_changed_files(tmp_path, base_ref=base_sha) == ("b.py",)


def test_arg_parser_accepts_base_serial_marker() -> None:
    """CLI 参数解析器支持 --base / --serial / --marker。"""
    ns = build_arg_parser().parse_args(
        ["--level", "L3", "--base", "origin/main", "--serial", "--marker", "not slow"]
    )
    assert ns.base_ref == "origin/main"
    assert ns.serial is True
    assert ns.marker_expr == "not slow"


def test_run_adapters_preserves_order_in_parallel_mode(tmp_path: Path, monkeypatch: object) -> None:
    """多适配器并发执行时仍严格保持原注册顺序返回报告。"""
    import pytest as _pytest

    mp = _pytest.MonkeyPatch()

    class _SlowAdapter:
        def __init__(self, name: str, delay: float) -> None:
            self.name = name
            self.level = "L1"
            self._delay = delay

        def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]:
            del args, context
            return [self.name]

        def parse(
            self, completed: CompletedExecution, context: VerificationContext
        ) -> VerificationReport:
            return make_report(
                self.name,
                context,
                completed,
                status=VerificationStatus.PASSED,
                summary=f"{self.name}: ok",
            )

    def _fake_subprocess(
        argv: list[str],
        *,
        cwd: str,
        timeout_seconds: int,
        env: object = None,
        workspace_root: str | None = None,
        git_head: str | None = None,
        dirty: bool | None = None,
    ) -> CompletedExecution:
        del timeout_seconds, env, git_head, dirty
        if argv[0] == "first":
            time.sleep(0.05)
        return CompletedExecution(
            argv=tuple(argv),
            cwd=cwd,
            exit_code=0,
            stdout="",
            stderr="",
            duration_ms=1,
            started_at="2026-12-26T00:00:00+00:00",
            environment=make_environment(cwd, workspace_root or cwd),
        )

    from xsgent.agent.verification import runner as runner_mod

    mp.setattr(runner_mod, "run_subprocess", _fake_subprocess)
    try:
        ctx = VerificationContext(root=tmp_path, args=VerifyArgs(level="L3", scope="all"))
        reports = run_adapters(
            [_SlowAdapter("first", 0.05), _SlowAdapter("second", 0.0)],
            ctx,
            evidence_dir=tmp_path / "ev",
        )
        assert [r.tool for r in reports] == ["first", "second"]
    finally:
        mp.undo()
