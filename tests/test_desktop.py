"""xSgent 桌面端（本地服务管理、单实例、入口参数）的单元测试。"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from xsgent.config import ConfigError, load_settings
from xsgent.desktop import app, instance, service


def test_endpoint_urls() -> None:
    """Endpoint 生成回环首页地址与带令牌的登录地址。"""
    endpoint = service.Endpoint(5123)
    assert endpoint.url == "http://127.0.0.1:5123/"
    assert endpoint.login_url("abc") == "http://127.0.0.1:5123/?token=abc"


def test_state_roundtrip_and_tolerant_read(tmp_path: Path) -> None:
    """状态文件可原子读写；损坏内容或越界端口按“没有状态”处理。"""
    home = tmp_path / ".xsgent"
    state = service.DesktopState(
        port=5081, server_pid=4321, started_at="2026-12-25T00:00:00+00:00"
    )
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


def test_server_command_dev_and_frozen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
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


def _start_http_server(status: int, body: str) -> tuple[HTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            payload = body.encode("utf-8")
            self.send_response(status)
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


def test_is_xsgent_server_probes_login_page() -> None:
    """401 且页面带 xSgent 才算 xSgent 服务；其它 HTTP 服务不算。"""
    xsgent_server, xsgent_port = _start_http_server(401, "<title>xSgent</title>")
    try:
        assert service.is_xsgent_server(xsgent_port) is True
    finally:
        xsgent_server.shutdown()
        xsgent_server.server_close()

    other_server, other_port = _start_http_server(200, "<title>other</title>")
    try:
        assert service.is_xsgent_server(other_port) is False
    finally:
        other_server.shutdown()
        other_server.server_close()

    assert service.is_xsgent_server(0) is False
    assert service.is_xsgent_server(70000) is False


def test_ensure_running_reuses_saved_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """状态文件里记着的端口上已有 xSgent 服务时直接复用，不重新拉起。"""
    home = tmp_path / ".xsgent"
    service.write_state(service.DesktopState(port=5099, server_pid=None), home)
    probed: list[int] = []

    def fake_probe(port: int, *, timeout: float = 1.5) -> bool:
        probed.append(port)
        return port == 5099

    monkeypatch.setattr(service, "is_xsgent_server", fake_probe)
    desktop = service.DesktopService(home=home, cwd=tmp_path)
    assert desktop.ensure_running() == service.Endpoint(5099)
    assert desktop.endpoint == service.Endpoint(5099)
    assert probed == [5099]

    desktop.stop()
    state = service.read_state(home)
    assert state is not None and state.port == 5099 and state.server_pid is None


def test_start_failure_includes_log_tail(tmp_path: Path) -> None:
    """后台服务启动即退出时，错误信息带退出码与最近日志。"""
    home = tmp_path / ".xsgent"
    desktop = service.DesktopService(
        home=home,
        cwd=tmp_path,
        command=[sys.executable, "-c", "import sys; print('boom-detail'); sys.exit(3)"],
        ready_timeout=10,
    )
    with pytest.raises(service.DesktopStartupError) as excinfo:
        desktop.ensure_running()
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


def test_ensure_streams_writes_utf8_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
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
