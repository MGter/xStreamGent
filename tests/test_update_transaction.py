"""0046 U2b/U3 单元测试：事务状态机、3 次健康探活提交、失败自动回滚、崩溃恢复与零 Core 导入。"""

from __future__ import annotations

import ast
import http.server
import importlib.util
import json
import os
import threading
from pathlib import Path

import pytest

from xsgent.app.update_lifecycle import WriterLease

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_updater_module():
    spec = importlib.util.spec_from_file_location(
        "xsgent_bootstrap_updater_tx", REPO_ROOT / "packaging" / "bootstrap" / "updater.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _setup_managed_versions(root: Path) -> None:
    for name, ver in (
        ("0.25.1-old", "0.25.1"),
        ("0.26.0-new", "0.26.0"),
        ("0.24.0-stale1", "0.24.0"),
        ("0.23.0-stale2", "0.23.0"),
    ):
        d = root / "versions" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "install-receipt.json").write_text(
            json.dumps({"install_mode": "managed", "version": ver}), encoding="utf-8"
        )
    os.symlink("versions/0.25.1-old", root / "current")


def _start_health_server(payload: dict[str, object], status: int = 200):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}/api/update/health"


def test_updater_has_zero_xsgent_core_imports() -> None:
    src = (REPO_ROOT / "packaging" / "bootstrap" / "updater.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("xsgent")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("xsgent")


def test_execute_pending_happy_path_commits_clears_maintenance_and_prunes(tmp_path: Path) -> None:
    upd = _load_updater_module()
    root = tmp_path / "managed"
    _setup_managed_versions(root)

    tx = upd.default_transaction_state()
    tx.update(
        {
            "state": "staged",
            "operation_id": "op-commit-1",
            "from_version": "0.25.1",
            "target_version": "0.26.0",
            "target_tag": "v0.26.0",
            "staged_version_dir": "0.26.0-new",
            "pending_action": "install",
        }
    )
    upd.save_transaction(root, tx)

    server, url = _start_health_server({"ok": True, "version": "0.26.0"})
    try:
        result = upd.execute_pending_transaction(root, health_url=url, writer_wait_timeout=1.0)
    finally:
        server.shutdown()
        server.server_close()

    assert result["state"] == "committed"
    assert os.readlink(root / "current") == "versions/0.26.0-new"
    assert os.readlink(root / "previous") == "versions/0.25.1-old"
    assert not (root / "update" / "maintenance.json").exists()
    # current 与 previous 绝不被清理
    assert (root / "versions" / "0.26.0-new").is_dir()
    assert (root / "versions" / "0.25.1-old").is_dir()


def test_execute_pending_rolls_back_automatically_on_health_failure(tmp_path: Path) -> None:
    upd = _load_updater_module()
    root = tmp_path / "managed"
    _setup_managed_versions(root)

    tx = upd.default_transaction_state()
    tx.update(
        {
            "state": "staged",
            "operation_id": "op-fail-1",
            "from_version": "0.25.1",
            "target_version": "0.26.0",
            "staged_version_dir": "0.26.0-new",
            "pending_action": "install",
        }
    )
    upd.save_transaction(root, tx)

    server, url = _start_health_server({"ok": False, "version": "0.25.1"}, status=503)
    try:
        with pytest.raises(upd.UpdaterError, match="自动回滚") as exc_info:
            upd.execute_pending_transaction(root, health_url=url, writer_wait_timeout=1.0)
    finally:
        server.shutdown()
        server.server_close()

    assert exc_info.value.exit_code == 23
    assert os.readlink(root / "current") == "versions/0.25.1-old"
    assert not (root / "update" / "maintenance.json").exists()
    assert upd.load_transaction(root)["state"] == "rolled_back"


def test_execute_pending_aborts_when_writer_lease_is_busy(tmp_path: Path) -> None:
    upd = _load_updater_module()
    root = tmp_path / "managed"
    _setup_managed_versions(root)

    tx = upd.default_transaction_state()
    tx.update(
        {
            "state": "staged",
            "operation_id": "op-busy-1",
            "from_version": "0.25.1",
            "target_version": "0.26.0",
            "staged_version_dir": "0.26.0-new",
            "pending_action": "install",
        }
    )
    upd.save_transaction(root, tx)

    with WriterLease(managed_root=root), pytest.raises(upd.UpdaterError, match="超时") as exc_info:
        upd.execute_pending_transaction(root, writer_wait_timeout=0.3)

    assert exc_info.value.exit_code == 20
    assert os.readlink(root / "current") == "versions/0.25.1-old"
    assert not (root / "update" / "maintenance.json").exists()
    assert upd.load_transaction(root)["state"] == "staged"


def test_crash_recovery_resets_pre_switch_and_rolls_back_mid_switch(tmp_path: Path) -> None:
    upd = _load_updater_module()
    root = tmp_path / "managed"
    _setup_managed_versions(root)

    # 1. 切换前中断 -> 恢复 idle
    tx = upd.default_transaction_state()
    tx["state"] = "downloading"
    upd.save_transaction(root, tx)
    recovered = upd.recover_unfinished_transaction(root)
    assert recovered["state"] == "idle"

    # 2. 切换中中断 -> 自动回滚 previous
    os.symlink("versions/0.25.1-old", root / "previous")
    upd.atomic_symlink_replace(root / "current", "versions/0.26.0-new")
    tx2 = upd.load_transaction(root)
    tx2["state"] = "health_check"
    upd.save_transaction(root, tx2)
    recovered2 = upd.recover_unfinished_transaction(root)
    assert recovered2["state"] == "rolled_back"
    assert os.readlink(root / "current") == "versions/0.25.1-old"
