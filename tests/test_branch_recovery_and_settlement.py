"""设计 0030 A3（P0-1b）：到期结算、单写者接管、去重与可选续期。"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from _runtime_factories import make_agent

from xsgent.agent import background
from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch.handoff import (
    HandoffManifest,
    HandoffStore,
    build_manifest,
    verify_manifest,
)
from xsgent.agent.loop import settle_branch_writers
from xsgent.agent.session import SessionStore
from xsgent.agent.toolchain.lease import TaskLeaseManager
from xsgent.agent.tools import build_default_registry
from xsgent.app.branch_recovery import claim_recovery
from xsgent.config import RuntimePolicy
from xsgent.llm import LLM, AssistantTurn, StreamEvent, ToolCall, TurnComplete


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=root, check=True)
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)


def _saved_manifest(
    root: Path,
    *,
    task_id: str = "task-1",
    handoff_id: str = "h-1",
    revision: int = 1,
    worktree_id: str | None = "wt-1",
    **overrides: Any,
) -> HandoffManifest:
    (root / "a.txt").write_text(f"dirty-{revision}\n", encoding="utf-8")
    (root / "new.txt").write_text("untracked\n", encoding="utf-8")
    manifest, untracked = build_manifest(
        handoff_id=handoff_id,
        run_id="run-old",
        revision=revision,
        root=root,
        task_id=task_id,
        worktree_id=worktree_id,
        elapsed_ms=80_000,
        remaining_ms=20_000,
        pending_acceptance=["a2"],
        settled=False,
    )
    for key, value in overrides.items():
        setattr(manifest, key, value)
    HandoffStore(root).save(manifest, untracked=untracked)
    return manifest


def test_claim_recovery_success_dedupe_and_other_holder(tmp_path: Path) -> None:
    """单写者接管：首次成功，同持有者重复点击去重，其他持有者被拒。"""
    _init_repo(tmp_path)
    manifest = _saved_manifest(tmp_path, worktree_id="wt-1")
    result = claim_recovery(tmp_path, manifest, holder="alice")
    assert result["ok"] is True and result["state"] == "claimed"
    assert result["old_run_id"] == "run-old"
    assert result["parent_run_id"] == "run-old"
    assert result["new_run_id"].startswith("run-")
    assert result["lease_epoch"] == 1
    assert result["dispatched_items"] == ["a2"]
    assert result["inherited_elapsed_ms"] == 80_000
    assert result["inherited_remaining_ms"] == 20_000
    assert result["budget_ms"] == 20_000
    assert result["apply_authorized"] is False
    again = claim_recovery(tmp_path, manifest, holder="alice")
    assert again["ok"] is True and again["deduplicated"] is True
    assert again["lease_id"] == result["lease_id"]
    assert again["new_run_id"] == result["new_run_id"]
    other = claim_recovery(tmp_path, manifest, holder="bob")
    assert other["ok"] is False and other["state"] == "already_claimed"
    status = TaskLeaseManager(tmp_path).status("task-1")
    lease = status["leases"]["task-1"]
    assert lease["status"] == "active" and lease["holder"] == "alice"
    assert lease["epoch"] == 1


def test_claim_recovery_explicit_budget_and_restart_verification(tmp_path: Path) -> None:
    """操作者显式预算覆盖继承；进程重启后从磁盘重载仍能核对变更与去重。"""
    _init_repo(tmp_path)
    manifest = _saved_manifest(tmp_path, worktree_id="wt-1")
    result = claim_recovery(tmp_path, manifest, holder="alice", explicit_budget_ms=60_000)
    assert result["ok"] and result["budget_ms"] == 60_000
    assert result["explicit_budget_ms"] == 60_000
    # 模拟重启：重新从磁盘加载清单并核对
    reloaded = HandoffStore(tmp_path).load("h-1")
    assert reloaded.revision == manifest.revision and reloaded.head == manifest.head
    assert verify_manifest(reloaded, tmp_path)["state"] == "valid"
    dedup = claim_recovery(tmp_path, "h-1", holder="alice")
    assert dedup["deduplicated"] is True and dedup["new_run_id"] == result["new_run_id"]
    # 进程重启后工作树被人改写：核对能发现 stale
    (tmp_path / "a.txt").write_text("changed-after-restart\n", encoding="utf-8")
    assert verify_manifest(reloaded, tmp_path)["state"] == "stale"


def test_claim_recovery_blocks_and_releases_lease(tmp_path: Path) -> None:
    """过期快照/旧 revision/未结算副作用/关键输入变化/远端降级都拒绝，失败释放新租约。"""
    _init_repo(tmp_path)
    manifest = _saved_manifest(tmp_path, worktree_id="wt-1")

    # 工作树变化后 snapshot 过期：预检即拦截，不领取租约
    (tmp_path / "a.txt").write_text("stale\n", encoding="utf-8")
    stale = claim_recovery(tmp_path, manifest, holder="alice")
    assert stale["ok"] is False and "dirty_mismatch" in stale["reasons"]
    assert TaskLeaseManager(tmp_path).status("task-1")["leases"] == {}

    # 恢复树内容一致但清单已有更新 revision：取得租约后锁内重查失败并释放
    (tmp_path / "a.txt").write_text("dirty-1\n", encoding="utf-8")
    store = HandoffStore(tmp_path)
    rev2, untracked2 = build_manifest(
        handoff_id="h-1",
        run_id="run-old",
        revision=2,
        root=tmp_path,
        task_id="task-1",
        worktree_id="wt-1",
        remaining_ms=20_000,
    )
    store.save(rev2, untracked=untracked2)
    changed = claim_recovery(tmp_path, manifest, holder="alice")
    assert changed["ok"] is False and "revision_changed" in changed["reasons"]
    lease = TaskLeaseManager(tmp_path).status("task-1")["leases"]["task-1"]
    assert lease["status"] == "released"
    ok2 = claim_recovery(tmp_path, rev2, holder="alice")
    assert ok2["ok"] is True and ok2["lease_epoch"] == 2

    # 另有任务：inflight_effects 非空，取得租约后释放
    root2 = tmp_path / "r2"
    root2.mkdir()
    _init_repo(root2)
    inflight_manifest = _saved_manifest(
        root2, task_id="task-2", handoff_id="h-1", inflight_effects=["cmd-1"]
    )
    inflight = claim_recovery(root2, inflight_manifest, holder="alice")
    assert inflight["ok"] is False and "inflight_effects" in inflight["reasons"]
    lease2 = TaskLeaseManager(root2).status("task-2")["leases"]["task-2"]
    assert lease2["status"] == "released"

    # 关键输入不匹配：失败并释放
    root3 = tmp_path / "r3"
    root3.mkdir()
    _init_repo(root3)
    manifest3 = _saved_manifest(root3, task_id="task-3", handoff_id="h-1")
    mismatch = claim_recovery(
        root3,
        manifest3,
        holder="alice",
        critical_inputs={"a.txt": "0" * 64},
    )
    assert mismatch["ok"] is False
    assert "critical_changed:a.txt" in mismatch["reasons"]
    assert TaskLeaseManager(root3).status("task-3")["leases"]["task-3"]["status"] == "released"

    # pending_settlement / 远端 / 非隔离工作树均拦截
    pending_manifest = HandoffManifest.from_dict({**manifest.to_dict(), "pending_settlement": True})
    pending = claim_recovery(tmp_path, pending_manifest, holder="alice")
    assert pending["ok"] is False and "pending_settlement" in pending["reasons"]
    remote = claim_recovery(tmp_path, manifest, holder="alice", remote=True)
    assert remote["state"] == "unsupported" and "remote_unsupported" in remote["reasons"]
    shared = HandoffManifest.from_dict({**manifest.to_dict(), "worktree_id": None})
    shared_res = claim_recovery(tmp_path, shared, holder="alice")
    assert shared_res["state"] == "unsupported"
    assert "isolated_worktree_required" in shared_res["reasons"]


def test_claim_recovery_single_writer_race(tmp_path: Path) -> None:
    """同树两人并发抢占仅一人成功（锁 + 租约 epoch）。"""
    _init_repo(tmp_path)
    manifest = _saved_manifest(tmp_path, worktree_id="wt-1")
    barrier = asyncio.Event()

    async def run_both() -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        barrier.set()
        tasks = [
            loop.run_in_executor(
                None, lambda h=holder: claim_recovery(tmp_path, manifest, holder=h)
            )
            for holder in ("alice", "bob")
        ]
        return list(await asyncio.gather(*tasks))

    results = asyncio.run(run_both())
    assert sum(1 for r in results if r["ok"]) == 1
    failed = [r for r in results if not r["ok"]]
    assert failed and failed[0]["state"] in ("already_claimed", "lease_denied", "blocked")
    lease = TaskLeaseManager(tmp_path).status("task-1")["leases"]["task-1"]
    assert lease["status"] == "active" and lease["epoch"] == 1
    assert sorted(lease["holder"] for _ in [0]) == [lease["holder"]]


async def test_settle_branch_writers_grace_and_pending(tmp_path: Path) -> None:
    """取消清理宽限内仍有后台写者→pending_settlement；退出后清除。"""
    job_id = "job-pending-test"
    fake = SimpleNamespace(returncode=None)
    background.JOBS.jobs[job_id] = cast(Any, fake)
    try:
        pending = await settle_branch_writers(0.05, job_ids=[job_id])
        assert pending is True
        fake.returncode = 0
        assert await settle_branch_writers(0.05, job_ids=[job_id]) is False
        # 不在本次 run 的后台任务不误伤
        other = SimpleNamespace(returncode=None)
        background.JOBS.jobs["job-other"] = cast(Any, other)
        assert await settle_branch_writers(0.01, job_ids=[job_id]) is False
        background.JOBS.jobs.pop("job-other", None)
    finally:
        background.JOBS.jobs.pop(job_id, None)


class _RenewLLM:
    """子分支先在 0.22s 后写一个文件形成进展，随后挂起；主回合 spawn→wait→完成。"""

    model_name = "test-model"

    def __init__(self, spawn_args: dict[str, Any] | None = None) -> None:
        self.main_step = 0
        self.child_step = 0
        self.spawn_args = spawn_args or {}

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        names = {t["function"]["name"] for t in tools or []}
        if "branch_spawn" not in names:
            self.child_step += 1
            if self.child_step == 1:
                await asyncio.sleep(1.1)
                args = json.dumps({"path": "progress.txt", "content": "hello\n"})
                yield TurnComplete(AssistantTurn("", [ToolCall("c1", "write_file", args)]))
                return
            await asyncio.sleep(3600)
            yield TurnComplete(AssistantTurn("never"))
            return
        self.main_step += 1
        if self.main_step == 1:
            payload = dict(
                name="slow", description="长任务", prompt="做", wait=False, **self.spawn_args
            )
            calls = [ToolCall("w1", "branch_spawn", json.dumps(payload))]
        elif self.main_step == 2:
            calls = [ToolCall("w2", "branch_wait", '{"branch_ids":["slow"]}')]
        else:
            calls = []
        yield TurnComplete(AssistantTurn("" if calls else "完成", calls))


async def test_branch_budget_renewal_and_short_cap(tmp_path: Path, monkeypatch: Any) -> None:
    """普通任务 90% 有进展时续期一次并在续期量 10% 剩处收尾；显式短上限不续期。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    _init_repo(tmp_path)
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    policy = RuntimePolicy(
        branch_budget_mode="enforce",
        branch_budget_extension_enabled=True,
        branch_budget_extension_seconds=600,
        branch_budget_hard_cap_seconds=4,
    )
    agent = make_agent(
        llm=cast(LLM, _RenewLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        branch_timeout_seconds=2.0,
        policy=policy,
    )
    try:
        assert await agent.run(session, "开始") == "完成"
    finally:
        await agent.aclose()
    events = store.read_events(session.id)
    started = next(e for e in events if e["type"] == "branch/run_started")
    assert started["effective_budget_ms"] == 2000
    assert started["hard_cap_ms"] == 4000
    checked = [e for e in events if e["type"] == "branch/budget_checked"]
    at90 = next(e for e in checked if e["threshold"] == "90")
    assert at90["decision"] == "renew" and at90["extension_ms"] == 2000
    assert any(e["threshold"] == "renewal_10" and e["decision"] == "wrap_up" for e in checked)
    assert any(e["threshold"] == "expired" and e["decision"] == "expire" for e in checked)
    final = next(e for e in events if e["type"] == "branch/handoff" and e.get("reason") == "final")
    manifest = json.loads((tmp_path / final["manifest_ref"]).read_text(encoding="utf-8"))
    assert manifest["settled"] is True
    assert manifest["pending_settlement"] is False
    assert final["cleanup_ms"] >= 0
    assert (tmp_path / "progress.txt").read_text(encoding="utf-8") == "hello\n"

    # 显式短超时不得放宽硬上限 H；普通任务才按显式配置放宽
    from xsgent.agent.branch.models import BranchSpec

    short_handle = SimpleNamespace(
        snapshot=SimpleNamespace(role=None),
        spawn_spec=BranchSpec(name="short", description="短任务", prompt="做", timeout_seconds=1),
        reviewer_of=None,
    )
    # 显式超时与全局较小值取小，且硬上限 H 不放宽；普通任务才按显式配置放宽
    assert agent._branch_budget_ms(cast(Any, short_handle)) == (1000, 1000)
    normal_handle = SimpleNamespace(
        snapshot=SimpleNamespace(role=None),
        spawn_spec=BranchSpec(name="normal", description="普通任务", prompt="做"),
        reviewer_of=None,
    )
    assert agent._branch_budget_ms(cast(Any, normal_handle)) == (2000, 4000)
