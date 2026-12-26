"""xSgent 桌面端（本地服务管理、单实例、入口参数）的单元测试。"""

from __future__ import annotations

import hmac
import json
import os
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from xsgent.app.pairing import create_pairing_ticket
from xsgent.config import ConfigError, load_settings
from xsgent.desktop import app, instance, service


def test_endpoint_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Endpoint 生成回环首页地址与带令牌的登录地址。"""
    endpoint = service.Endpoint(5123)
    assert endpoint.url == "http://127.0.0.1:5123/"
    monkeypatch.setattr(service, "probe_xsgent_server", lambda *args: {"pid": 123})
    assert endpoint.login_url("abc").startswith(endpoint.url + "?ticket=v1.")


def test_state_roundtrip_and_tolerant_read(tmp_path: Path) -> None:
    """状态文件可原子读写；损坏内容或越界端口按“没有状态”处理。"""
    home = tmp_path / ".xsgent"
    state = service.DesktopState(port=5081, server_pid=4321, started_at="2026-12-25T00:00:00+00:00")
    service.write_state(state, home)
    assert service.read_state(home) == state
    assert service.state_file(home) == home / "desktop" / "state.json"

    service.state_file(home).write_text("{not-json", encoding="utf-8")
    assert service.read_state(home) is None
    service.state_file(home).write_text(json.dumps({"port": 70000}), encoding="utf-8")
    assert service.read_state(home) is None
    service.state_file(home).write_text(
        json.dumps({"port": 5080, "server_pid": "bad", "started_at": 1}), encoding="utf-8"
    )
    assert service.read_state(home) == service.DesktopState(port=5080)


def test_read_token_missing_or_present(tmp_path: Path) -> None:
    """访问令牌缺失返回空串，存在时去掉首尾空白。"""
    home = tmp_path / ".xsgent"
    assert service.read_token(home) == ""
    home.mkdir(parents=True)
    (home / "web-token").write_text(" secret \n", encoding="utf-8")
    assert service.read_token(home) == "secret"


def test_choose_port_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    """选端口顺序：指定端口 > 上次端口 > 5080，都被占用时让系统分配。"""
    taken = {5080, 6000}
    monkeypatch.setattr(service, "port_available", lambda port: port not in taken)
    monkeypatch.setattr(service, "free_port", lambda: 65123)
    assert service.choose_port(7000, saved=7001) == 7000
    assert service.choose_port(6000, saved=7001) == 7001
    assert service.choose_port(6000, saved=5080) == 65123
    assert service.choose_port(None, saved=None) == 65123


def test_free_port_and_available_port() -> None:
    """系统分配的端口应能立即独占监听。"""
    port = service.free_port()
    assert 0 < port < 65536
    assert service.port_available(port) is True
    assert service.port_available(0) is False


def test_server_command_dev_and_frozen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """开发模式用 python -m；冻结后复用同一个 exe 的 --serve 模式。"""
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    dev = service.server_command(5080, tmp_path)
    assert dev[:4] == [sys.executable, "-m", "xsgent.desktop", "--serve"]
    assert dev[-2:] == ["--cwd", str(tmp_path)]

    monkeypatch.setattr(sys, "executable", r"C:\Program Files\xSgent\xSgent.exe")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    frozen = service.server_command(5080, tmp_path)
    assert frozen[:2] == [r"C:\Program Files\xSgent\xSgent.exe", "--serve"]
    assert "--host" in frozen and "127.0.0.1" in frozen


def _start_http_server(status: int, body: str, body_paths: list[str]) -> tuple[HTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            payload = body.encode("utf-8")
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/redirected")
                body_paths.append(self.path)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, int(server.server_address[1])


@pytest.mark.parametrize("status", [401, 200, 302])
def test_reject_fake_service_and_redirect(status: int) -> None:
    paths: list[str] = []
    server, port = _start_http_server(status, "<title>xSgent</title>", paths)
    try:
        assert service.Endpoint(port).login_url("secret") == "about:blank"
        assert service.Endpoint(port).login_url("") == "about:blank"
        if status == 302:
            assert len(paths) == 1 and paths[0].startswith("/api/desktop/health?nonce=")
    finally:
        server.shutdown()
        server.server_close()


def test_real_service_restart_and_shutdown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = service.DesktopService(
        home=tmp_path, cwd=tmp_path, preferred_port=service.free_port()
    )

    def no_kill(*args: Any, **kwargs: Any) -> None:
        pytest.fail("正常退出不应触发强杀")

    try:
        endpoint = desktop.ensure_running()
        token = service.read_token(tmp_path)
        health = service.probe_xsgent_server(endpoint.port, token)
        assert health and health["version"]
        assert not service.probe_xsgent_server(endpoint.port, "wrong")
        with monkeypatch.context() as patch:
            patch.setattr(service, "terminate_pid", no_kill)
            assert desktop.restart() == endpoint
        state = service.read_state(tmp_path)
        assert state and state.server_pid != health["pid"] and state.owned
        client = HTTPConnection("127.0.0.1", endpoint.port, timeout=3)

        def request(
            path: str, headers: dict[str, str] | None = None, *, status: int = 200
        ) -> bytes:
            client.request("GET" if headers is None else "POST", path, headers=headers or {})
            with client.getresponse() as response:
                assert response.status == status
                return response.read()

        try:
            request("/api/desktop/health?nonce=bad", status=400)
            request("/api/desktop/health?nonce=port-0-abcdefgh", status=403)
            client.request("GET", f"/?ticket={create_pairing_ticket(token)}")
            with client.getresponse() as response:
                cookie = response.headers["Set-Cookie"].split(";")[0]
                response.read()
            path = "/api/desktop/shutdown"
            request(path, {"Cookie": cookie}, status=403)
            nonce = json.loads(request("/api/desktop/health?nonce=abcdefgh"))["challenge"]
            headers = {"X-Xsgent-Shutdown-Nonce": nonce, "X-Xsgent-Shutdown-Proof": "wrong"}
            request(path, headers, status=403)
            headers["X-Xsgent-Shutdown-Proof"] = hmac.new(
                token.encode(), f"xsgent-shutdown:{nonce}".encode(), "sha256"
            ).hexdigest()
            request(path, {**headers, "Origin": endpoint.url}, status=403)
            assert json.loads(request(path, headers)) == {"ok": True}
        finally:
            client.close()
        assert desktop._proc and desktop._proc.wait(timeout=8) == 0
    finally:
        desktop.stop()


def test_pid_identity_and_tree(tmp_path: Path) -> None:
    if not (sys.platform.startswith("linux") or os.name == "nt"):
        pytest.skip("仅 Windows 和 Linux 支持进程创建时间")
    script = """import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
print(child.pid, flush=True)
time.sleep(30)
"""
    with subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        start_new_session=os.name != "nt",
    ) as proc:
        try:
            assert proc.stdout
            child = int(proc.stdout.readline())
            stamp = service.get_process_create_time(proc.pid)
            assert stamp and service.pid_matches(proc.pid, stamp)
            assert not service.pid_matches(proc.pid, stamp + 1)
            service.terminate_pid(proc.pid, timeout=3 if os.name == "nt" else 0.2)
            proc.wait(timeout=5)
            deadline = time.monotonic() + 3
            while service.pid_alive(child) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not service.pid_alive(child)
        finally:
            if proc.poll() is None:
                proc.kill()


def test_ensure_running_reuses_saved_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """状态文件里记着的端口上已有 xSgent 服务时直接复用，不重新拉起。"""
    home = tmp_path / ".xsgent"
    service.write_state(service.DesktopState(port=5099, server_pid=None), home)
    probed: list[int] = []

    def fake_probe(port: int, token: str) -> dict[str, int]:
        probed.append(port)
        return {"pid": 123}

    monkeypatch.setattr(service, "probe_xsgent_server", fake_probe)
    desktop = service.DesktopService(home=home, cwd=tmp_path)
    assert desktop.ensure_running() == service.Endpoint(5099)
    assert desktop.endpoint == service.Endpoint(5099)
    assert probed == [5099]
    with pytest.raises(service.DesktopStartupError, match="外部服务"):
        desktop.restart()
    preferred = service.DesktopService(home=home, preferred_port=5100)
    monkeypatch.setattr(service, "port_available", lambda port: True)
    monkeypatch.setattr(preferred, "_start", service.Endpoint)
    assert preferred.ensure_running() == service.Endpoint(5100)
    assert probed == [5099]

    desktop.stop()
    state = service.read_state(home)
    assert state is not None and state.port == 5099 and state.server_pid is None


@pytest.mark.parametrize("launcher_stamp,expected", [(10, [101, 102]), (11, [102]), (None, [102])])
def test_recovery_checks_launcher_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, launcher_stamp: int | None, expected: list[int]
) -> None:
    state = service.DesktopState(
        5099,
        server_pid=102,
        server_create_time=20,
        launcher_pid=101,
        launcher_create_time=launcher_stamp,
        owned=True,
    )
    service.write_state(state, tmp_path)
    killed: list[int] = []
    clock = iter(range(0, 100, 10))
    monkeypatch.setattr(service, "probe_xsgent_server", lambda *a, **kw: {"pid": 102})
    monkeypatch.setattr(service, "pid_alive", lambda pid: True)
    monkeypatch.setattr(service, "get_process_create_time", lambda pid: {101: 10, 102: 20}[pid])
    monkeypatch.setattr(service, "terminate_pid", lambda pid, timeout: killed.append(pid))
    desktop = service.DesktopService(home=tmp_path)
    desktop.ensure_running()
    with monkeypatch.context() as patch:
        patch.setattr(service.time, "monotonic", lambda: next(clock))
        with pytest.raises(service.DesktopStartupError, match="仍在运行"):
            desktop.restart()
    assert killed == expected
    assert service.read_state(tmp_path) == state


def test_port_race_retries_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    desktop = service.DesktopService(home=tmp_path)
    attempts: list[int] = []

    def start(port: int) -> service.Endpoint:
        attempts.append(port)
        raise service.DesktopStartupError("端口被占用")

    monkeypatch.setattr(desktop, "_start", start)
    monkeypatch.setattr(service, "port_available", lambda port: not attempts)
    monkeypatch.setattr(service, "free_port", lambda: 5101)
    with pytest.raises(service.DesktopStartupError):
        desktop.ensure_running()
    assert attempts == [service.DEFAULT_PORT, 5101]


def test_start_failure_includes_log_tail(tmp_path: Path) -> None:
    """后台服务启动即退出时，错误信息带退出码与最近日志。"""
    home = tmp_path / ".xsgent"
    desktop = service.DesktopService(
        home=home,
        cwd=tmp_path,
        command=[sys.executable, "-c", "import sys; print('boom-detail'); sys.exit(3)"],
        ready_timeout=10,
    )
    desktop.log_path.parent.mkdir(parents=True, exist_ok=True)
    size = 5 * 1024 * 1024 + 1
    with desktop.log_path.open("wb") as log:
        log.truncate(size)
    with pytest.raises(service.DesktopStartupError) as excinfo:
        desktop.ensure_running()
    assert desktop.log_path.with_suffix(".log.1").stat().st_size == size
    message = str(excinfo.value)
    assert "退出码 3" in message
    assert "boom-detail" in message
    assert excinfo.value.log_path == service.server_log_file(home)


def test_log_tail_reads_last_lines(tmp_path: Path) -> None:
    """log_tail 只返回末尾若干行；文件不存在返回空串。"""
    log = tmp_path / "server.log"
    assert service.log_tail(log) == ""
    log.write_text("\n".join(f"line-{i}" for i in range(30)), encoding="utf-8")
    tail = service.log_tail(log, lines=3)
    assert tail.splitlines() == ["line-27", "line-28", "line-29"]


def test_parse_defaults_to_browser_mode() -> None:
    """默认用系统浏览器打开；--window 才是 WebView2 原生窗口。"""
    defaults = app._parse([])
    assert defaults.window is False
    assert defaults.minimized is False
    assert defaults.serve is False
    assert defaults.port == 0
    args = app._parse(["--window", "--minimized", "--port", "9000", "--serve"])
    assert args.window is True and args.minimized is True
    assert args.port == 9000 and args.serve is True


def test_ensure_streams_writes_utf8_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """--serve 时日志流强制 UTF-8，即使原有 stdout/stderr 是按 GBK 包装的流。"""
    import io

    log = tmp_path / "server.log"
    monkeypatch.setenv("XSGENT_DESKTOP_LOG", str(log))
    old_stream = io.TextIOWrapper(io.BytesIO(), encoding="gbk")
    monkeypatch.setattr(sys, "stdout", old_stream)
    monkeypatch.setattr(sys, "stderr", old_stream)
    app._ensure_streams(prefer_log=True)
    assert sys.stdout is sys.stderr
    print("配置加载失败：未配置 API key", file=sys.stderr, flush=True)
    assert "配置加载失败：未配置 API key" in log.read_text("utf-8")


def test_ensure_streams_reconfigures_existing_stream_utf8(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已有 std 流被统一改成 UTF-8，helper 的错误前缀不会按系统代码页输出。"""
    import io

    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="gbk")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    monkeypatch.delenv("XSGENT_DESKTOP_LOG", raising=False)
    app._ensure_streams(prefer_log=False)
    print("中文错误", file=sys.stderr, flush=True)
    assert "中文错误" in raw.getvalue().decode("utf-8")


def test_load_settings_allows_unconfigured_for_desktop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """桌面端可先无 API key 启动界面，由 Web 设置页补配模型来源。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    monkeypatch.delenv("XSGENT_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="未配置 API key"):
        load_settings(env={}, path=tmp_path / "config.toml")
    settings = load_settings(env={}, path=tmp_path / "config.toml", require_model=False)
    assert settings.api_key.get_secret_value() == ""
    assert settings.providers == ()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 命名互斥量/事件")
def test_single_instance_signals_primary() -> None:
    """副实例拿不到互斥量；signal_show 能唤醒主实例的 wait_for_show。"""
    suffix = f"{os.getpid()}-{id(object())}"
    mutex_name = rf"Local\xsgent-test-mutex-{suffix}"
    event_name = rf"Local\xsgent-test-show-{suffix}"
    first = instance.SingleInstance(mutex_name=mutex_name, event_name=event_name)
    second = instance.SingleInstance(mutex_name=mutex_name, event_name=event_name)
    assert first.acquire() is True
    try:
        assert second.acquire() is False
        assert second.signal_show(attempts=5, delay=0.05) is True
        assert first.wait_for_show(1000) is True
    finally:
        first.close()
        second.close()
