"""0046 U5-B/A04/C06：update_client 传输安全、身份挑战、直连无代理与终态判定测试。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from xsgent.app.update import (
    EXIT_BUSY,
    EXIT_INSTALL_FAILED,
    EXIT_OK,
    EXIT_RECOVERY_REQUIRED,
    EXIT_ROLLED_BACK,
    EXIT_VERIFY_FAILED,
)
from xsgent.app.update_client import (
    EXIT_CANCELLED,
    EXIT_UNKNOWN,
    UpdateClientError,
    UpdateRpcClient,
    classify_update_outcome,
    discover_and_connect,
    discover_ready_candidates,
    read_web_token,
    validate_download_proxy,
    validate_loopback_url,
    verify_desktop_health,
)
from xsgent.app.update_lifecycle import web_cookie_name, web_cookie_value
from xsgent.web.hub import Hub
from xsgent.web.update_control import UpdateAdmission, UpdateControl


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_validate_loopback_url_b01() -> None:
    ep4 = validate_loopback_url("http://127.0.0.1:5088")
    assert ep4.host == "127.0.0.1"
    assert ep4.port == 5088
    assert ep4.ws_url == "ws://127.0.0.1:5088/ws"

    ep6 = validate_loopback_url("http://[::1]:5089/")
    assert ep6.host == "::1"
    assert ep6.port == 5089
    assert ep6.base_url == "http://[::1]:5089"
    assert ep6.ws_url == "ws://[::1]:5089/ws"

    ep_https = validate_loopback_url("https://localhost:8443")
    assert ep_https.ws_url == "wss://localhost:8443/ws"

    for bad in (
        "http://192.168.1.10:5080",
        "http://example.com:5080",
        "http://user:pass@127.0.0.1:5080",
        "http://127.0.0.1:5080/api/desktop/health",
        "http://127.0.0.1:5080?x=1",
        "ftp://127.0.0.1:5080",
    ):
        with pytest.raises(UpdateClientError) as exc_info:
            validate_loopback_url(bad)
        assert exc_info.value.code == "invalid_url"
        assert exc_info.value.exit_code == 2


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions and symlink semantics")
def test_read_web_token_security_b02(tmp_path: Path) -> None:
    missing = tmp_path / "web-token"
    with pytest.raises(UpdateClientError) as exc_info:
        read_web_token(missing)
    assert exc_info.value.code == "token_missing"
    assert not missing.exists()  # 绝不自动创建

    tok_file = tmp_path / "tok"
    tok_file.write_text("secret-token-value\n", encoding="utf-8")
    os.chmod(tok_file, 0o644)
    with pytest.raises(UpdateClientError) as exc_info:
        read_web_token(tok_file)
    assert exc_info.value.code == "token_unsafe"

    os.chmod(tok_file, 0o600)
    assert read_web_token(tok_file) == "secret-token-value"

    link = tmp_path / "tok-link"
    link.symlink_to(tok_file)
    with pytest.raises(UpdateClientError) as exc_info:
        read_web_token(link)
    assert exc_info.value.code == "token_unsafe"


def test_discover_ready_candidates_filters_stale_and_symlink_b01_b02(tmp_path: Path) -> None:
    upd = tmp_path / "update"
    upd.mkdir(parents=True)
    # 存活 PID
    (upd / "ready-live.json").write_text(
        json.dumps({"pid": os.getpid(), "port": 5123, "version": "0.32.1", "prefix": "/tmp"}),
        encoding="utf-8",
    )
    # 失效 PID
    (upd / "ready-dead.json").write_text(
        json.dumps({"pid": 9999999, "port": 5124, "version": "0.32.1", "prefix": "/tmp"}),
        encoding="utf-8",
    )
    # 零端口
    (upd / "ready-zero.json").write_text(
        json.dumps({"pid": os.getpid(), "port": 0, "version": "0.32.1", "prefix": "/tmp"}),
        encoding="utf-8",
    )
    # 符号链接
    real_other = tmp_path / "other.json"
    real_other.write_text(
        json.dumps({"pid": os.getpid(), "port": 5125, "version": "0.32.1", "prefix": "/tmp"}),
        encoding="utf-8",
    )
    (upd / "ready-link.json").symlink_to(real_other)

    cands = discover_ready_candidates(tmp_path)
    assert len(cands) == 1
    assert cands[0].port == 5123


def test_verify_desktop_health_rejects_fake_hmac_and_redirect_and_bypasses_proxy_b02_b03(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy_hits: list[str] = []
    seen_headers: list[dict[str, str]] = []
    mode = {"behavior": "valid"}
    token = "test-secret-token-0046"

    class _ProxyTrap(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            proxy_hits.append(self.path)
            self.send_response(500)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    class _HealthServer(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_headers.append(dict(self.headers.items()))
            if mode["behavior"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://evil.example/steal")
                self.end_headers()
                return
            from urllib.parse import parse_qs, urlsplit

            nonce = parse_qs(urlsplit(self.path).query).get("nonce", [""])[0]
            if mode["behavior"] == "bad_hmac":
                proof = "0" * 64
            else:
                proof = hmac.new(
                    token.encode(), f"xsgent-health:{nonce}".encode(), hashlib.sha256
                ).hexdigest()
            body = json.dumps(
                {
                    "service": "xsgent",
                    "pid": os.getpid(),
                    "nonce": nonce if mode["behavior"] != "bad_nonce" else "wrong-nonce",
                    "proof": proof,
                    "version": "0.32.1",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    proxy_srv = HTTPServer(("127.0.0.1", 0), _ProxyTrap)
    health_srv = HTTPServer(("127.0.0.1", 0), _HealthServer)
    t_proxy = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    t_health = threading.Thread(target=health_srv.serve_forever, daemon=True)
    t_proxy.start()
    t_health.start()
    try:
        proxy_url = f"http://127.0.0.1:{proxy_srv.server_port}"
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        monkeypatch.setenv("HTTPS_PROXY", proxy_url)
        monkeypatch.setenv("ALL_PROXY", proxy_url)

        ep = validate_loopback_url(f"http://127.0.0.1:{health_srv.server_port}")

        # 合法挑战：直连绕过系统代理，且不发送 Cookie/Authorization
        ident = verify_desktop_health(ep, token)
        assert ident.version == "0.32.1"
        assert proxy_hits == []
        assert "Cookie" not in seen_headers[-1]
        assert "Authorization" not in seen_headers[-1]

        # 伪 HMAC
        mode["behavior"] = "bad_hmac"
        with pytest.raises(UpdateClientError) as exc_info:
            verify_desktop_health(ep, token)
        assert exc_info.value.code == "auth_failed"

        # 错 nonce
        mode["behavior"] = "bad_nonce"
        with pytest.raises(UpdateClientError) as exc_info:
            verify_desktop_health(ep, token)
        assert exc_info.value.code == "identity_mismatch"

        # 重定向拒绝
        mode["behavior"] = "redirect"
        with pytest.raises(UpdateClientError) as exc_info:
            verify_desktop_health(ep, token)
        assert exc_info.value.code == "identity_mismatch"
        assert proxy_hits == []
    finally:
        proxy_srv.shutdown()
        health_srv.shutdown()


def test_validate_download_proxy_b03() -> None:
    assert validate_download_proxy("") == ""
    assert validate_download_proxy("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    with pytest.raises(UpdateClientError) as exc_info:
        validate_download_proxy("http://user:pass@127.0.0.1:7890")
    assert exc_info.value.code == "invalid_proxy"
    with pytest.raises(UpdateClientError):
        validate_download_proxy("http://proxy.example.com:8080")


def test_ws_reader_drains_broadcasts_and_checks_cookie_b03_b04() -> None:
    """验证 /ws 客户端后台 reader 持续排空异步广播事件且携带正确的端口作用域 Cookie。"""
    import websockets.asyncio.server as ws_server

    token = "ws-test-token-123"
    port = _free_port()
    received_cookies: list[str] = []

    async def _run() -> None:
        async def _handler(ws: Any) -> None:
            received_cookies.append(ws.request.headers.get("Cookie", ""))
            # 模拟服务端在回执前发送大量会话广播帧
            for i in range(40):
                await ws.send(json.dumps({"type": "delta", "text": f"chunk-{i}"}))
            raw = await ws.recv()
            req = json.loads(raw)
            await ws.send(
                json.dumps(
                    {
                        "re": req["id"],
                        "data": {"state": "idle", "stateRevision": 7},
                    }
                )
            )
            await ws.wait_closed()

        async with ws_server.serve(_handler, "127.0.0.1", port):
            ep = validate_loopback_url(f"http://127.0.0.1:{port}")
            # 直接构造已验明的客户端测试 WS 阶段
            from websockets.asyncio.client import connect as ws_connect
            from websockets.typing import Origin

            from xsgent.app.update_client import HealthIdentity

            cookie_hdr = f"{web_cookie_name(port)}={web_cookie_value(token)}"
            ws = await ws_connect(
                ep.ws_url,
                origin=Origin(ep.origin),
                additional_headers={"Cookie": cookie_hdr},
                proxy=None,
            )
            client = UpdateRpcClient(ep, token, HealthIdentity(os.getpid(), "0.32.1", None), ws)
            try:
                data = await client.call("update.status", {})
                assert data == {"state": "idle", "stateRevision": 7}
                with pytest.raises(UpdateClientError) as exc_info:
                    await client.call("update.git_sync", {})
                assert exc_info.value.code == "invalid_op"
            finally:
                await client.close()

    asyncio.run(_run())
    assert received_cookies == [f"{web_cookie_name(port)}={web_cookie_value(token)}"]


def test_classify_update_outcome_full_terminal_table_c06() -> None:
    base_install = {
        "version": "0.33.0",
        "currentDir": "/root/versions/0.33.0-abc",
    }

    # 1. 进行中
    v = classify_update_outcome(
        {"state": "downloading", "operationId": "op-1", "pendingAction": "install"},
        operation_id="op-1",
    )
    assert not v.terminal and v.outcome == "in_progress"

    # 2. committed 目标匹配 -> 0
    v = classify_update_outcome(
        {
            "state": "committed",
            "operationId": "op-1",
            "pendingAction": "",
            "install": base_install,
            "currentCommit": "a" * 40,
            "currentChannel": "stable",
        },
        operation_id="op-1",
        expected_action="install",
        expected_target_version="0.33.0",
        expected_target_commit="a" * 40,
        expected_channel="stable",
    )
    assert v.terminal and v.outcome == "committed" and v.exit_code == EXIT_OK

    # 3. committed 目标不匹配 -> 26 (unknown)
    v = classify_update_outcome(
        {
            "state": "committed",
            "operationId": "op-1",
            "pendingAction": "",
            "install": base_install,
            "currentCommit": "b" * 40,
        },
        operation_id="op-1",
        expected_action="install",
        expected_target_commit="a" * 40,
    )
    assert v.terminal and v.exit_code == EXIT_UNKNOWN

    # 4. 主动回滚成功 -> 0
    v = classify_update_outcome(
        {
            "state": "rolled_back",
            "operationId": "op-rb",
            "pendingAction": "",
            "install": base_install,
        },
        operation_id="op-rb",
        expected_action="rollback",
    )
    assert v.terminal and v.outcome == "rolled_back_intentional" and v.exit_code == EXIT_OK

    # 5. 自动回滚 -> 23
    v = classify_update_outcome(
        {
            "state": "rolled_back",
            "operationId": "op-1",
            "pendingAction": "",
            "lastError": {"code": "health_failed", "message": "probe failed"},
        },
        operation_id="op-1",
        expected_action="install",
    )
    assert v.terminal and v.outcome == "rolled_back_auto" and v.exit_code == EXIT_ROLLED_BACK

    # 6. 取消完成 -> 25
    v = classify_update_outcome(
        {
            "state": "idle",
            "operationId": "op-1",
            "pendingAction": "",
            "lastError": {"code": "cancelled", "message": "已取消"},
        },
        operation_id="op-1",
        expected_action="install",
    )
    assert v.terminal and v.outcome == "cancelled" and v.exit_code == EXIT_CANCELLED

    # 7. 验签/安装失败 -> 21 / 22
    v = classify_update_outcome(
        {
            "state": "idle",
            "operationId": "op-1",
            "pendingAction": "",
            "lastError": {"code": "verify_failed", "message": "bad sig"},
        },
        operation_id="op-1",
        expected_action="install",
    )
    assert v.terminal and v.exit_code == EXIT_VERIFY_FAILED

    v = classify_update_outcome(
        {
            "state": "idle",
            "operationId": "op-1",
            "pendingAction": "",
            "lastError": {"code": "update_failed", "message": "stage fail"},
        },
        operation_id="op-1",
        expected_action="install",
    )
    assert v.terminal and v.exit_code == EXIT_INSTALL_FAILED

    # 8. staged + writer_busy -> 20
    v = classify_update_outcome(
        {
            "state": "staged",
            "operationId": "op-1",
            "pendingAction": "",
            "lastError": {"code": "writer_busy", "message": "other writer"},
        },
        operation_id="op-1",
        expected_action="install",
    )
    assert v.terminal and v.outcome == "writer_busy" and v.exit_code == EXIT_BUSY

    # 9. recovery_required -> 24
    v = classify_update_outcome(
        {"state": "recovery_required", "operationId": "op-other"},
        operation_id="op-1",
    )
    assert v.terminal and v.outcome == "recovery_required" and v.exit_code == EXIT_RECOVERY_REQUIRED

    # 10. operationId 被其他事务覆盖 -> 26
    v = classify_update_outcome(
        {"state": "committed", "operationId": "op-2", "pendingAction": ""},
        operation_id="op-1",
        expected_action="install",
    )
    assert v.terminal and v.outcome == "unknown_overwritten" and v.exit_code == EXIT_UNKNOWN

    v = classify_update_outcome(
        {"state": "committed", "install": base_install},
        operation_id="op-1",
    )
    assert v.outcome == "unknown_missing" and v.exit_code == EXIT_UNKNOWN
    v = classify_update_outcome(
        {"state": "committed", "operationId": "op-1", "install": base_install,
         "targetVersion": "0.34.0"},
        operation_id="op-1",
    )
    assert v.outcome == "unknown_mismatch" and v.exit_code == EXIT_UNKNOWN
    v = classify_update_outcome(
        {"state": "rolled_back", "operationId": "op-rb", "install": base_install},
        operation_id="op-rb",
    )
    assert v.outcome == "rolled_back_intentional" and v.exit_code == EXIT_OK


def test_update_admission_allows_desktop_health_during_draining_b04(tmp_path: Path) -> None:
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    (tmp_path / "update").mkdir(parents=True)
    (tmp_path / "update" / "maintenance.json").write_text(
        json.dumps({"active": True, "reason": "draining", "operation_id": "op-drain"}),
        encoding="utf-8",
    )
    hub = SimpleNamespace(
        closing=False,
        views={},
        running_schedules=set(),
        _tasks=set(),
        _update_workers=set(),
    )
    terminals = SimpleNamespace(has_live=lambda: False)
    control = UpdateControl(hub, terminals)
    control.root = tmp_path
    control.enabled = True

    async def health(req: Any) -> JSONResponse:
        return JSONResponse({"service": "xsgent", "ok": True})

    async def other(req: Any) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route("/api/desktop/health", health),
            Route("/api/other", other),
        ]
    )
    wrapped = UpdateAdmission(app, control=control)
    client = TestClient(wrapped)

    # draining 期间：放行 GET /api/desktop/health，仍拒绝普通 HTTP
    assert client.get("/api/desktop/health").status_code == 200
    assert client.get("/api/other").status_code == 503

    # 切换与探活期不能因为新探测例外开放认证入口。
    (tmp_path / "update/maintenance.json").write_text(
        json.dumps({"active": True, "reason": "switching"}), encoding="utf-8"
    )
    assert client.get("/api/desktop/health").status_code == 503
    # hub.closing=True 时：一律返回 503
    hub.closing = True
    assert client.get("/api/desktop/health").status_code == 503


def test_hub_shielded_update_worker_survives_caller_cancel_a04() -> None:
    """A04：WS waiter 取消时，shielded 更新工作线程先结算，期间 is_idle() 为 False。"""
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def _slow_mutation() -> dict[str, Any]:
        started.set()
        release.wait(timeout=5.0)
        finished.set()
        return {"ok": True}

    async def _run() -> None:
        hub = Hub.__new__(Hub)
        hub._closing = False
        hub._tasks = set()
        hub._update_workers = set()
        hub._open_inflight = {}
        hub.views = {}
        hub._running_schedules = set()
        terminals = SimpleNamespace(has_live=lambda: False)
        control = UpdateControl(hub, terminals)

        caller = asyncio.create_task(hub.run_update_worker("install", _slow_mutation))
        await asyncio.to_thread(started.wait, 2.0)
        assert not control.is_idle()

        # 模拟 WS 断连取消外层 waiter
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        # 底层 worker 仍在运行，is_idle() 仍为 False
        assert not finished.is_set()
        assert not control.is_idle()

        release.set()
        await asyncio.gather(*list(hub._update_workers), return_exceptions=True)
        assert finished.is_set()
        assert control.is_idle()

    asyncio.run(_run())


def test_discover_and_connect_rejects_ambiguous_instances_b01(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多实例候选都验明身份时，要求显式 --url，不随机猜测。"""
    upd = tmp_path / "update"
    upd.mkdir(parents=True)
    for port in (5201, 5202):
        (upd / f"ready-{port}.json").write_text(
            json.dumps({"pid": os.getpid(), "port": port, "version": "0.32.1", "prefix": "/tmp"}),
            encoding="utf-8",
        )
    tok = tmp_path / "web-token"
    tok.write_text("tok-123\n", encoding="utf-8")
    os.chmod(tok, 0o600)

    class _FakeClient:
        def __init__(self, ep: Any) -> None:
            self.endpoint = ep
            self.closed = False

        async def call(self, op: str, args: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
            return {"install": {"installMode": "managed", "managedRoot": str(tmp_path.resolve())}}

        async def close(self) -> None:
            self.closed = True

    async def _fake_connect(cls: Any, ep: Any, token: str, timeout: float = 5.0) -> Any:
        return _FakeClient(ep)

    monkeypatch.setattr(UpdateRpcClient, "connect", classmethod(_fake_connect))

    with pytest.raises(UpdateClientError) as exc_info:
        asyncio.run(discover_and_connect(managed_root=tmp_path, token_path=tok))
    assert exc_info.value.code == "ambiguous_instance"


def test_ws_redirect_never_connects_unverified_destination() -> None:
    from urllib.parse import parse_qs, urlsplit

    token = "synthetic-token-redirect"
    hits: list[str] = []

    class Trap(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_response(500)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    trap = HTTPServer(("127.0.0.1", 0), Trap)

    class Challenge(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/ws":
                self.send_response(302)
                self.send_header("Location", f"ws://127.0.0.1:{trap.server_port}/ws")
                self.end_headers()
                return
            nonce = parse_qs(urlsplit(self.path).query)["nonce"][0]
            body = json.dumps({
                "service": "xsgent", "pid": os.getpid(), "nonce": nonce,
                "proof": hmac.new(token.encode(), f"xsgent-health:{nonce}".encode(),
                                  hashlib.sha256).hexdigest(), "version": "0.32.1",
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    challenge = HTTPServer(("127.0.0.1", 0), Challenge)
    servers = (trap, challenge)
    threads = [threading.Thread(target=srv.serve_forever, daemon=True) for srv in servers]
    for thread in threads:
        thread.start()
    try:
        endpoint = validate_loopback_url(f"http://127.0.0.1:{challenge.server_port}")
        with pytest.raises(UpdateClientError):
            asyncio.run(UpdateRpcClient.connect(endpoint, token))
        assert not hits
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()
        for thread in threads:
            thread.join(timeout=2)
