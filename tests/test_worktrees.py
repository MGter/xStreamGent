"""一等 Git Worktree 管理测试（设计 0012 Phase 1 + CLI 验收）。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from xsgent.agent.worktrees import (
    ERR_CONFLICT,
    ERR_HAS_CHANGES,
    ERR_NOT_FOUND,
    ERR_UNSUPPORTED_REMOTE,
    WorktreeError,
    WorktreeStore,
)
from xsgent.cli import main


def _init_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@localhost"], cwd=tmp_path, check=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "src" / "b.py").write_text("name = 'b'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
    return tmp_path


def test_worktree_lifecycle_and_auto_discard_empty(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    store = WorktreeStore(repo)

    # 1. 无改动树 finish 自动回收为 discarded
    empty = store.create("wt-empty", task_id="task-0")
    assert empty.state == "active"
    assert Path(empty.path).is_dir()
    finished_empty = store.finish(empty.id, "empty task")
    assert finished_empty.state == "discarded"
    assert finished_empty.last_error == "no_changes"
    assert not Path(empty.path).exists()

    # 2. 有改动树 finish 算出 diff_stat 与 out_of_scope_files
    rec = store.create("wt-task-1", task_id="task-1", write_scopes=["src/a.py"])
    (Path(rec.path) / "src" / "a.py").write_text("value = 2\n", encoding="utf-8")
    (Path(rec.path) / "src" / "b.py").write_text("name = 'changed'\n", encoding="utf-8")
    done = store.finish(rec.id, "task-1 done")
    assert done.state == "committed"
    assert done.changed_files == ["src/a.py", "src/b.py"]
    assert done.out_of_scope_files == ["src/b.py"]
    assert done.lines_added == 2
    assert done.lines_deleted == 2

    # 支持通过 task_id 自动解析
    st = store.status("task-1")
    assert st["id"] == rec.id
    assert st["applicable"] is True
    assert st["dirty_overlaps"] == []


def test_worktree_overlap_check_apply_checkpoint_and_cleanup(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    store = WorktreeStore(repo)

    w1 = store.create("wt-task-1", task_id="task-1", write_scopes=["src/a.py"])
    w2 = store.create("wt-task-2", task_id="task-2", write_scopes=["src/a.py"])

    (Path(w1.path) / "src" / "a.py").write_text("value = 10\n", encoding="utf-8")
    (Path(w2.path) / "src" / "a.py").write_text("value = 20\n", encoding="utf-8")
    store.finish(w1.id, "task-1")
    store.finish(w2.id, "task-2")

    # 兄弟树重叠检测
    st1 = store.status(w1.id)
    assert w2.id in st1["sibling_overlaps"]
    assert "src/a.py" in st1["sibling_overlaps"][w2.id]

    # 主工作区脏文件重叠检测
    (repo / "src" / "a.py").write_text("value = 999\n", encoding="utf-8")
    st1_dirty = store.status(w1.id)
    assert "src/a.py" in st1_dirty["dirty_overlaps"]
    assert st1_dirty["applicable"] is False

    # 预检冲突
    chk = store.apply(w1.id, check_only=True)
    assert chk["applicable"] is False
    assert chk["conflicts"]

    # 实际应用冲突不脏主工作区并置为 conflict
    with pytest.raises(WorktreeError) as exc_info:
        store.apply(w1.id)
    assert exc_info.value.code == ERR_CONFLICT
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "value = 999\n"
    assert store.resolve(w1.id).state == "conflict"

    # 还原主工作区后正常 apply，自动拍 checkpoint 并清理
    (repo / "src" / "a.py").write_text("value = 1\n", encoding="utf-8")
    applied = store.apply(w1.id, cleanup=True)
    assert applied["applied"] is True
    assert applied["applied_checkpoint"] is not None
    assert applied["cleaned"] is True
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "value = 10\n"
    assert store.resolve(w1.id).state == "merged"
    assert not Path(w1.path).exists()


def test_worktree_rm_guard_prune_and_remote_error(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    store = WorktreeStore(repo)

    # 远程工作区明确报错
    with pytest.raises(WorktreeError) as remote_exc:
        store.create("wt-remote", remote=object())
    assert remote_exc.value.code == ERR_UNSUPPORTED_REMOTE

    # 未合并改动拒绝直接 rm
    w = store.create("wt-keep")
    (Path(w.path) / "src" / "a.py").write_text("value = 42\n", encoding="utf-8")
    store.finish(w.id, "keep")
    with pytest.raises(WorktreeError) as rm_exc:
        store.rm(w.id)
    assert rm_exc.value.code == ERR_HAS_CHANGES

    # 强制删除后 prune 清理元文件与孤儿目录
    store.rm(w.id, force=True)
    orphan = store.base_dir / "orphan-dir"
    orphan.mkdir(parents=True)
    (orphan / "tmp.txt").write_text("x", encoding="utf-8")
    preview = store.prune(dry_run=True)
    assert preview["count"] >= 2
    assert orphan.exists()

    pruned = store.prune(dry_run=False)
    assert pruned["count"] >= 2
    assert not orphan.exists()
    with pytest.raises(WorktreeError) as nf:
        store.resolve(w.id)
    assert nf.value.code == ERR_NOT_FOUND


def test_worktree_cli_json_envelope(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    runner = CliRunner()

    res_create = runner.invoke(
        main,
        [
            "worktree",
            "create",
            "wt-cli",
            "--task",
            "task-7",
            "--scope",
            "src/",
            "--cwd",
            str(repo),
            "--json",
        ],
    )
    assert res_create.exit_code == 0, res_create.output
    created = json.loads(res_create.output)
    assert created["ok"] is True
    assert created["data"]["id"] == "wt-cli"

    res_list = runner.invoke(main, ["worktree", "list", "--cwd", str(repo), "--json"])
    assert res_list.exit_code == 0
    listed = json.loads(res_list.output)
    assert listed["ok"] is True
    assert any(row["id"] == "wt-cli" for row in listed["data"])

    res_missing = runner.invoke(main, ["worktree", "status", "nope", "--cwd", str(repo), "--json"])
    assert res_missing.exit_code == 1
    err = json.loads(res_missing.output)
    assert err["ok"] is False
    assert err["error"]["code"] == ERR_NOT_FOUND
