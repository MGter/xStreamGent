"""结构化 git 提交历史与 DAG 泳道布局测试。"""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path

from xsgent.app import git_graph


def _git(repo: Path, *args: str) -> str:
    env_args = ["-c", "user.name=tester", "-c", "user.email=tester@example.com"]
    proc = subprocess.run(
        ["git", *env_args, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def test_parse_refs_and_filter_internal() -> None:
    raw = (
        "aaa1111000\x1faaa1111\x1f\x1f"
        "HEAD -> refs/heads/master, refs/remotes/origin/HEAD -> refs/remotes/origin/master, "
        "refs/remotes/origin/master, tag: refs/tags/v1.0, refs/heads/xsgent/subagent-1, "
        "refs/heads/worktree-agent-abc, refs/xsgent/checkpoints/20261223-133841-5d2f9b/6"
        "\x1fAlice\x1f1700000000\x1f初始提交\x00"
    ).encode()

    clean = git_graph.parse_commits(raw, include_internal_refs=False)
    assert len(clean) == 1
    assert [(r.kind, r.name) for r in clean[0].refs] == [
        ("head", "master"),
        ("tag", "v1.0"),
        ("remote", "origin/master"),
    ]

    full = git_graph.parse_commits(raw, include_internal_refs=True)
    assert [(r.kind, r.name) for r in full[0].refs] == [
        ("head", "master"),
        ("branch", "xsgent/subagent-1"),
        ("branch", "worktree-agent-abc"),
        ("tag", "v1.0"),
        ("remote", "origin/master"),
        ("checkpoint", "cp:5d2f9b#6"),
    ]


def test_layout_linear_and_merge_dag() -> None:
    commits = [
        git_graph.RawCommit(
            full_hash="m",
            sha="mmmmmmm",
            parents=("a", "b"),
            refs=(git_graph.GitRef("head", "main"),),
            author="Alice",
            timestamp=400,
            subject="merge feat",
        ),
        git_graph.RawCommit(
            full_hash="b",
            sha="bbbbbbb",
            parents=("r",),
            refs=(git_graph.GitRef("branch", "feat"),),
            author="Bob",
            timestamp=300,
            subject="feat work",
        ),
        git_graph.RawCommit(
            full_hash="a",
            sha="aaaaaaa",
            parents=("r",),
            refs=(),
            author="Alice",
            timestamp=200,
            subject="main work",
        ),
        git_graph.RawCommit(
            full_hash="r",
            sha="rrrrrrr",
            parents=(),
            refs=(),
            author="Alice",
            timestamp=100,
            subject="root",
        ),
    ]
    rows, max_width = git_graph.layout_commits(commits)
    assert max_width == 2
    assert len(rows) == 4

    merge_row, feat_row, main_row, root_row = rows
    assert merge_row.is_merge and merge_row.col == 0
    assert [lane for lane, _ in merge_row.outgoing] == [0, 1]

    assert feat_row.col == 1
    assert [lane for lane, _ in feat_row.rails] == [0]
    assert [lane for lane, _ in feat_row.outgoing] == [1]

    assert main_row.col == 0
    assert [lane for lane, _ in main_row.rails] == [1]
    assert [lane for lane, _ in main_row.outgoing] == [0]

    assert root_row.col == 0
    assert sorted(lane for lane, _ in root_row.incoming) == [0, 1]
    assert root_row.outgoing == ()

    # TUI Unicode 渲染：HEAD 用 ◎，merge 节点同时出现在头部与分叉中，每行等宽无空行
    lines = ["".join(ch for ch, _ in git_graph.render_unicode_graph(r, pad_lanes=2)) for r in rows]
    assert all(len(line) == 4 for line in lines)
    assert lines[0].startswith("◎")
    assert "●" in lines[1] and "│" in lines[1]
    assert "●" in lines[2] and "│" in lines[2]
    assert lines[3].startswith("●") and "╯" in lines[3]


def test_build_log_page_pagination() -> None:
    parts = [
        f"h{i}\x1fshort{i}\x1f{'h' + str(i + 1) if i < 2 else ''}"
        f"\x1f\x1fA\x1f{100 - i}\x1fmsg {i}\x00"
        for i in range(3)
    ]
    raw = "".join(parts).encode()
    page = git_graph.build_log_page(raw, scope="clean", limit=2)
    assert page.has_more is True
    assert len(page.rows) == 2
    assert [r.sha for r in page.rows] == ["short0", "short1"]

    last_page = git_graph.build_log_page(raw, scope="clean", limit=5)
    assert last_page.has_more is False
    assert len(last_page.rows) == 3


def test_format_relative_time() -> None:
    now = datetime(2026, 12, 23, 12, 0, 0).timestamp()
    assert git_graph.format_relative_time(int(now - 20), now=now) == "刚刚"
    assert git_graph.format_relative_time(int(now - 300), now=now) == "5m"
    assert git_graph.format_relative_time(int(now - 7200), now=now) == "2h"
    assert git_graph.format_relative_time(int(now - 3 * 86400), now=now) == "3d"
    same_year = int(datetime(2026, 11, 5, 9, 0, 0).timestamp())
    assert git_graph.format_relative_time(same_year, now=now) == "11-05"
    old_year = int(datetime(2024, 1, 9, 9, 0, 0).timestamp())
    assert git_graph.format_relative_time(old_year, now=now) == "2024-01-09"


def test_real_repo_scopes_filter_checkpoints_and_temp_branches(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "f.txt").write_text("v1\n", encoding="utf-8")
    _git(tmp_path, "add", "f.txt")
    _git(tmp_path, "commit", "-qm", "init main")

    # 业务分支 + merge
    _git(tmp_path, "checkout", "-qb", "feat/demo")
    (tmp_path / "f.txt").write_text("v2\n", encoding="utf-8")
    _git(tmp_path, "commit", "-qam", "feat commit")
    _git(tmp_path, "checkout", "-q", "main")
    _git(tmp_path, "merge", "--no-ff", "-qm", "merge feat", "feat/demo")

    # 内部临时分支与检查点 ref
    _git(tmp_path, "checkout", "-qb", "xsgent/subagent-1")
    (tmp_path / "sub.txt").write_text("sub\n", encoding="utf-8")
    _git(tmp_path, "add", "sub.txt")
    _git(tmp_path, "commit", "-qm", "subagent work")

    _git(tmp_path, "checkout", "-q", "main")
    _git(tmp_path, "branch", "worktree-agent-abc123", "main")
    _git(tmp_path, "checkout", "-qb", "tmp-ckpt")
    (tmp_path / "ckpt.txt").write_text("c\n", encoding="utf-8")
    _git(tmp_path, "add", "ckpt.txt")
    _git(tmp_path, "commit", "-qm", "xsgent checkpoint sess1 #1")
    ckpt_sha = _git(tmp_path, "rev-parse", "HEAD").strip()
    _git(tmp_path, "update-ref", "refs/xsgent/checkpoints/20261223-112233-abc999/1", ckpt_sha)
    _git(tmp_path, "checkout", "-q", "main")
    _git(tmp_path, "branch", "-D", "tmp-ckpt")

    # 1) clean: 排除 checkpoint / subagent / worktree-agent-*（连同 ref 标签）
    raw_clean = _git(tmp_path, *git_graph.log_command(scope="clean", limit=50)).encode()
    clean_page = git_graph.build_log_page(raw_clean, scope="clean", limit=50)
    clean_subjects = [r.subject for r in clean_page.rows]
    assert "merge feat" in clean_subjects
    assert "feat commit" in clean_subjects
    assert "init main" in clean_subjects
    assert "subagent work" not in clean_subjects
    assert "xsgent checkpoint sess1 #1" not in clean_subjects
    assert clean_page.max_width == 2
    assert any(r.kind == "head" and r.name == "main" for r in clean_page.rows[0].refs)
    assert all("worktree-agent" not in r.name for row in clean_page.rows for r in row.refs)

    # 2) all: 显示检查点与 subagent 分支，并且 HEAD 与 cp 标签都在
    raw_all = _git(tmp_path, *git_graph.log_command(scope="all", limit=50)).encode()
    all_page = git_graph.build_log_page(raw_all, scope="all", limit=50)
    all_subjects = [r.subject for r in all_page.rows]
    assert "subagent work" in all_subjects
    assert "xsgent checkpoint sess1 #1" in all_subjects
    all_refs = [(r.kind, r.name) for row in all_page.rows for r in row.refs]
    assert ("head", "main") in all_refs
    assert ("checkpoint", "cp:abc999#1") in all_refs
