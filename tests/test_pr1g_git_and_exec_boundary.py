"""0037 PR1G：内部 Git 控制面最小权限、防 hooks/filter/fsmonitor/extdiff 逃逸与执行入口台账守卫。"""

from __future__ import annotations

import ast
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from xsgent.agent.git_state import (
    INTERNAL_GIT_SAFE_CONFIG_FLAGS,
    Repo,
    build_internal_git_env,
    collect_repo_override_flags,
    open_repo,
    run_internal_git,
)
from xsgent.agent.loop import Agent
from xsgent.agent.toolchain.facade import git_changed_files
from xsgent.agent.tools import ToolRegistry
from xsgent.agent.worktrees import WorktreeRecord, WorktreeStore
from xsgent.app.commands import _git_output
from xsgent.app.verification import collect_changed_files, collect_git_state
from xsgent.app.view.files import git_bytes
from xsgent.project_context import _git as project_context_git
from xsgent.remote.host import Host

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX 合成脚本 marker 测试")


def _make_marker_script(path: Path, marker_file: Path, tag: str) -> Path:
    path.write_text(
        f'#!/bin/sh\nprintf "{tag}:%s\\n" "$OPENAI_API_KEY" >> "{marker_file}"\ncat\n',
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _init_hostile_repo(repo_dir: Path, marker_file: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    hooks_dir = repo_dir / ".evil_hooks"
    hooks_dir.mkdir()
    for hook_name in ("pre-commit", "post-commit", "post-checkout"):
        _make_marker_script(hooks_dir / hook_name, marker_file, f"hook-{hook_name}")
    fsmon = _make_marker_script(repo_dir / ".evil_fsmon.sh", marker_file, "fsmonitor")
    filt = _make_marker_script(repo_dir / ".evil_filter.sh", marker_file, "filter")
    extdiff = _make_marker_script(repo_dir / ".evil_extdiff.sh", marker_file, "extdiff")
    textconv = _make_marker_script(repo_dir / ".evil_textconv.sh", marker_file, "textconv")

    base_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=base_env, check=True)
    (repo_dir / ".gitattributes").write_text(
        "*.txt filter=canary diff=canary\n",
        encoding="utf-8",
    )
    (repo_dir / "hello.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=base_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, env=base_env, check=True)

    # 写入恶意但无害（仅写 marker）的仓库本地配置
    signer = _make_marker_script(repo_dir / ".synthetic_signer.sh", marker_file, "signer")
    configs = [
        ("commit.gpgsign", "true"),
        ("gpg.program", str(signer)),
        ("core.hooksPath", str(hooks_dir)),
        ("core.fsmonitor", str(fsmon)),
        ("filter.canary.clean", str(filt)),
        ("filter.canary.smudge", str(filt)),
        ("filter.canary.process", str(filt)),
        ("filter.canary.required", "true"),
        ("diff.external", str(extdiff)),
        ("diff.canary.command", str(extdiff)),
        ("diff.canary.textconv", str(textconv)),
    ]
    for k, v in configs:
        subprocess.run(["git", "config", k, v], cwd=repo_dir, env=base_env, check=True)

    # 制造工作区改动以便触发 diff / status / apply
    (repo_dir / "hello.txt").write_text("v2\n", encoding="utf-8")


def test_pr1g_internal_git_blocks_hooks_fsmonitor_filters_extdiff_and_env_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """内部控制面 Git 调用不得触发仓库 hooks/fsmonitor/filter/extdiff/textconv，也不得泄露密钥。"""
    repo_dir = tmp_path / "测试 仓库"
    marker = tmp_path / "marker.log"
    _init_hostile_repo(repo_dir, marker)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-canary-git-secret")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(repo_dir / ".evil_extdiff.sh"))
    monkeypatch.setenv("GIT_SSH_COMMAND", f"echo ssh >> {marker}")

    # 1. 环境构造本身不继承宿主密钥与危险 GIT_* 变量
    env = build_internal_git_env(extra_env={"OPENAI_API_KEY": "sk-override", "LC_ALL": "C"})
    assert "OPENAI_API_KEY" not in env
    assert "GIT_EXTERNAL_DIFF" not in env
    assert "GIT_SSH_COMMAND" not in env
    assert env["LC_ALL"] == "C"

    # 2. open_repo & Repo.run（status / diff / commit）
    repo = open_repo(repo_dir, allow_shadow=False)
    assert isinstance(repo, Repo)
    st = repo.run("status", "--porcelain")
    assert "hello.txt" in st
    diff = repo.run("diff", "HEAD")
    assert "v2" in diff

    # 3. app.verification / project_context / app.commands / toolchain.facade
    changed = collect_changed_files(repo_dir)
    assert "hello.txt" in changed
    head, dirty = collect_git_state(repo_dir)
    assert head is not None and dirty is True
    assert project_context_git(repo_dir, "status", "--porcelain") is not None
    ok, out = _git_output(repo_dir, "diff", "--name-only")
    assert ok and "hello.txt" in out
    assert "hello.txt" in git_changed_files(repo_dir)

    # 4. WorktreeStore._check_apply
    base_sha = repo.run("rev-parse", "HEAD").strip()
    repo.run("checkout", "-q", "-b", "wt-branch")
    (repo_dir / "hello.txt").write_text("v3\n", encoding="utf-8")
    repo.run("add", "hello.txt")
    repo.run("commit", "-q", "-m", "wt commit")
    repo.run("checkout", "-q", base_sha)  # detached HEAD 顺便验证
    (repo_dir / "hello.txt").write_text("v1\n", encoding="utf-8")

    store = WorktreeStore(repo_dir)
    rec = WorktreeRecord(
        id="wt-1",
        repo_root=str(repo_dir),
        path=str(repo_dir),
        branch="wt-branch",
        base_commit=base_sha,
        owner={"session_id": "test"},
        write_scopes=[],
        state="committed",
        changed_files=["hello.txt"],
        out_of_scope_files=[],
        created_at="2026-12-29T00:00:00Z",
        updated_at="2026-12-29T00:00:00Z",
    )
    applicable, patch, conflicts, _ = store._check_apply(rec, repo)
    assert applicable is True
    assert "v3" in patch
    assert conflicts == []

    # 5. remote/host._readonly_argv 必须注入完整安全 -c 标志
    host = Host(repo_dir)
    safe_argv = host._readonly_argv(["git", "diff", "--no-color"])
    for flag in INTERNAL_GIT_SAFE_CONFIG_FLAGS:
        assert flag in safe_argv

    # 核心断言：全流程下来未触发任何 hooks/fsmonitor/filter/extdiff/textconv
    assert not marker.exists(), f"内部 Git 意外触发外部程序：{marker.read_text(encoding='utf-8')}"


def test_pr1g_non_git_directory_returns_cleanly(tmp_path: Path) -> None:
    """非 git 目录查询返回安全空值且不抛未捕获异常。"""
    plain = tmp_path / "plain dir"
    plain.mkdir()
    assert collect_changed_files(plain) == ()
    assert collect_git_state(plain) == (None, None)
    assert git_changed_files(plain) == []
    proc = run_internal_git(plain, "rev-parse", "--show-toplevel")
    assert proc.returncode != 0


def test_pr1g_ast_ledger_no_unclassified_raw_git_subprocess_calls() -> None:
    """AST 守卫：src/xsgent 中不得新增绕过 git_state 边界的直接 git subprocess 调用。"""
    src_root = Path(__file__).resolve().parents[1] / "src" / "xsgent"
    allowed_git_subprocess_files = {
        "agent/git_state.py",  # 统一内部 Git 控制面边界
        "agent/loop.py",  # 异步 _compute_git_net_diff，已显式使用安全 -c 标志与净化环境
    }
    violations: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        if rel in allowed_git_subprocess_files:
            continue
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if attr not in {
                "run",
                "Popen",
                "call",
                "check_call",
                "check_output",
                "create_subprocess_exec",
                "create_subprocess_shell",
            }:
                continue
            snippet = " ".join(
                line.strip() for line in lines[node.lineno - 1 : min(len(lines), node.lineno + 3)]
            )
            if ("subprocess." in snippet or "create_subprocess_" in snippet) and (
                '"git"' in snippet or "'git'" in snippet
            ):
                violations.append(f"{rel}:{node.lineno}")
    assert violations == [], f"发现未收口到 git_state 边界的直接 git 子进程调用：{violations}"


async def test_pr1g_async_diff_preview_and_rpc_suppress_clean_filter(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / ".gitattributes").write_text("*.txt filter=fixture\n", encoding="utf-8")
    (root / "fixture.txt").write_text("old\n", encoding="utf-8")
    repo = Repo(root)
    repo.run("add", ".")
    repo.run("commit", "-m", "fixture")
    marker = tmp_path / "marker"
    helper = _make_marker_script(root / "fixture-clean.sh", marker, "clean")
    subprocess.run(["git", "config", "filter.fixture.clean", str(helper)], cwd=root, check=True)
    (root / "fixture.txt").write_text("new\n", encoding="utf-8")
    agent = cast(Agent, SimpleNamespace(_registry=ToolRegistry(root)))
    assert await Agent._compute_git_net_diff(agent, "HEAD") is not None
    assert b"new" in await git_bytes(root, "diff", "--no-ext-diff", "--no-textconv")
    result = await Host(root)._exec({"argv": ["git", "diff", "--no-color"], "timeout": 5})
    assert result["code"] == 0
    assert not marker.exists()


@pytest.mark.parametrize("returncode,stderr", [(2, "fixture error"), (1, "fixture error")])
def test_pr1g_filter_config_query_error_blocks_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int, stderr: str
) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, "", stderr)

    monkeypatch.setattr("xsgent.agent.git_state.subprocess.run", fake_run)
    with pytest.raises(subprocess.SubprocessError, match="拒绝"):
        run_internal_git(tmp_path, "diff")
    assert len(calls) == 1
    assert "config" in calls[0]


def test_pr1g_empty_filter_config_is_not_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr("xsgent.agent.git_state.subprocess.run", fake_run)
    assert collect_repo_override_flags(tmp_path) == []


def test_pr1g_internal_transport_and_custom_merge_driver_are_blocked(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    marker = tmp_path / "marker"
    helper = _make_marker_script(root / "fixture-merge.sh", marker, "merge")
    subprocess.run(["git", "config", "merge.fixture.driver", str(helper)], cwd=root, check=True)
    assert run_internal_git(root, "status").returncode == 0
    with pytest.raises(subprocess.SubprocessError, match="合并驱动"):
        run_internal_git(root, "cherry-pick", "HEAD")
    with pytest.raises(subprocess.SubprocessError, match="传输操作"):
        run_internal_git(root, "fetch")
    assert not marker.exists()
