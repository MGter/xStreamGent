"""0046 U3 单元测试：WriterLease FD_CLOEXEC 子进程隔离与只读健康模式原地转正。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from xsgent.app.update_lifecycle import MaintenanceGate, WriterLease

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_updater_module():
    spec = importlib.util.spec_from_file_location(
        "xsgent_bootstrap_updater_lc", REPO_ROOT / "packaging" / "bootstrap" / "updater.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_writer_lease_sets_cloexec_and_child_process_does_not_hold_lock(tmp_path: Path) -> None:
    upd = _load_updater_module()
    root = tmp_path / "managed"

    lease = WriterLease(managed_root=root)
    assert lease.acquire() is True
    assert lease.fd is not None
    assert os.get_inheritable(lease.fd) is False
    # 父进程持锁期间，更新器排空探测返回 False
    assert upd.probe_writer_idle(root) is False

    # 派生一个存活的子进程（模拟 PTY / 工具子进程）
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        close_fds=False,  # 即使显式 close_fds=False，FD_CLOEXEC 仍必须阻断继承
    )
    try:
        # 父进程释放写者锁后，即使子进程仍存活，更新器也必须立刻探测到空闲
        lease.release()
        assert upd.probe_writer_idle(root) is True
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_maintenance_gate_starts_read_only_and_promotes_in_place_without_restart(
    tmp_path: Path,
) -> None:
    upd = _load_updater_module()
    root = tmp_path / "managed"
    upd.write_maintenance(root, operation_id="op-promote-1", reason="health_check")

    gate = MaintenanceGate(managed_root=root)
    try:
        # 启动时处于维护态：进入只读健康模式，且不占写者锁
        assert gate.read_only_health_mode is True
        assert gate.is_read_only is True
        assert gate.lease.active is False
        assert upd.probe_writer_idle(root) is True

        # 维护未结束前调用 check_and_promote 仍保持只读
        assert gate.check_and_promote() is False
        assert gate.is_read_only is True

        # 更新器探活通过后清除 maintenance.json -> 原地转正为可写并获取写者锁
        upd.clear_maintenance(root)
        assert gate.check_and_promote() is True
        assert gate.read_only_health_mode is False
        assert gate.is_read_only is False
        assert gate.lease.active is True
        assert upd.probe_writer_idle(root) is False
    finally:
        gate.close()
    assert upd.probe_writer_idle(root) is True


def test_managed_web_gate_blocks_busy_views_and_new_operations(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from xsgent.web.update_control import UpdateControl

    root = tmp_path / "managed"
    (root / "update").mkdir(parents=True)
    monkeypatch.setenv("XSGENT_MANAGED_ROOT", str(root))
    monkeypatch.setenv("XSGENT_UPDATE_SUPERVISOR", "a" * 32)
    view = SimpleNamespace(busy=True, subagents=[], session=SimpleNamespace(subagents={}))
    hub = SimpleNamespace(views={"s": view}, running_schedules=set(), _tasks=set())
    terminals = SimpleNamespace(has_live=lambda: False)
    gate = UpdateControl(hub, terminals)
    assert gate.allow_rpc("input")
    upd = _load_updater_module()
    upd.write_maintenance(root, operation_id="test-drain", reason="draining")
    assert not gate.allow_rpc("input")
    assert gate.allow_rpc("approve")
    assert gate.allow_rpc("update.status")
    assert not gate.is_idle()
    view.busy = False
    assert gate.is_idle()
    gate.rpc_inflight = 1
    assert not gate.is_idle()
    gate.rpc_inflight = 0
    terminals.has_live = lambda: True
    assert not gate.is_idle()
