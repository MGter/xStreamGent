"""0046 U5-A/U5-D：真实 supervisor 锁边界、混合版本协商与真实 Web+CLI 回环联调测试。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import site
import socket
import subprocess
import sys
import threading
import time
import venv
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.app.update import UpdateService
from xsgent.app.update_client import (
    UpdateClientError,
    check_cli_protocol_capability,
    discover_and_connect,
)
from xsgent.app.update_lifecycle import CLI_UPDATE_PROTOCOL
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.server import create_app

fcntl = pytest.importorskip("fcntl")

REPO_ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR_PY = REPO_ROOT / "packaging" / "bootstrap" / "supervisor.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_fake_managed_root(
    tmp_path: Path,
    *,
    cli_protocol: str = CLI_UPDATE_PROTOCOL,
) -> Path:
    root = tmp_path / "managed"
    ver_dir = root / "versions" / "0.32.1-test"
    venv_bin = ver_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (root / "update").mkdir(parents=True)
    (root / "bootstrap").mkdir(parents=True)
    (root / "bootstrap" / "updater.py").write_text("# stub\n", encoding="utf-8")

    # 用小型可执行桩脚本代替受管 python，回显参数与 XSGENT_UPDATE_CLI_PROTOCOL
    stub_py = venv_bin / "python"
    stub_py.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        'print(json.dumps({"argv": sys.argv[1:], '
        '"proto": os.environ.get("XSGENT_UPDATE_CLI_PROTOCOL", "")}))\n',
        encoding="utf-8",
    )
    os.chmod(stub_py, 0o755)

    receipt: dict[str, Any] = {
        "schema_version": 1,
        "install_mode": "managed",
        "version": "0.32.1",
        "version_dir": "0.32.1-test",
        "channel": "stable",
    }
    if cli_protocol:
        receipt["cli_update_protocol"] = cli_protocol
    (ver_dir / "install-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    (root / "current").symlink_to("versions/0.32.1-test")
    return root


def test_supervisor_lockless_update_and_non_update_blocking_a01_a02_a03(tmp_path: Path) -> None:
    """A01/A02/A03：精确根命令 update 免 writer.lock，非 update 与旧收据仍受锁与维护期阻断。"""
    root = _make_fake_managed_root(tmp_path, cli_protocol="rpc-v1")
    lock_path = root / "update" / "writer.lock"
    maint_path = root / "update" / "maintenance.json"
    maint_path.write_text(json.dumps({"active": True, "reason": "draining"}), encoding="utf-8")

    # 持有排他 writer.lock（模拟 supervisor 正在切换），同时存在 maintenance.json
    with lock_path.open("a+") as lock_fp:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            # A02：精确 `update ...` 不因 writer.lock 自锁，也不被 maintenance.json 阻断
            res_upd = subprocess.run(
                [sys.executable, str(SUPERVISOR_PY), "--root", str(root), "--", "update", "wait"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert res_upd.returncode == 0, res_upd.stderr
            out = json.loads(res_upd.stdout.strip())
            assert out["proto"] == "rpc-v1"
            assert out["argv"][-2:] == ["update", "wait"]

            # A03：普通命令（含参数中带 update 的非 update 命令）仍需共享锁，被排他锁阻断
            for bad_args in (["chat", "--prompt", "update"], ["--help", "update"], ["status"]):
                res_other = subprocess.run(
                    [sys.executable, str(SUPERVISOR_PY), "--root", str(root), "--", *bad_args],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                assert res_other.returncode != 0
        finally:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)

    # A01：旧版本收据缺少 cli_update_protocol -> 即使新 supervisor 也走旧加锁+维护拦截路径
    old_root = _make_fake_managed_root(tmp_path / "old", cli_protocol="")
    (old_root / "update" / "maintenance.json").write_text(
        json.dumps({"active": True, "reason": "draining"}), encoding="utf-8"
    )
    res_old = subprocess.run(
        [sys.executable, str(SUPERVISOR_PY), "--root", str(old_root), "--", "update", "status"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_old.returncode != 0
    assert "更新维护中" in res_old.stderr


def test_old_launcher_new_cli_refuses_mutation_a01(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A01：旧 launcher 启动的新 CLI（缺少 XSGENT_UPDATE_CLI_PROTOCOL=rpc-v1）拒绝写操作。"""
    root = _make_fake_managed_root(tmp_path, cli_protocol="rpc-v1")
    fake_py = root / "versions" / "0.32.1-test" / ".venv" / "bin" / "python"
    monkeypatch.setattr(sys, "executable", str(fake_py))
    monkeypatch.setattr(sys, "prefix", str(root / "versions" / "0.32.1-test" / ".venv"))
    monkeypatch.delenv("XSGENT_UPDATE_CLI_PROTOCOL", raising=False)

    ok, reason = check_cli_protocol_capability(managed_root=root)
    assert not ok
    assert "rpc-v1" in reason

    monkeypatch.setenv("XSGENT_UPDATE_CLI_PROTOCOL", "rpc-v1")
    ok2, reason2 = check_cli_protocol_capability(managed_root=root)
    assert ok2
    assert reason2 == ""


def test_real_web_and_cli_ws_rpc_roundtrip_and_draining_observe_d01(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D01：真实 Uvicorn+Starlette Web 与真实 UpdateRpcClient 回环 HMAC+/ws 双向联调。"""
    xsgent_home = tmp_path / "home"
    xsgent_home.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(xsgent_home))
    token = "e2e-loopback-token-0046"
    tok_path = xsgent_home / "web-token"
    tok_path.write_text(token + "\n", encoding="utf-8")
    os.chmod(tok_path, 0o600)

    # Use an actual venv + package source for the launcher/CLI entry point,
    # without downloading wheels or using the test runner's editable .pth.
    managed_root = _make_fake_managed_root(tmp_path / "live")
    current = (managed_root / "current").resolve()
    (current / ".venv/bin/python").unlink()
    venv.EnvBuilder(with_pip=False, symlinks=True).create(current / ".venv")
    venv_sites = list((current / ".venv/lib").glob("python*/site-packages"))
    assert len(venv_sites) == 1
    (venv_sites[0] / "u5-test.pth").write_text(
        "\n".join([str(REPO_ROOT / "src"), *site.getsitepackages()]) + "\n", encoding="utf-8"
    )
    for name in ("launcher", "supervisor.py", "updater.py"):
        shutil.copy2(REPO_ROOT / "packaging/bootstrap" / name, managed_root / "bootstrap" / name)
    monkeypatch.setenv("XSGENT_MANAGED_ROOT", str(managed_root))
    nonce_env = "a" * 32
    monkeypatch.setenv("XSGENT_UPDATE_SUPERVISOR", nonce_env)
    monkeypatch.setenv("XSGENT_UPDATE_FEATURES", "channels-v2")
    monkeypatch.setenv("XSGENT_UPDATE_CANCEL_PROTOCOL", "intent-v1")
    receipt_path = current / "install-receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["uv_path"] = "/synthetic/bin/uv"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    (managed_root / "bootstrap/trusted_keys.json").write_text(
        json.dumps({"keys": [{"status": "active"}]}), encoding="utf-8"
    )

    port = _free_port()
    settings = Settings(
        api_key=SecretStr("test-key"), base_url="http://127.0.0.1:9999/v1", model="test-model"
    )
    hub = Hub(settings=settings, root=tmp_path, store=SessionStore(tmp_path / "sessions"))
    hub.runtime_port = port
    hub.update_service = UpdateService(
        managed_root=managed_root, executable=current / ".venv/bin/python"
    )
    assert hub.update_service.install_info().update_supported
    app = create_app(hub, token=token)

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # 等待端口就绪
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.05)

    try:
        # User-facing launcher holds no writer lease for actual update CLI while
        # another owner holds the exclusive writer lock, and logs are untouched.
        with (managed_root / "update/writer.lock").open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = subprocess.run(
                [str(managed_root / "bootstrap/launcher"), "update", "status",
                 "--url", f"http://127.0.0.1:{port}", "--json"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            assert res.returncode == 0, res.stderr + res.stdout
            assert json.loads(res.stdout)["webOnline"] is True
            assert not (xsgent_home / "logs").exists()
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

        # Real multi-RPC interactive flow. The first status connection and
        # option-5 status/refresh must share one running loop (fakes hide this bug).
        from click.testing import CliRunner

        from xsgent import update_cli
        from xsgent.cli import main

        monkeypatch.setattr(update_cli, "_is_interactive_tty", lambda: True)
        menu = CliRunner().invoke(
            main, ["update", "--url", f"http://127.0.0.1:{port}"], input="5\n7\n"
        )
        assert menu.exit_code == 0, menu.output
        assert "当前事务:" not in menu.output
        assert "事务：空闲" in menu.output
        assert menu.output.count("xsgent 更新中心") == 2
        assert "操作失败" not in menu.output

        async def _verify() -> None:
            url = f"http://127.0.0.1:{port}"
            client, status = await discover_and_connect(
                explicit_url=url,
                managed_root=managed_root,
                token_path=tok_path,
                verify_managed_root=False,
            )
            try:
                assert status["state"] == "idle"
                assert isinstance(status["stateRevision"], int)
                assert status["install"]["managedRoot"] == str(managed_root.resolve())
            finally:
                await client.close()

            # 模拟进入 draining 维护期：CLI 仍可通过 GET /api/desktop/health + /ws 建连查询状态
            (managed_root / "update" / "maintenance.json").write_text(
                json.dumps({"active": True, "reason": "draining", "operation_id": "op-e2e-1"}),
                encoding="utf-8",
            )
            client2, status2 = await discover_and_connect(
                explicit_url=url,
                managed_root=managed_root,
                token_path=tok_path,
                verify_managed_root=False,
            )
            try:
                assert status2["maintenance"]["active"] is True
                # 维护期允许 update.status，拒绝非白名单写操作（如 update.install）
                with pytest.raises(UpdateClientError) as exc_info:
                    await client2.call(
                        "update.install",
                        {
                            "targetTag": "v0.99.0",
                            "channel": "stable",
                            "expectedRevision": 0,
                            "operationId": "op-blocked-1",
                        },
                        is_mutation=True,
                    )
                assert "安全更新" in str(exc_info.value)
            finally:
                await client2.close()

        asyncio.run(_verify())
        # Real CLI -> real authenticated Web RPC -> durable cancel intent.
        # Simulate an updater-owned in-progress download, without downloading.
        (managed_root / "update/transaction.json").write_text(
            json.dumps({"state": "downloading", "state_revision": 3,
                        "operation_id": "op-e2e-1", "pending_action": "install",
                        "cancel_generation": "a" * 32}), encoding="utf-8"
        )
        with (managed_root / "update/lock").open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = subprocess.run(
                [str(managed_root / "bootstrap/launcher"), "update", "cancel",
                 "--operation-id", "op-e2e-1", "--yes", "--json",
                 "--url", f"http://127.0.0.1:{port}"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            assert res.returncode == 0, res.stderr + res.stdout
            assert json.loads(res.stdout)["cancelRequested"] is True
            marker = json.loads(
                (managed_root / "update/cancel-intent.json").read_text(encoding="utf-8")
            )
            assert marker["operation_id"] == "op-e2e-1"
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
