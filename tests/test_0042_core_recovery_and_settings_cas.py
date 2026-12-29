"""0042 稳定化专项测试：Core 跨进程写者租约/恢复/交付四重一致性（R1–R3）与设置 CAS（W3）。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.storage.writer_lease import (
    DeliveryConsistencyError,
    DeliverySnapshot,
    SettlementLedger,
    SettlementReconcileError,
    WorktreeBusyError,
    WriterFenceError,
    WriterLeaseError,
    WriterLeaseManager,
    is_heartbeat_stale,
    reconcile_delivery_intent,
    verify_delivery_consistency,
)
from xsgent.app.settings import SettingsSaveRequest, save_all_settings
from xsgent.app.settings_cas import (
    SettingsConflictError,
    compute_settings_revision,
    lookup_committed_operation,
    run_settings_cas_transaction,
)
from xsgent.config import Settings
from xsgent.web.hub_types import HubError
from xsgent.web.ops.settings import handle_settings_get, handle_settings_save
from xsgent.web.protocol import SettingsGetRequest
from xsgent.web.protocol import SettingsSaveRequest as WebSettingsSaveRequest

# ---------------------------------------------------------------------------
# 42-R1: 跨进程写者所有权与 fencing 代际
# ---------------------------------------------------------------------------


def test_r1_worktree_lease_contention_parallel_and_fencing(tmp_path: Path) -> None:
    mgr = WriterLeaseManager(tmp_path / "repo_meta", host_id="host-a")

    lease1 = mgr.acquire(
        repo_id="repo-1",
        worktree_id="wt-alpha",
        session_id="s-1",
        branch_id="b-1",
        run_id="run-1",
        owner_instance_id="inst-1",
        durable_operation_id="op-1",
        base_commit="abc111",
    )
    assert lease1.phase == "prepared"
    assert lease1.fencing_generation == 1

    # 同 worktree 第二个写者立即被拒绝
    with pytest.raises(WorktreeBusyError) as exc_info:
        mgr.acquire(
            repo_id="repo-1",
            worktree_id="wt-alpha",
            session_id="s-2",
            branch_id="b-2",
            run_id="run-2",
            owner_instance_id="inst-2",
            durable_operation_id="op-2",
            base_commit="abc111",
        )
    assert exc_info.value.owner_instance_id == "inst-1"
    assert exc_info.value.fencing_generation == 1

    # 不同 worktree 允许合法并发
    lease_beta = mgr.acquire(
        repo_id="repo-1",
        worktree_id="wt-beta",
        session_id="s-2",
        branch_id="b-2",
        run_id="run-2",
        owner_instance_id="inst-2",
        durable_operation_id="op-2",
        base_commit="abc111",
    )
    assert lease_beta.fencing_generation == 1

    # 心跳过期仅用于诊断，不自动释放租约
    future = datetime.now(UTC) + timedelta(seconds=120)
    assert is_heartbeat_stale(lease1, now=future, threshold_seconds=30.0) is True
    with pytest.raises(WorktreeBusyError):
        mgr.acquire(
            repo_id="repo-1",
            worktree_id="wt-alpha",
            session_id="s-3",
            branch_id="b-3",
            run_id="run-3",
            owner_instance_id="inst-3",
            durable_operation_id="op-3",
            base_commit="abc111",
        )

    # 正常完成并进入 settled 后，新写者拿到 generation=2；旧代际回调被 fencing 拒绝
    mgr.transition_phase("wt-alpha", fencing_generation=1, new_phase="running")
    mgr.transition_phase("wt-alpha", fencing_generation=1, new_phase="settled")
    lease2 = mgr.acquire(
        repo_id="repo-1",
        worktree_id="wt-alpha",
        session_id="s-3",
        branch_id="b-3",
        run_id="run-3",
        owner_instance_id="inst-3",
        durable_operation_id="op-3",
        base_commit="abc222",
    )
    assert lease2.fencing_generation == 2

    with pytest.raises(WriterFenceError) as fence_exc:
        mgr.transition_phase("wt-alpha", fencing_generation=1, new_phase="verified")
    assert fence_exc.value.expected_generation == 1
    assert fence_exc.value.actual_generation == 2


def test_r1_rejects_path_escape_worktree_id(tmp_path: Path) -> None:
    mgr = WriterLeaseManager(tmp_path / "repo_meta")
    with pytest.raises(WriterLeaseError):
        mgr.acquire(
            repo_id="repo-1",
            worktree_id="../escape",
            session_id="s-1",
            branch_id="b-1",
            run_id="run-1",
            owner_instance_id="inst-1",
            durable_operation_id="op-1",
            base_commit="abc",
        )


# ---------------------------------------------------------------------------
# 42-R2: 崩溃后待结算恢复、受控人工核验与幂等去重
# ---------------------------------------------------------------------------


def test_r2_orphan_recovery_remote_fail_closed_and_reconcile(tmp_path: Path) -> None:
    local_mgr = WriterLeaseManager(tmp_path / "repo_meta", host_id="host-local")
    remote_mgr = WriterLeaseManager(tmp_path / "repo_meta", host_id="host-remote")

    local_mgr.acquire(
        repo_id="repo-1",
        worktree_id="wt-crash",
        session_id="s-1",
        branch_id="b-1",
        run_id="run-crash",
        owner_instance_id="dead-inst",
        durable_operation_id="op-crash",
        base_commit="head-1",
    )
    local_mgr.transition_phase(
        "wt-crash", fencing_generation=1, new_phase="running", verified_rev="old-verdict"
    )
    remote_mgr.acquire(
        repo_id="repo-1",
        worktree_id="wt-remote",
        session_id="s-2",
        branch_id="b-2",
        run_id="run-remote",
        owner_instance_id="remote-inst",
        durable_operation_id="op-remote",
        base_commit="head-1",
    )
    # 写入一个损坏 JSON 文件，验证不静默忽略
    (local_mgr.leases_dir / "wt-corrupt.json").write_text("{bad-json", encoding="utf-8")

    recovered = local_mgr.recover_orphaned_leases(active_instance_ids=["alive-inst"])
    by_wt = {item.get("worktree_id", item.get("file")): item for item in recovered}
    assert by_wt["wt-crash"]["status"] == "pending_settlement"
    assert by_wt["wt-crash"]["reason"] == "orphaned_lease_after_crash"
    assert by_wt["wt-remote"]["status"] == "pending_settlement"
    assert by_wt["wt-remote"]["reason"] == "remote_writer_unverifiable"
    assert by_wt["wt-corrupt.json"]["status"] == "recovery_required"

    # pending_settlement 不可直接跳到 settled/delivered
    with pytest.raises(SettlementReconcileError):
        local_mgr.transition_phase("wt-crash", fencing_generation=1, new_phase="settled")

    # 未验证写者退出 / HEAD 漂移 / 摘要漂移均拒绝解除
    with pytest.raises(SettlementReconcileError):
        local_mgr.reconcile_pending_settlement(
            "wt-crash",
            expected_head="head-1",
            expected_workspace_digest="dig-1",
            current_head="head-1",
            current_workspace_digest="dig-1",
            writer_exit_verified=False,
        )
    with pytest.raises(SettlementReconcileError):
        local_mgr.reconcile_pending_settlement(
            "wt-crash",
            expected_head="head-1",
            expected_workspace_digest="dig-1",
            current_head="head-2",
            current_workspace_digest="dig-1",
            writer_exit_verified=True,
        )

    # 核验通过后解除为 settled，并强制清空旧 verified_rev
    reconciled = local_mgr.reconcile_pending_settlement(
        "wt-crash",
        expected_head="head-1",
        expected_workspace_digest="dig-1",
        current_head="head-1",
        current_workspace_digest="dig-1",
        writer_exit_verified=True,
        action="reverify",
    )
    assert reconciled.phase == "settled"
    assert reconciled.verified_rev is None
    assert reconciled.recovery_reason == "reconciled_reverify_required"


def test_r2_settlement_ledger_idempotency(tmp_path: Path) -> None:
    ledger = SettlementLedger(tmp_path / "settlement_ledger.json")
    first_new, first_entry = ledger.record_once(
        run_id="run-1", handoff_id="ho-1", outcome="failed", commit="c1"
    )
    assert first_new is True
    assert first_entry["outcome"] == "failed"

    # 重复回调即使带 passed 也不得复活旧失败结论
    second_new, second_entry = ledger.record_once(
        run_id="run-1", handoff_id="ho-1", outcome="passed", commit="c2"
    )
    assert second_new is False
    assert second_entry["outcome"] == "failed"
    assert second_entry["commit"] == "c1"


# ---------------------------------------------------------------------------
# 42-R3: 交付前四重一致性门禁与中断意图恢复
# ---------------------------------------------------------------------------


def _base_delivery_snapshot(**overrides: Any) -> DeliverySnapshot:
    params: dict[str, Any] = {
        "delivery_id": "del-001",
        "target_ref": "refs/heads/main",
        "expected_target_head": "head-base",
        "current_target_head": "head-base",
        "target_dirty": False,
        "chosen_task_ids": ("T1", "T2"),
        "verified_task_ids": ("T1", "T2"),
        "candidate_commits": {"T1": "c1", "T2": "c2"},
        "verified_candidate_commits": {"T1": "c1", "T2": "c2"},
        "verify_digest": "vdig-ok",
        "current_verify_digest": "vdig-ok",
        "expected_worktree_generations": {"wt-1": 2},
        "current_worktree_generations": {"wt-1": 2},
        "active_writer_worktrees": (),
        "pending_settlement_worktrees": (),
        "combo_commit": "combo-999",
    }
    params.update(overrides)
    return DeliverySnapshot(**params)


def test_r3_delivery_four_way_gate_and_reconcile() -> None:
    intent = verify_delivery_consistency(_base_delivery_snapshot())
    assert intent.combo_commit == "combo-999"

    # 外部 HEAD 变动、候选漂移、未验证子集、pending_settlement 均 fail-closed 阻断
    with pytest.raises(DeliveryConsistencyError) as exc_info:
        verify_delivery_consistency(
            _base_delivery_snapshot(
                current_target_head="head-moved",
                chosen_task_ids=("T1",),
                pending_settlement_worktrees=("wt-1",),
            )
        )
    assert "target_head_drifted" in exc_info.value.reasons
    assert "chosen_task_set_mismatch" in exc_info.value.reasons
    assert "pending_settlement_present:wt-1" in exc_info.value.reasons

    # 崩溃恢复严格按实际 Git HEAD 事实结算
    assert (
        reconcile_delivery_intent(intent, actual_target_head="combo-999")["status"] == "delivered"
    )
    assert (
        reconcile_delivery_intent(intent, actual_target_head="head-base")["status"]
        == "reverify_needed"
    )
    assert (
        reconcile_delivery_intent(intent, actual_target_head="head-other")["status"]
        == "recovery_required"
    )


# ---------------------------------------------------------------------------
# 42-W3: 设置 CAS（并发冲突、外部改写检测、operationId 去重、Web 集成）
# ---------------------------------------------------------------------------


def test_w3_settings_cas_conflict_external_edit_and_idempotency(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "xsgent_home"
    cfg_dir.mkdir(parents=True)
    pref_file = cfg_dir / "tui-settings.json"
    pref_file.write_text('{"model": "m1"}\n', encoding="utf-8")

    rev0 = compute_settings_revision(cfg_dir)
    assert rev0.startswith("rev1:0:")

    # 客户端 A 携带 rev0 成功写入
    writes = 0

    def _write_a() -> str:
        nonlocal writes
        writes += 1
        pref_file.write_text('{"model": "m2"}\n', encoding="utf-8")
        return "ok-a"

    res_a, out_a = run_settings_cas_transaction(
        _write_a,
        expected_revision=rev0,
        operation_id="op-save-a",
        config_dir=cfg_dir,
    )
    assert res_a == "ok-a"
    assert out_a.deduplicated is False
    assert out_a.revision != rev0
    assert writes == 1

    # 客户端 B 携带旧 rev0 提交 → SETTINGS_CONFLICT 且零磁盘写入
    with pytest.raises(SettingsConflictError) as conflict_exc:
        run_settings_cas_transaction(
            lambda: pref_file.write_text('{"model": "stale-b"}\n', encoding="utf-8"),
            expected_revision=rev0,
            operation_id="op-save-b",
            config_dir=cfg_dir,
        )
    assert conflict_exc.value.code == "SETTINGS_CONFLICT"
    assert conflict_exc.value.current_revision == out_a.revision
    assert '"m2"' in pref_file.read_text(encoding="utf-8")

    # 重复提交相同 operation_id 不重放写盘，直接返回已提交 revision
    res_dup, out_dup = run_settings_cas_transaction(
        _write_a,
        expected_revision=rev0,
        operation_id="op-save-a",
        config_dir=cfg_dir,
    )
    assert res_dup is None
    assert out_dup.deduplicated is True
    assert out_dup.revision == out_a.revision
    assert writes == 1
    assert lookup_committed_operation("op-save-a", config_dir=cfg_dir) is not None

    # 外部手工编辑文件立即被 HMAC 内容指纹捕获
    pref_file.write_text('{"model": "manual-edit"}\n', encoding="utf-8")
    rev_after_manual = compute_settings_revision(cfg_dir)
    assert rev_after_manual != out_a.revision


def test_w3_web_settings_get_and_save_cas_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    monkeypatch.setenv("XSGENT_HOME", str(home))

    base = Settings(
        model="gpt-5",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-test"),
    )
    broadcasts: list[dict[str, Any]] = []
    hub = SimpleNamespace(
        base=base,
        settings=base,
        views={},
        network_policy=None,
        runtime_bind_hosts=(),
        runtime_port=None,
        refresh_extensions=lambda: None,
        spawn=lambda coro, name: coro.close() if hasattr(coro, "close") else None,
        suggest_enabled=lambda item: False,
        cancel_suggestions=lambda item: None,
        publish=lambda item, payload: None,
        broadcast=lambda payload: broadcasts.append(payload),
    )
    client = SimpleNamespace(client_ip="127.0.0.1")

    got = asyncio.run(handle_settings_get(hub, client, SettingsGetRequest()))  # type: ignore[arg-type]
    rev1 = got["settingsRevision"]
    assert isinstance(rev1, str) and rev1.startswith("rev1:")

    # 第一次携带正确 revision 保存成功
    req1 = WebSettingsSaveRequest(
        model="gpt-5",
        baseUrl="https://api.example.com/v1",
        userName="Alice",
        agentName="Assistant",
        keys=got["keys"],
        expectedRevision=rev1,
        operationId="web-op-1",
    )
    asyncio.run(handle_settings_save(hub, client, req1))  # type: ignore[arg-type]
    assert broadcasts and broadcasts[-1]["settingsRevision"] != rev1

    # 第二次用陈旧 rev1 保存抛出结构化 SETTINGS_CONFLICT
    req_stale = WebSettingsSaveRequest(
        model="gpt-5",
        baseUrl="https://api.example.com/v1",
        userName="Bob",
        agentName="Assistant",
        keys=got["keys"],
        expectedRevision=rev1,
        operationId="web-op-2",
    )
    with pytest.raises(HubError) as err:
        asyncio.run(handle_settings_save(hub, client, req_stale))  # type: ignore[arg-type]
    assert err.value.extra["code"] == "SETTINGS_CONFLICT"
    assert err.value.extra["currentRevision"] == broadcasts[-1]["settingsRevision"]

    # 直接调用 save_all_settings 也受同一 CAS 保护
    with pytest.raises(SettingsConflictError):
        save_all_settings(
            SettingsSaveRequest(
                base=hub.base,
                current=hub.settings,
                model="gpt-5",
                base_url="https://api.example.com/v1",
                proxy="",
                judge_model="",
                user_name="Charlie",
                agent_name="Assistant",
                expected_revision=rev1,
            )
        )


def test_settings_lock_failure_does_not_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from contextlib import contextmanager

    from xsgent.app import settings_cas

    @contextmanager
    def unavailable(*args, **kwargs):
        yield False

    monkeypatch.setattr(settings_cas, "hold_io_lock", unavailable)
    target = tmp_path / "should-not-exist"
    with pytest.raises(ValueError, match="锁"):
        settings_cas.run_settings_cas_transaction(
            lambda: target.touch(),
            config_dir=tmp_path,
        )
    assert not target.exists()
