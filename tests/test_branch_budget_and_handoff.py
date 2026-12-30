"""设计 0030 A2（P0-1a）：预算假时钟、阈值旁路、交接清单与只读预检。"""

from __future__ import annotations

import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from pydantic import SecretStr

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch.budget import BudgetSupervisor
from xsgent.agent.branch.handoff import (
    HandoffError,
    HandoffManifest,
    HandoffStore,
    build_manifest,
    verify_manifest,
)
from xsgent.agent.session import SessionStore
from xsgent.agent.toolchain.lease import TaskLeaseManager
from xsgent.agent.tools import build_default_registry
from xsgent.app.branch_recovery import precheck_recovery
from xsgent.config import RuntimePolicy, Settings, policy_from_settings
from xsgent.llm import LLM, AssistantTurn, StreamEvent, ToolCall, TurnComplete


class _Clock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def test_budget_thresholds_once_and_multi_crossing() -> None:
    """单次阻塞跨过多个阈值时全部触发；同一阈值每 run 只触发一次。"""
    clock = _Clock()
    sup = BudgetSupervisor(budget_ms=100_000, mode="enforce", clock=clock)
    assert sup.tick() == []
    clock.advance(55)
    actions = sup.tick(phase="model", evidence={"dirty": "a"})
    assert [a.threshold for a in actions] == ["50"]
    assert actions[0].decision == "snapshot"
    assert actions[0].phase == "model"
    assert sup.tick() == []
    clock.advance(45)
    actions = sup.tick(phase="tool", evidence={"dirty": "b"})
    assert [a.threshold for a in actions] == ["75", "90", "expired"]
    assert actions[0].decision == "converge_hint"
    assert actions[1].decision == "handoff"
    assert actions[2].decision == "expire"
    assert sup.tick() == []
    payload = actions[1].event_payload("run-1")
    assert set(payload) >= {
        "run_id",
        "threshold",
        "elapsed_ms",
        "remaining_ms",
        "phase",
        "evidence_refs",
        "decision",
        "extension_ms",
    }
    assert payload["phase"] == "tool"


def test_budget_no_progress_blocks_renewal_and_renewal_wrap_up() -> None:
    """无进展连续区间不续期；有进展时只续期一次并在续期量 10% 剩余处收尾。"""
    clock = _Clock()
    stalled = BudgetSupervisor(
        budget_ms=100_000,
        hard_cap_ms=700_000,
        mode="enforce",
        extension_enabled=True,
        extension_ms=600_000,
        clock=clock,
    )
    clock.advance(50)
    stalled.tick(evidence={"dirty": "a"})
    clock.advance(25)
    stalled.tick(evidence={"dirty": "a"})
    clock.advance(25)
    actions = stalled.tick(evidence={"dirty": "a"})
    assert next(a for a in actions if a.threshold == "90").decision == "handoff"
    assert not stalled.extension_used

    clock = _Clock()
    renewed = BudgetSupervisor(
        budget_ms=100_000,
        hard_cap_ms=700_000,
        mode="enforce",
        extension_enabled=True,
        extension_ms=600_000,
        clock=clock,
    )
    clock.advance(50)
    renewed.tick(evidence={"dirty": "a"})
    clock.advance(25)
    renewed.tick(evidence={"dirty": "b"})
    clock.advance(15)
    actions = renewed.tick(evidence={"dirty": "c"})
    renew = next(a for a in actions if a.threshold == "90")
    assert renew.decision == "renew" and renew.extension_ms == 600_000
    assert renewed.extension_used and renewed.remaining_ms() > 500_000
    # 续期后距结束 10% 续期量（60s）进入收尾
    clock.advance(550)
    wrap = renewed.tick()
    assert [a.threshold for a in wrap] == ["renewal_10"]
    assert wrap[0].decision == "wrap_up"
    # 续期不递归
    clock.advance(60)
    expired = renewed.tick()
    assert [a.threshold for a in expired] == ["expired"]
    assert renewed.can_renew() is False


def test_budget_short_cap_never_extends() -> None:
    """显式短上限（H=B）不能续期：extension_ceiling 为 0。"""
    clock = _Clock()
    sup = BudgetSupervisor(
        budget_ms=60_000,
        hard_cap_ms=60_000,
        mode="enforce",
        extension_enabled=True,
        extension_ms=600_000,
        clock=clock,
    )
    assert sup.extension_enabled is False
    clock.advance(50)
    sup.tick(evidence={"dirty": "a"})
    clock.advance(4)
    actions = sup.tick(evidence={"dirty": "b"})
    assert next(a for a in actions if a.threshold == "90").decision == "handoff"
    assert not sup.extension_used
    clock.advance(6)
    assert [a.threshold for a in sup.tick()] == ["expired"]


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=root, check=True)
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)


def test_handoff_manifest_roundtrip_and_stale(tmp_path: Path) -> None:
    """清单原子保存、递增 revision、可重新加载；工作树哈希变化标 stale。"""
    _init_repo(tmp_path)
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    (tmp_path / "new.txt").write_text("untracked\n", encoding="utf-8")
    store = HandoffStore(tmp_path)
    handoff_id = store.next_handoff_id()
    assert handoff_id == "h-1"
    manifest, untracked = build_manifest(
        handoff_id=handoff_id,
        run_id="run-1",
        revision=store.next_revision(handoff_id),
        root=tmp_path,
        task_id="task-1",
        base_commit="abc",
        pending_acceptance=["a2"],
        elapsed_ms=1080_000,
        remaining_ms=120_000,
        settled=False,
        policy_version=1,
    )
    ref = store.save(manifest, untracked=untracked)
    assert ref.startswith(".xsgent/handoffs/h-1/rev-1.json")
    loaded = store.load(ref)
    assert loaded.handoff_id == "h-1" and loaded.run_id == "run-1"
    assert loaded.head == manifest.head and loaded.head
    assert "a.txt" in loaded.changed_paths and "new.txt" in loaded.changed_paths
    assert loaded.dirty_digest and loaded.untracked_manifest_ref
    assert (tmp_path / loaded.untracked_manifest_ref).is_file()
    required = {
        "schema_v",
        "handoff_id",
        "run_id",
        "revision",
        "task_id",
        "worktree_id",
        "base_commit",
        "head",
        "dirty_digest",
        "changed_paths",
        "untracked_manifest_ref",
        "checkpoint_ref",
        "verification_refs",
        "pending_acceptance",
        "inflight_effects",
        "lease_epoch",
        "elapsed_ms",
        "remaining_ms",
        "settled",
        "policy_version",
    }
    assert required <= set(json.loads((tmp_path / ref).read_text(encoding="utf-8")))
    assert verify_manifest(loaded, tmp_path)["state"] == "valid"
    assert store.next_revision(handoff_id) == 2
    # 清单没有复制文件内容
    raw = (tmp_path / ref).read_text(encoding="utf-8")
    assert "untracked\\n" not in raw
    # 工作树再变即 stale
    (tmp_path / "a.txt").write_text("three\n", encoding="utf-8")
    check = verify_manifest(loaded, tmp_path)
    assert check["state"] == "stale" and "dirty_mismatch" in check["reasons"]


def test_handoff_save_failure_reports_error(tmp_path: Path, monkeypatch: Any) -> None:
    """写入失败（磁盘满/权限）抛 HandoffError，不伪造成功。"""
    _init_repo(tmp_path)
    store = HandoffStore(tmp_path, directory=tmp_path / "blocked")
    (tmp_path / "blocked").write_text("not a dir", encoding="utf-8")
    manifest = HandoffManifest(handoff_id="h-1", run_id="run-1")
    with pytest.raises(HandoffError) as exc_info:
        store.save(manifest)
    assert exc_info.value.code == "HANDOFF_SAVE_FAILED"


def test_precheck_recovery_readonly_and_blockers(tmp_path: Path) -> None:
    """只读预检不改文件与租约；写者存活、租约占用、越界路径、工作树缺失都拦截。"""
    _init_repo(tmp_path)
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    store = HandoffStore(tmp_path)
    manifest, untracked = build_manifest(
        handoff_id="h-1",
        run_id="run-1",
        revision=1,
        root=tmp_path,
        task_id="task-1",
    )
    store.save(manifest, untracked=untracked)
    assert not (tmp_path / ".xsgent" / "task-leases.json").exists()
    ok = precheck_recovery(tmp_path, manifest)
    assert ok["recoverable"] is True and ok["state"] == "recoverable"
    assert not (tmp_path / ".xsgent" / "task-leases.json").exists()
    alive = precheck_recovery(tmp_path, manifest, writer_alive=True)
    assert alive["recoverable"] is False and "writer_alive" in alive["reasons"]
    # 另一写者持有租约时拦截
    manager = TaskLeaseManager(tmp_path)
    lease1 = manager.acquire("task-1", "other-writer")
    held = precheck_recovery(tmp_path, manifest, lease_manager=manager)
    assert "lease_held" in held["reasons"]
    manager.release("task-1", lease1.lease_id, "other-writer", lease1.epoch)
    lease2 = manager.acquire("task-1", "other-writer")
    assert lease2.epoch == lease1.epoch + 1
    manager.release("task-1", lease2.lease_id, "other-writer", lease2.epoch)
    behind = precheck_recovery(
        tmp_path,
        HandoffManifest.from_dict({**manifest.to_dict(), "lease_epoch": lease2.epoch + 1}),
        lease_manager=manager,
    )
    assert "lease_epoch_behind" in behind["reasons"]
    bad_scope = precheck_recovery(
        tmp_path,
        HandoffManifest.from_dict({**manifest.to_dict(), "changed_paths": ["../escape"]}),
    )
    assert "scope_outside:../escape" in bad_scope["reasons"]
    missing = precheck_recovery(tmp_path / "missing", manifest)
    assert "worktree_missing" in missing["reasons"]


def test_policy_defaults_off_and_snapshot_immutable() -> None:
    """策略默认启用分级稳健配置；快照不可变，配置解析后保持单源。"""
    settings = Settings(api_key=SecretStr(""), model="m")
    policy = policy_from_settings(settings)
    assert policy.branch_budget_mode == "enforce"
    assert policy.file_hint_mode == "observe"
    assert policy.read_budget_mode == "observe"
    assert policy.request_guard_mode == "enforce"
    assert policy.claim_gate_mode == "enforce"
    assert policy.effort_policy_mode == "observe"
    assert policy.branch_budget_extension_enabled is False
    with pytest.raises(ValueError):
        policy.branch_budget_mode = "enforce"  # type: ignore[misc]
    explicit = RuntimePolicy(
        branch_budget_mode="observe",
        branch_budget_extension_enabled=True,
        branch_budget_hard_cap_seconds=1800,
    )
    assert explicit.mode("branch_budget_mode") == "observe"
    assert explicit.mode("unknown_field") == "off"


class _BudgetLLM:
    """主回合：spawn(wait=False) → branch_wait → 完成；子回合挂起等待预算到期。"""

    model_name = "test-model"

    def __init__(self) -> None:
        self.main_step = 0

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        names = {t["function"]["name"] for t in tools or []}
        if "branch_spawn" not in names:
            await __import__("asyncio").sleep(3600)
            yield TurnComplete(AssistantTurn("never"))
            return
        self.main_step += 1
        if self.main_step == 1:
            calls = [
                ToolCall(
                    "w1",
                    "branch_spawn",
                    json.dumps(dict(name="slow", description="长任务", prompt="做", wait=False)),
                )
            ]
        elif self.main_step == 2:
            calls = [ToolCall("w2", "branch_wait", '{"branch_ids":["slow"]}')]
        else:
            calls = []
        yield TurnComplete(AssistantTurn("" if calls else "完成", calls))


@pytest.mark.parametrize("mode", ["observe", "enforce"])
async def test_branch_budget_integration_emits_events_and_handoff(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    """策略 observe/enforce 下输出 budget_checked 与 handoff 清单，超时后收口。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    _init_repo(tmp_path)
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    policy = RuntimePolicy(branch_budget_mode=mode)
    agent = make_agent(
        llm=cast(LLM, _BudgetLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        # Exercise real thresholds without letting Git/worktree startup under
        # parallel CI consume the entire synthetic sub-second branch budget.
        branch_timeout_seconds=1.5,
        policy=policy,
    )
    try:
        assert await agent.run(session, "开始") == "完成"
    finally:
        await agent.aclose()
    events = store.read_events(session.id)
    checked = [e for e in events if e["type"] == "branch/budget_checked"]
    thresholds = [e["threshold"] for e in checked]
    assert "50" in thresholds and "75" in thresholds and "90" in thresholds
    assert len({(e["run_id"], e["threshold"]) for e in checked}) == len(checked)
    for row in checked:
        assert row["run_id"] and row["phase"]
        assert {"elapsed_ms", "remaining_ms", "evidence_refs", "decision", "extension_ms"} <= set(
            row
        )
    handoffs = [e for e in events if e["type"] == "branch/handoff"]
    saved = [e for e in handoffs if e["state"] == "saved"]
    assert saved and any(e["reason"] == "final" for e in saved)
    final = next(e for e in saved if e["reason"] == "final")
    ref = tmp_path / final["manifest_ref"]
    manifest = json.loads(ref.read_text(encoding="utf-8"))
    assert manifest["settled"] is True
    assert manifest["head"] == manifest["head"] and manifest["head"]
    completed = [e for e in events if e["type"] == "branch/completed"][-1]
    assert completed["status"] == "timeout"
    assert completed["run_id"] == checked[0]["run_id"]
