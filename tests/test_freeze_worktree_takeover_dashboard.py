"""验证会话级联冻结、子进程 PID 登记、Worktree 清理/组合验证展示、分支接管 RPC 与治理策略保存。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.branch.handoff import HandoffStore, build_manifest
from xsgent.agent.freeze import CURRENT_FREEZE_SESSION_ID, SessionFreezeRegistry
from xsgent.agent.git_state import WORKTREE_DIR, Repo
from xsgent.agent.worktrees import WorktreeStore
from xsgent.app.branch_tree import build_branch_tree, clear_branch_tree_cache
from xsgent.app.preferences import load_tui_settings, save_settings
from xsgent.app.settings import SettingsSaveRequest, save_all_settings
from xsgent.config import Settings
from xsgent.web.ops.turns import handle_branch_takeover, handle_worktree
from xsgent.web.protocol import BranchTakeoverRequest, WorktreeRequest


def _init_git_repo(root: Path) -> Repo:
    repo = Repo(root)
    repo.run("init", "-b", "main")
    repo.run("config", "user.email", "test@example.com")
    repo.run("config", "user.name", "Test")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    return repo


def test_freeze_registry_cascades_to_children_and_context_pids() -> None:
    reg = SessionFreezeRegistry()
    events: list[tuple[str, bool]] = []
    reg.add_listener(lambda sid, payload: events.append((sid, bool(payload.get("frozen")))))

    reg.link_child("parent-1", "child-a")
    tok = CURRENT_FREEZE_SESSION_ID.set("child-a")
    try:
        reg.register_pid(None, 999999)
    finally:
        CURRENT_FREEZE_SESSION_ID.reset(tok)

    snap = reg.freeze("parent-1", reason="测试暂停")
    assert snap["frozen"] is True
    assert snap["frozen_children"] == 1
    assert snap["tracked_pids"] == 1
    assert reg.is_frozen("child-a") is True
    assert events[-1] == ("parent-1", True)

    # 父会话已冻结时新派生的子会话应立即同步冻结
    reg.link_child("parent-1", "child-b")
    assert reg.is_frozen("child-b") is True

    res = reg.unfreeze("parent-1")
    assert res["frozen"] is False
    assert reg.is_frozen("child-a") is False
    assert reg.is_frozen("child-b") is False
    assert events[-1] == ("parent-1", False)

    reg.unregister_pid("child-a", 999999)
    reg.unlink_child("parent-1", "child-a")
    reg.unlink_child("parent-1", "child-b")
    assert reg.snapshot("parent-1")["tracked_pids"] == 0


def test_branch_tree_reports_composition_check_and_prune_candidates(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    store = WorktreeStore(tmp_path)
    rec = store.create("feature-a")
    rec.composition_check = {"status": "passed", "ok": True, "summary": "pytest ok"}
    rec.state = "merged"
    store._save(rec)

    # 额外制造一个无元数据的孤儿目录
    (tmp_path / WORKTREE_DIR / "orphan-dir").mkdir(parents=True, exist_ok=True)
    clear_branch_tree_cache()

    tree = build_branch_tree(tmp_path, include_all=True)
    assert tree["available"] is True
    assert tree["pruneCandidates"] == 2
    assert len(tree["branches"]) == 1
    assert tree["branches"][0]["compositionCheck"] == {
        "status": "passed",
        "ok": True,
        "summary": "pytest ok",
    }


def test_worktree_prune_publishes_worktrees_event(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / WORKTREE_DIR / "orphan-x").mkdir(parents=True, exist_ok=True)

    published: list[dict[str, Any]] = []

    class _Session:
        id = "sess-wt-1"
        remote = None

        def record_telemetry(self, *_a: Any, **_kw: Any) -> None:
            pass

    class _View:
        root = tmp_path
        session = _Session()

    class _Hub:
        async def ensure_view(self, _args: Any) -> _View:
            return _View()

        def publish(self, _view: Any, event: dict[str, Any]) -> None:
            published.append(event)

    req = WorktreeRequest(session="sess-wt-1", action="prune", dryRun=False)
    res = asyncio.run(handle_worktree(_Hub(), None, req))  # type: ignore[arg-type]
    assert res["ok"] is True
    assert any(ev.get("type") == "worktrees" and ev.get("action") == "prune" for ev in published)
    assert not (tmp_path / WORKTREE_DIR / "orphan-x").exists()


def test_branch_takeover_rpc_deduplicates_by_handoff_and_revision(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    store = WorktreeStore(tmp_path)
    wt = store.create("worker-1")
    wt_root = wt.to_worktree().path

    hstore = HandoffStore(wt_root)
    hid = hstore.next_handoff_id()
    manifest, untracked = build_manifest(
        handoff_id=hid,
        revision=1,
        run_id="run-old-1",
        root=wt_root,
        task_id="task-1",
        worktree_id=wt.id,
        elapsed_ms=1000,
        remaining_ms=5000,
        settled=True,
    )
    hstore.save(manifest, untracked=untracked)

    telemetry: list[tuple[str, dict[str, Any]]] = []

    class _Session:
        id = "sess-takeover-1"
        remote = None
        def __init__(self) -> None:
            self.subagents: dict[str, Any] = {}

        def record_telemetry(self, event_type: str, payload: dict[str, Any]) -> None:
            telemetry.append((event_type, payload))

    class _View:
        root = tmp_path
        session = _Session()

    class _Hub:
        async def ensure_view(self, _args: Any) -> _View:
            return _View()

        def publish(self, _view: Any, _event: dict[str, Any]) -> None:
            pass

        def subagent_rows(self, _view: Any) -> list[Any]:
            return []

    req = BranchTakeoverRequest(
        session="sess-takeover-1",
        handoffId=hid,
        worktreeId=wt.id,
    )
    first = asyncio.run(handle_branch_takeover(_Hub(), None, req))  # type: ignore[arg-type]
    assert first["ok"] is True
    assert first["state"] == "claimed"
    assert first["deduplicated"] is False

    second = asyncio.run(handle_branch_takeover(_Hub(), None, req))  # type: ignore[arg-type]
    assert second["ok"] is True
    assert second["deduplicated"] is True
    assert second["new_run_id"] == first["new_run_id"]
    assert any(t[0] == "branch/takeover" for t in telemetry)


def test_policy_modes_and_worktree_post_apply_cmd_persist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    base = Settings(api_key=SecretStr("test-key"))
    res = save_all_settings(
        SettingsSaveRequest(
            base=base,
            current=base,
            model=base.model,
            base_url=base.base_url,
            proxy=base.proxy or "",
            judge_model=base.judge_model or "",
            user_name=base.user_name,
            agent_name=base.agent_name,
            worktree_post_apply_cmd="uv run pytest -q",
            policy_modes={
                "branch_budget_mode": "observe",
                "request_guard_mode": "enforce",
            },
            config_file_path=tmp_path / "config.toml",
        )
    )
    assert res.settings.worktree_post_apply_cmd == "uv run pytest -q"
    assert res.settings.branch_budget_mode == "observe"
    assert res.settings.request_guard_mode == "enforce"

    save_settings(base, res.settings)
    reloaded = load_tui_settings(base)
    assert reloaded.worktree_post_apply_cmd == "uv run pytest -q"
    assert reloaded.branch_budget_mode == "observe"
    assert reloaded.request_guard_mode == "enforce"
