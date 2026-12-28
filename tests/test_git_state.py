"""H9：git 检查点、恢复与 worktree。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from xsgent.agent import git_state

pytestmark = pytest.mark.skipif(not git_state.git_available(), reason="需要 git")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(root),
            "USERPROFILE": str(root),
        },
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "a.txt").write_text("v1\n", encoding="utf-8")
    (root / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_checkpoint_and_restore_does_not_touch_index(repo: Path) -> None:
    (repo / "a.txt").write_text("v2-uncommitted\n", encoding="utf-8")
    (repo / "staged.txt").write_text("s\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")
    status_before = _git(repo, "status", "--porcelain")
    stash_before = _git(repo, "stash", "list")

    cp = git_state.create_checkpoint(repo, "sess", 1, "改 a")
    assert cp is not None
    assert _git(repo, "status", "--porcelain") == status_before
    assert _git(repo, "stash", "list") == stash_before
    assert _git(repo, "rev-parse", cp.ref).strip() == cp.commit

    # 模型改动：改文件、删文件、加新文件（含目录）、写忽略文件
    (repo / "a.txt").write_text("v3-agent\n", encoding="utf-8")
    (repo / "staged.txt").unlink()
    (repo / "new" / "deep").mkdir(parents=True)
    (repo / "new" / "deep" / "n.txt").write_text("n\n", encoding="utf-8")
    (repo / "ignored.log").write_text("log\n", encoding="utf-8")
    assert any("new/deep/n.txt" in line for line in git_state.changed_files(repo, cp.commit))

    backup, changes = git_state.restore(repo, cp.commit, "sess")
    assert (repo / "a.txt").read_text(encoding="utf-8") == "v2-uncommitted\n"
    assert (repo / "staged.txt").exists()
    assert not (repo / "new").exists()
    assert (repo / "ignored.log").exists()  # 忽略的文件不受影响
    assert len(changes) == 3
    # 备份里是恢复前的 agent 状态
    assert _git(repo, "show", f"{backup}:a.txt") == "v3-agent\n"


def test_shadow_repo_for_non_git_dir(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    root.mkdir()
    (root / "f.txt").write_text("1\n", encoding="utf-8")
    cp = git_state.create_checkpoint(root, "s2", 1, "x")
    assert cp is not None
    assert not (root / ".git").exists()
    (root / "f.txt").write_text("2\n", encoding="utf-8")
    (root / "g.txt").write_text("g\n", encoding="utf-8")
    git_state.restore(root, cp.commit, "s2")
    assert (root / "f.txt").read_text(encoding="utf-8") == "1\n"
    assert not (root / "g.txt").exists()


def test_worktree_lifecycle(repo: Path) -> None:
    (repo / "a.txt").write_text("dirty\n", encoding="utf-8")  # 未提交改动也带进 worktree
    wt = git_state.create_worktree(repo, "worker-1")
    assert (wt.path / "a.txt").read_text(encoding="utf-8") == "dirty\n"
    assert ".xsgent" not in _git(repo, "status", "--porcelain")
    (wt.path / "b.txt").write_text("from worker\n", encoding="utf-8")
    stat = git_state.finish_worktree(wt, "worker-1 改动")
    assert "b.txt" in stat
    patch = _git(repo, "diff", wt.base, wt.branch)
    assert "from worker" in patch and "dirty" not in patch
    git_state.remove_worktree(wt, delete_branch=True)
    assert not wt.path.exists()


def test_worktree_copies_worktreeinclude_files(repo: Path) -> None:
    (repo / ".gitignore").write_text(".env\nsecrets/\nignored.log\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text("# 复制本地配置\n.env\nsecrets/\n", encoding="utf-8")
    (repo / ".env").write_text("KEY=1\n", encoding="utf-8")
    (repo / "secrets").mkdir()
    (repo / "secrets" / "token.txt").write_text("t\n", encoding="utf-8")
    (repo / "ignored.log").write_text("log\n", encoding="utf-8")
    wt = git_state.create_worktree(repo, "with-includes")
    assert (wt.path / ".env").read_text(encoding="utf-8") == "KEY=1\n"
    assert (wt.path / "secrets" / "token.txt").read_text(encoding="utf-8") == "t\n"
    assert not (wt.path / "ignored.log").exists()  # 不在 include 列表里的忽略文件不复制
    git_state.remove_worktree(wt, delete_branch=True)
