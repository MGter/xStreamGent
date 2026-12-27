"""只读 worktree 分支树构建服务（L3）与 ``worktree.tree`` RPC 集成测试。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.git_state import Repo
from xsgent.agent.session import SessionStore
from xsgent.agent.worktrees import WorktreeStore
from xsgent.app import branch_tree
from xsgent.config import Settings
from xsgent.remote import active as remote_active
from xsgent.web.hub import Client, Hub

TOP_KEYS = {"available", "reason", "message", "main", "hiddenCount", "pruneCandidates", "branches"}
MAIN_KEYS = {"ref", "head", "detached", "commits"}
COMMIT_KEYS = {"sha", "short", "subject", "ts", "isMerge"}
BRANCH_KEYS = {
    "worktreeId",
    "branch",
    "state",
    "baseCommit",
    "headCommit",
    "baseSource",
    "baseIsSynthetic",
    "forkPoint",
    "forkInWindow",
    "dirty",
    "dirtyFiles",
    "commitsUnavailable",
    "omittedCommits",
    "commits",
    "sessionId",
    "inCurrentSession",
    "childId",
    "taskId",
    "label",
    "writeScopes",
    "appliedMainHead",
    "appliedMainHeadInferred",
    "appliedCheckpoint",
    "changedFiles",
    "linesAdded",
    "linesDeleted",
    "overlaps",
    "dirtyOverlaps",
    "siblingOverlaps",
    "compositionCheck",
    "createdAt",
}


@pytest.fixture(autouse=True)
def _clear_cache() -> Any:
    branch_tree.clear_branch_tree_cache()
    yield
    branch_tree.clear_branch_tree_cache()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "test")
    _git(root, "config", "user.email", "test@localhost")
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "a.py").write_text("value = 1\n", encoding="utf-8")
    (root / "src" / "b.py").write_text("name = 'b'\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _commit_file(repo_root: Path, rel_path: str, content: str, message: str) -> str:
    path = repo_root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo_root, "add", "-A")
    _git(repo_root, "commit", "-q", "-m", message)
    return _git(repo_root, "rev-parse", "HEAD")


def _update_meta(store: WorktreeStore, wt_id: str, mutate: Any) -> None:
    path = store.meta_path(wt_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    previous = path.stat()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 保证 mtime_ns 变化，避免文件系统粗粒度时间戳让指纹缓存误命中
    stamped = max(path.stat().st_mtime_ns, previous.st_mtime_ns + 1_000_000)
    os.utime(path, ns=(previous.st_atime_ns, stamped))


def _make_hub(root: Path, sessions_dir: Path) -> Hub:
    settings = Settings(
        api_key=SecretStr("secret-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    return Hub(settings=settings, root=root, store=SessionStore(sessions_dir))


def test_degraded_not_git_repo_git_unavailable_and_empty_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 git 目录、无 git、空仓（unborn HEAD）均降级为完整字典且不抛异常。"""
    plain = tmp_path / "plain"
    plain.mkdir()
    res = branch_tree.build_branch_tree(plain)
    assert set(res) == TOP_KEYS
    assert res["available"] is False
    assert res["reason"] == "not_git_repo"
    assert res["main"] is None
    assert res["hiddenCount"] == 0
    assert res["branches"] == []
    assert isinstance(res["message"], str) and res["message"]

    with monkeypatch.context() as ctx:
        ctx.setattr(branch_tree, "git_available", lambda: False)
        no_git = branch_tree.build_branch_tree(plain)
    assert no_git["available"] is False
    assert no_git["reason"] == "git_unavailable"
    assert no_git["message"]

    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q", "-b", "main")
    unborn = branch_tree.build_branch_tree(empty)
    assert unborn["available"] is False
    assert unborn["reason"] == "empty_repo"
    assert unborn["main"] is None
    assert unborn["branches"] == []


def test_detached_head_is_still_available(tmp_path: Path) -> None:
    """detached HEAD 不算不可用：detached=True 且 ref="HEAD"。"""
    repo = _init_repo(tmp_path)
    head = _commit_file(repo, "src/a.py", "value = 2\n", "second")
    _git(repo, "checkout", "-q", "--detach", "HEAD")
    tree = branch_tree.build_branch_tree(repo)
    assert tree["available"] is True
    assert tree["reason"] is None
    assert tree["message"] is None
    main = tree["main"]
    assert set(main) == MAIN_KEYS
    assert main["detached"] is True
    assert main["ref"] == "HEAD"
    assert main["head"] == head
    assert main["commits"][0]["sha"] == head
    assert set(main["commits"][0]) == COMMIT_KEYS


def test_fork_point_and_synthetic_detection_for_snapshot_head_and_rebased(
    tmp_path: Path,
) -> None:
    """快照 base / HEAD base / 已 rebase 到新主线（base_source 仍为 snapshot）的解析。"""
    repo = _init_repo(tmp_path)
    main_b = _commit_file(repo, "src/a.py", "value = 2\n", "main b")
    store = WorktreeStore(repo)

    wt_snap = store.create("wt-snap", session_id="s1")
    snap_commit = _commit_file(Path(wt_snap.path), "src/b.py", "name = 'snap'\n", "snap change")
    store.finish(wt_snap.id, "snap done")

    wt_head = store.create("wt-head", base_source="HEAD", session_id="s1")

    wt_reb = store.create("wt-reb", session_id="s1")
    reb_path = Path(wt_reb.path)
    # 模拟分支被变基到新主线，且元记录 base_commit 随之改指主线提交（base_source 仍是 snapshot）
    _git(reb_path, "reset", "-q", "--hard", main_b)
    reb_commit = _commit_file(reb_path, "src/b.py", "name = 'rebased'\n", "rebased change")
    _update_meta(store, wt_reb.id, lambda data: data.update({"base_commit": main_b}))

    tree = branch_tree.build_branch_tree(repo)
    assert tree["available"] is True
    branches = {b["worktreeId"]: b for b in tree["branches"]}
    for branch in branches.values():
        assert set(branch) == BRANCH_KEYS

    snap = branches[wt_snap.id]
    assert snap["baseIsSynthetic"] is True
    assert snap["forkPoint"] == main_b
    assert snap["forkInWindow"] is True
    assert snap["headCommit"] == snap_commit
    assert [c["sha"] for c in snap["commits"]] == [snap_commit]

    head_base = branches[wt_head.id]
    assert head_base["baseCommit"] == main_b
    assert head_base["baseIsSynthetic"] is False
    assert head_base["forkPoint"] == main_b
    assert head_base["headCommit"] == main_b
    assert head_base["commits"] == []
    assert head_base["commitsUnavailable"] is False

    reb = branches[wt_reb.id]
    assert reb["baseCommit"] == main_b
    assert reb["baseSource"] == "snapshot"
    assert reb["baseIsSynthetic"] is False
    assert reb["forkPoint"] == main_b
    assert reb["forkInWindow"] is True
    assert reb["headCommit"] == reb_commit
    assert [c["sha"] for c in reb["commits"]] == [reb_commit]


def test_active_live_commits_dirty_files_and_truncation(tmp_path: Path) -> None:
    """active 未 finish 的实时提交、未提交 dirtyFiles、提交新→旧与 omittedCommits。"""
    repo = _init_repo(tmp_path)
    main_head = _git(repo, "rev-parse", "HEAD")
    store = WorktreeStore(repo)
    wt = store.create("wt-live", session_id="s1")
    wt_path = Path(wt.path)
    c1 = _commit_file(wt_path, "src/a.py", "value = 11\n", "c1")
    c2 = _commit_file(wt_path, "src/a.py", "value = 12\n", "c2")
    (wt_path / "src" / "a.py").write_text("value = 13\n", encoding="utf-8")
    (wt_path / "src" / "new.txt").write_text("new\n", encoding="utf-8")
    assert store.resolve(wt.id).head_commit is None

    truncated = branch_tree.build_branch_tree(repo, branch_limit=1)
    branch = truncated["branches"][0]
    assert branch["state"] == "active"
    assert branch["headCommit"] == c2
    assert [c["sha"] for c in branch["commits"]] == [c2]
    assert branch["omittedCommits"] == 1
    assert branch["commitsUnavailable"] is False
    assert branch["forkPoint"] == main_head
    assert branch["dirty"] is True
    assert set(branch["dirtyFiles"]) == {"src/a.py", "src/new.txt"}
    assert branch["changedFiles"] >= 2

    full = branch_tree.build_branch_tree(repo)
    full_branch = full["branches"][0]
    assert [c["sha"] for c in full_branch["commits"]] == [c2, c1]
    assert full_branch["omittedCommits"] == 0


def test_main_commits_order_and_merge_flag(tmp_path: Path) -> None:
    """主干提交新→旧，合并提交标记 isMerge。"""
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    feat_sha = _commit_file(repo, "src/b.py", "name = 'feature'\n", "feature commit")
    _git(repo, "checkout", "-q", "main")
    main_second = _commit_file(repo, "src/a.py", "value = 3\n", "main second")
    _git(repo, "merge", "-q", "--no-ff", "feature", "-m", "merge feature")
    merge_sha = _git(repo, "rev-parse", "HEAD")

    tree = branch_tree.build_branch_tree(repo, main_limit=2)
    commits = tree["main"]["commits"]
    assert len(commits) == 2
    assert commits[0]["sha"] == merge_sha
    assert commits[0]["isMerge"] is True
    assert commits[1]["sha"] in {main_second, feat_sha}
    assert commits[1]["isMerge"] is False


def test_apply_applied_main_head_and_legacy_checkpoint_inference(tmp_path: Path) -> None:
    """apply 后 appliedMainHead 精确值；旧记录经 checkpoint^ 回退且与 forkPoint 同节点。"""
    repo = _init_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    store = WorktreeStore(repo)

    w1 = store.create("wt-apply", session_id="s1")
    (Path(w1.path) / "src" / "a.py").write_text("value = 21\n", encoding="utf-8")
    store.finish(w1.id, "apply me")
    applied = store.apply(w1.id)
    assert applied["applied_main_head"] == head

    w2 = store.create("wt-legacy", session_id="s1")
    (Path(w2.path) / "src" / "b.py").write_text("name = 'legacy'\n", encoding="utf-8")
    store.finish(w2.id, "legacy")
    applied2 = store.apply(w2.id)
    assert applied2["applied_main_head"] == head
    _update_meta(store, w2.id, lambda data: data.pop("applied_main_head", None))

    hidden = branch_tree.build_branch_tree(repo)
    assert hidden["available"] is True
    assert hidden["hiddenCount"] == 2
    assert hidden["branches"] == []

    tree = branch_tree.build_branch_tree(repo, include_all=True)
    assert tree["hiddenCount"] == 0
    branches = {b["worktreeId"]: b for b in tree["branches"]}
    b1 = branches[w1.id]
    assert b1["state"] == "merged"
    assert b1["appliedMainHead"] == head
    assert b1["appliedMainHeadInferred"] is False
    assert b1["appliedMainHead"] == b1["forkPoint"]
    assert b1["appliedCheckpoint"] is not None

    b2 = branches[w2.id]
    assert b2["state"] == "merged"
    assert b2["appliedMainHead"] == head
    assert b2["appliedMainHeadInferred"] is True
    assert b2["appliedMainHead"] == b2["forkPoint"]
    assert b2["appliedCheckpoint"] is not None


def test_missing_objects_and_deleted_branch_degrade_safely(tmp_path: Path) -> None:
    """分支 ref 删除、head/base 对象缺失时安全降级，不抛异常。"""
    repo = _init_repo(tmp_path)
    main_head = _git(repo, "rev-parse", "HEAD")
    store = WorktreeStore(repo)

    w1 = store.create("wt-deleted-ref")
    (Path(w1.path) / "src" / "a.py").write_text("value = 31\n", encoding="utf-8")
    done1 = store.finish(w1.id, "done1")
    c1 = done1.head_commit
    assert c1 is not None
    _git(repo, "update-ref", "-d", f"refs/heads/{w1.branch}")

    w2 = store.create("wt-missing-head")
    (Path(w2.path) / "src" / "a.py").write_text("value = 32\n", encoding="utf-8")
    store.finish(w2.id, "done2")
    bad_sha = "deadbeef" * 5
    _update_meta(
        store,
        w2.id,
        lambda data: data.update(
            {"head_commit": bad_sha, "branch": "xsgent/nonexistent-head-branch"}
        ),
    )

    w3 = store.create("wt-fully-gone")
    (Path(w3.path) / "src" / "a.py").write_text("value = 33\n", encoding="utf-8")
    store.finish(w3.id, "done3")
    gone_sha = "cafebabe" * 5
    _update_meta(
        store,
        w3.id,
        lambda data: data.update(
            {
                "base_commit": gone_sha,
                "head_commit": gone_sha,
                "branch": "xsgent/nonexistent-gone-branch",
            }
        ),
    )

    tree = branch_tree.build_branch_tree(repo)
    assert tree["available"] is True
    branches = {b["worktreeId"]: b for b in tree["branches"]}

    b1 = branches[w1.id]
    assert b1["headCommit"] == c1
    assert [c["sha"] for c in b1["commits"]] == [c1]
    assert b1["commitsUnavailable"] is False

    b2 = branches[w2.id]
    assert b2["headCommit"] == bad_sha
    assert b2["commits"] == []
    assert b2["omittedCommits"] == 0
    assert b2["commitsUnavailable"] is True
    assert b2["forkPoint"] == main_head
    assert b2["baseIsSynthetic"] is True

    b3 = branches[w3.id]
    assert b3["forkPoint"] is None
    assert b3["commitsUnavailable"] is True
    assert b3["commits"] == []
    assert b3["forkInWindow"] is False


def test_sorting_hidden_count_and_owner_fields(tmp_path: Path) -> None:
    """可见过滤、hiddenCount、状态优先级排序与 owner/writeScopes 映射。"""
    repo = _init_repo(tmp_path)
    store = WorktreeStore(repo)

    w_active = store.create(
        "wt-active",
        session_id="s1",
        child_id="child-1",
        task_id="task-1",
        write_scopes=["src/a.py"],
    )
    w_committed = store.create("wt-committed", session_id="s1")
    (Path(w_committed.path) / "src" / "a.py").write_text("value = 81\n", encoding="utf-8")
    store.finish(w_committed.id, "committed one")
    w_committed2 = store.create("wt-committed2", session_id="s1")
    (Path(w_committed2.path) / "src" / "a.py").write_text("value = 82\n", encoding="utf-8")
    store.finish(w_committed2.id, "committed two")
    w_discarded = store.create("wt-discarded")
    store.finish(w_discarded.id, "empty")
    w_merged = store.create("wt-merged")
    (Path(w_merged.path) / "src" / "b.py").write_text("name = 'merged'\n", encoding="utf-8")
    store.finish(w_merged.id, "merged one")
    store.apply(w_merged.id)

    _update_meta(
        store,
        w_committed.id,
        lambda data: data.update({"created_at": "2026-01-01T00:00:00+08:00"}),
    )
    _update_meta(
        store,
        w_committed2.id,
        lambda data: data.update({"created_at": "2026-01-02T00:00:00+08:00"}),
    )

    hidden = branch_tree.build_branch_tree(repo)
    assert hidden["hiddenCount"] == 2
    assert [b["worktreeId"] for b in hidden["branches"]] == [
        w_active.id,
        w_committed2.id,
        w_committed.id,
    ]
    active = hidden["branches"][0]
    assert active["sessionId"] == "s1"
    assert active["childId"] == "child-1"
    assert active["taskId"] == "task-1"
    assert active["label"] == "wt-active"
    assert active["writeScopes"] == ["src/a.py"]
    assert active["inCurrentSession"] is False

    shown = branch_tree.build_branch_tree(repo, include_all=True)
    assert shown["hiddenCount"] == 0
    assert [b["worktreeId"] for b in shown["branches"]] == [
        w_active.id,
        w_committed2.id,
        w_committed.id,
        w_merged.id,
        w_discarded.id,
    ]


def test_cache_hit_isolation_and_fingerprint_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """指纹缓存命中（无活跃树仅 rev-parse + for-each-ref）、返回副本隔离与各类失效。"""
    repo = _init_repo(tmp_path)
    main_head = _git(repo, "rev-parse", "HEAD")
    store = WorktreeStore(repo)
    wt = store.create("wt-cache", session_id="s1")
    (Path(wt.path) / "src" / "a.py").write_text("value = 41\n", encoding="utf-8")
    done = store.finish(wt.id, "cache commit")
    assert done.head_commit is not None

    branch_tree.clear_branch_tree_cache()
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    original_run = Repo.run

    def counting_run(self: Repo, *args: str, **kwargs: Any) -> str:
        calls.append((args, kwargs))
        return original_run(self, *args, **kwargs)

    monkeypatch.setattr(Repo, "run", counting_run)

    first = branch_tree.build_branch_tree(repo)
    assert first["available"] is True
    assert len(calls) > 2
    for _, kwargs in calls:
        assert kwargs.get("isolate") is True
        assert kwargs.get("check") is False

    first["branches"][0]["label"] = "hacked"
    first["main"]["commits"].clear()
    calls.clear()
    second = branch_tree.build_branch_tree(repo)
    assert second["branches"][0]["label"] == "wt-cache"
    assert second["main"]["commits"]
    assert len(calls) == 2
    assert [args[0] for args, _ in calls] == ["rev-parse", "for-each-ref"]

    # 主线 HEAD 变化 -> 失效
    calls.clear()
    _commit_file(repo, "src/b.py", "name = 'new main'\n", "main advances")
    third = branch_tree.build_branch_tree(repo)
    assert third["main"]["head"] != main_head
    assert len(calls) > 2

    # 分支 ref 推进 -> 失效
    calls.clear()
    branch_commit = _commit_file(Path(wt.path), "src/a.py", "value = 42\n", "branch advances")
    fourth = branch_tree.build_branch_tree(repo)
    assert fourth["branches"][0]["headCommit"] == branch_commit
    assert next(c["sha"] for c in fourth["branches"][0]["commits"]) == branch_commit
    assert len(calls) > 2

    # 元 JSON 变化 -> 失效
    calls.clear()
    store.bind_owner(wt.id, label="wt-cache-renamed-long")
    fifth = branch_tree.build_branch_tree(repo)
    assert fifth["branches"][0]["label"] == "wt-cache-renamed-long"
    assert len(calls) > 2

    # 命中再次只做指纹探测
    calls.clear()
    branch_tree.build_branch_tree(repo)
    assert len(calls) == 2

    # 清空缓存 -> 重算
    calls.clear()
    branch_tree.clear_branch_tree_cache()
    branch_tree.build_branch_tree(repo)
    assert len(calls) > 2


def test_active_worktree_cache_ttl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """含 active 树的快照在 2 秒 TTL 内复用，超时后重算以反映未提交改动。"""
    repo = _init_repo(tmp_path)
    store = WorktreeStore(repo)
    wt = store.create("wt-active", session_id="s1")
    clock = [1000.0]
    monkeypatch.setattr(branch_tree.time, "monotonic", lambda: clock[0])

    first = branch_tree.build_branch_tree(repo)
    branch = first["branches"][0]
    assert branch["state"] == "active"
    assert branch["dirty"] is False
    assert branch["dirtyFiles"] == []

    (Path(wt.path) / "src" / "a.py").write_text("value = 51\n", encoding="utf-8")
    clock[0] = 1000.5
    stale = branch_tree.build_branch_tree(repo)
    assert stale["branches"][0]["dirty"] is False

    clock[0] = 1002.1
    fresh = branch_tree.build_branch_tree(repo)
    assert fresh["branches"][0]["dirty"] is True
    assert "src/a.py" in fresh["branches"][0]["dirtyFiles"]


def test_concurrent_builds_are_consistent(tmp_path: Path) -> None:
    """多线程并发构建不抛异常、结果一致且返回互相隔离。"""
    repo = _init_repo(tmp_path)
    store = WorktreeStore(repo)
    wt = store.create("wt-concurrent", session_id="s1")
    (Path(wt.path) / "src" / "a.py").write_text("value = 61\n", encoding="utf-8")
    store.finish(wt.id, "concurrent")
    branch_tree.clear_branch_tree_cache()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: branch_tree.build_branch_tree(repo), range(4)))
    heads = {result["main"]["head"] for result in results}
    assert len(heads) == 1
    for result in results:
        assert result["available"] is True
        assert len(result["branches"]) == 1
        assert result["branches"][0]["worktreeId"] == wt.id
    results[0]["branches"][0]["label"] = "mutated"
    assert all(result["branches"][0]["label"] == "wt-concurrent" for result in results[1:])


def test_annotate_branch_tree_copies_without_mutating_input() -> None:
    tree = {
        "available": True,
        "branches": [
            {"worktreeId": "a", "sessionId": "s1", "inCurrentSession": False},
            {"worktreeId": "b", "sessionId": None, "inCurrentSession": False},
        ],
    }
    annotated = branch_tree.annotate_branch_tree(tree, "s1")
    assert annotated is not tree
    assert annotated["branches"][0] is not tree["branches"][0]
    assert annotated["branches"][0]["inCurrentSession"] is True
    assert annotated["branches"][1]["inCurrentSession"] is False
    assert tree["branches"][0]["inCurrentSession"] is False


async def test_rpc_worktree_tree_annotates_session_and_clamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RPC 参数钳制、inCurrentSession 标注与完整响应字段。"""
    repo = _init_repo(tmp_path / "repo")
    hub = _make_hub(repo, tmp_path / "sessions")
    client = Client()
    hub.clients.add(client)
    try:
        snap = await hub.handle(client, "session.open", {"session": ""})
        sid = snap["meta"]["id"]
        store = WorktreeStore(repo)
        w_mine = store.create("wt-mine", session_id=sid)
        w_other = store.create("wt-other", session_id="another-session")
        _commit_file(Path(w_mine.path), "src/a.py", "value = 71\n", "c1")
        _commit_file(Path(w_mine.path), "src/a.py", "value = 72\n", "c2")

        captured: list[dict[str, Any]] = []
        original_build = branch_tree.build_branch_tree

        def spy_build(root: Path | str, **kwargs: Any) -> dict[str, Any]:
            captured.append(kwargs)
            return original_build(root, **kwargs)

        monkeypatch.setattr(branch_tree, "build_branch_tree", spy_build)

        res = await hub.handle(
            client,
            "worktree.tree",
            {"session": sid, "mainLimit": 999, "branchLimit": 0, "includeAll": False},
        )
        assert captured[-1] == {"include_all": False, "main_limit": 100, "branch_limit": 1}
        assert set(res) == TOP_KEYS
        assert res["available"] is True
        assert res["reason"] is None
        assert res["message"] is None
        assert res["hiddenCount"] == 0
        assert set(res["main"]) == MAIN_KEYS
        branches = {b["worktreeId"]: b for b in res["branches"]}
        mine = branches[w_mine.id]
        other = branches[w_other.id]
        assert mine["inCurrentSession"] is True
        assert other["inCurrentSession"] is False
        assert mine["sessionId"] == sid
        assert "dirtyFiles" in mine
        assert len(mine["commits"]) == 1
        assert mine["omittedCommits"] == 1

        captured.clear()
        await hub.handle(client, "worktree.tree", {"session": sid})
        assert captured[-1] == {"include_all": False, "main_limit": 20, "branch_limit": 50}
    finally:
        await hub.aclose()


async def test_rpc_remote_interception_does_not_read_local_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """远程会话或远程工作区命中时直接降级，绝不读取本机同名目录的 worktree。"""
    repo = _init_repo(tmp_path / "repo")
    store = WorktreeStore(repo)
    wt = store.create("wt-local-secret", session_id="s1")
    hub = _make_hub(repo, tmp_path / "sessions")
    client = Client()
    hub.clients.add(client)
    called: list[Any] = []

    def fail_build(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called.append((args, kwargs))
        raise AssertionError("远程拦截不应调用 build_branch_tree")

    monkeypatch.setattr(branch_tree, "build_branch_tree", fail_build)
    try:
        fake_view: Any = SimpleNamespace(
            root=repo,
            session=SimpleNamespace(id="remote-session", remote="ssh://alice@box"),
        )

        async def fake_ensure_view(args: Any) -> Any:
            del args
            return fake_view

        with monkeypatch.context() as ctx:
            ctx.setattr(hub, "ensure_view", fake_ensure_view)
            res = await hub.handle(client, "worktree.tree", {"session": "remote-session"})

        assert res["available"] is False
        assert res["reason"] == "remote_unsupported"
        assert res["message"] == "远程工作区暂不支持 worktree 分支树"
        assert res["main"] is None
        assert res["hiddenCount"] == 0
        assert res["branches"] == []
        assert called == []

        snap = await hub.handle(client, "session.open", {"session": ""})
        sid = snap["meta"]["id"]
        view = hub.views[sid]
        fake_workspace: Any = SimpleNamespace(root=view.root)
        remote_active.set_active(fake_workspace)
        try:
            res2 = await hub.handle(client, "worktree.tree", {"session": sid})
        finally:
            remote_active.set_active(None)
        assert res2["available"] is False
        assert res2["reason"] == "remote_unsupported"
        assert res2["branches"] == []
        assert called == []
        assert wt.id not in json.dumps(res2)
    finally:
        remote_active.set_active(None)
        await hub.aclose()


async def test_rpc_inflight_singleflight_and_session_annotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同 key 并发请求共享一个后台 task，各调用者独立标注 inCurrentSession。"""
    repo = _init_repo(tmp_path / "repo")
    hub = _make_hub(repo, tmp_path / "sessions")
    client = Client()
    hub.clients.add(client)
    tasks: list[asyncio.Task[Any]] = []
    started = threading.Event()
    release = threading.Event()
    try:
        s1 = hub.create_session(repo)
        await hub.open_view(s1.id)
        s2 = hub.create_session(repo)
        await hub.open_view(s2.id)
        assert s1.id != s2.id

        store = WorktreeStore(repo)
        w1 = store.create("wt-s1", session_id=s1.id)
        w2 = store.create("wt-s2", session_id=s2.id)

        original_build = branch_tree.build_branch_tree
        calls: list[dict[str, Any]] = []

        def slow_build(root: Path | str, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            started.set()
            assert release.wait(timeout=5.0)
            return original_build(root, **kwargs)

        monkeypatch.setattr(branch_tree, "build_branch_tree", slow_build)

        t1 = asyncio.create_task(hub.handle(client, "worktree.tree", {"session": s1.id}))
        tasks.append(t1)
        assert await asyncio.to_thread(started.wait, 5.0)
        t2 = asyncio.create_task(hub.handle(client, "worktree.tree", {"session": s2.id}))
        tasks.append(t2)
        await asyncio.sleep(0.05)
        assert len(calls) == 1
        assert len(hub.branch_tree_inflight) == 1
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert len(calls) == 1
        assert hub.branch_tree_inflight == {}

        b1 = {b["worktreeId"]: b for b in r1["branches"]}
        b2 = {b["worktreeId"]: b for b in r2["branches"]}
        assert b1[w1.id]["inCurrentSession"] is True
        assert b1[w2.id]["inCurrentSession"] is False
        assert b2[w1.id]["inCurrentSession"] is False
        assert b2[w2.id]["inCurrentSession"] is True

        raw = branch_tree.build_branch_tree(repo)
        assert all(b["inCurrentSession"] is False for b in raw["branches"])
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await hub.aclose()
