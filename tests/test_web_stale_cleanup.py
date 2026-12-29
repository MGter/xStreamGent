"""Web 旧进程清理与接管：cmdline 判定、PID 文件、停止策略、serve 与 CLI --replace。"""

from __future__ import annotations

import errno
import json
import os
import signal
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner
from pydantic import SecretStr

from xsgent import cli
from xsgent.config import Settings
from xsgent.web import server


def _dummy_settings() -> Settings:
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://127.0.0.1:9999/v1",
        model="test-model",
    )


def _in_use_exc(host: str, port: int) -> click.ClickException:
    cause = OSError(errno.EADDRINUSE, "Address already in use")
    exc = click.ClickException(
        f"无法监听 {host}:{port}：Address already in use（可用 --port 换一个端口）"
    )
    exc.__cause__ = cause
    return exc


class _FakeSocket:
    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self.closed = False

    def getsockname(self) -> tuple[str, int]:
        return (self._host, self._port)

    def close(self) -> None:
        self.closed = True


# ---- _is_xsgent_web_cmdline --------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "port"),
    [
        (["xsgent", "web"], 5080),
        (["/home/user/.venv/bin/xsgent", "web", "--port", "5080"], 5080),
        (["/usr/local/bin/xsgent", "web", "--port=8080", "--host", "0.0.0.0"], 8080),
        (["python3", "/home/user/.venv/bin/xsgent", "web", "--port", "5080"], 5080),
        (["/home/u/.venv/bin/python", "-m", "xsgent", "web"], 5080),
        (["python3.12", "-u", "-m", "xsgent", "web", "--port=6080"], 6080),
        (["python3", "-m", "xsgent.cli", "web", "--cwd", "/tmp", "--port", "5090"], 5090),
        (["xsgent", "web", "--port", "5080", "--port", "6080"], 6080),
        (["xsgent", "web", "--host", "127.0.0.1", "--cwd", "/tmp/proj"], 5080),
    ],
)
def test_is_xsgent_web_cmdline_matches_real_servers(argv: list[str], port: int) -> None:
    """常见直接可执行文件、python 脚本及 -m xsgent 启动形式应准确匹配端口。"""
    assert server._is_xsgent_web_cmdline(argv, port) is True


@pytest.mark.parametrize(
    ("argv", "port"),
    [
        ([], 5080),
        (["xsgent", "web"], 5081),
        (["xsgent", "web", "--port", "5081"], 5080),
        (["xsgent", "web", "--port=5080"], 5081),
        (["xsgent", "web", "--port", "5080", "--port", "6080"], 5080),
        (["xsgent", "web", "--port", "0"], 5080),
        (["xsgent", "web", "--port", "0"], 0),
        (["xsgent", "web", "--port", "abc"], 5080),
        (["xsgent", "web", "--port"], 5080),
        (["xsgent", "web", "--help"], 5080),
        (["xsgent", "chat"], 5080),
        (["xsgent", "run", "fix xsgent web --port 5080"], 5080),
        (["bash", "-c", "xsgent web --port 5080"], 5080),
        (["/bin/sh", "-c", "exec xsgent web"], 5080),
        (["grep", "xsgent", "web"], 5080),
        (["/home/u/.venv/bin/pytest", "tests/test_web.py", "xsgent", "web"], 5080),
        (["python3", "-m", "pytest", "xsgent", "web"], 5080),
        (["python3", "-c", "xsgent web --port 5080"], 5080),
        (["/usr/bin/env", "xsgent", "web", "--port", "5080"], 5080),
    ],
)
def test_is_xsgent_web_cmdline_rejects_unrelated_or_wrong_port(
    argv: list[str], port: int
) -> None:
    """非服务进程（bash/grep/pytest）、其他子命令、错误或非法端口一律拒绝。"""
    assert server._is_xsgent_web_cmdline(argv, port) is False


# ---- PID 文件 ----------------------------------------------------------------------


def test_pid_file_write_and_safe_remove(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PID 文件以 0600 原子写入，仅当 pid 与当前进程一致时才删除。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))

    path = server._write_pid_file(5080, ["127.0.0.1", "10.0.0.1"])
    assert path is not None
    assert path == tmp_path / "run" / "web-5080.pid"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600

    data = json.loads(path.read_text("utf-8"))
    assert data["pid"] == os.getpid()
    assert data["port"] == 5080
    assert data["hosts"] == ["127.0.0.1", "10.0.0.1"]
    assert isinstance(data["started_at"], str) and data["started_at"]

    # 模拟被新接管者覆盖后，旧进程退出不得误删
    other_payload = {**data, "pid": os.getpid() + 12345}
    path.write_text(json.dumps(other_payload), "utf-8")
    server._remove_pid_file(path)
    assert path.exists()

    # 若指定匹配 PID 或恢复自身 PID，则正常删除
    server._remove_pid_file(path, expected_pid=os.getpid() + 12345)
    assert not path.exists()

    # 重复删除不存在或损坏的文件应静默跳过
    server._remove_pid_file(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not-json", "utf-8")
    server._remove_pid_file(path)
    assert path.exists()


def test_serve_writes_actual_port_pid_file_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """serve() 按真实绑定端口（兼容 --port 0）写入 PID 文件，退出时删除。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    fake_sock = _FakeSocket("127.0.0.1", 43210)
    captured: dict[str, Any] = {}

    monkeypatch.setattr(server, "_listen", lambda _h, _p: fake_sock)
    monkeypatch.setattr(server, "load_token", lambda: "t" * 40)
    monkeypatch.setattr(server, "select_sandbox_provider", lambda: None)
    monkeypatch.setattr(server.ExtensionRuntime, "create", staticmethod(lambda *_a, **_k: None))
    monkeypatch.setattr(server, "create_app", lambda _hub, _token: object())

    class _FakeServer:
        def __init__(self, _config: Any) -> None:
            pass

        def run(self, sockets: list[Any]) -> None:
            pid_path = tmp_path / "run" / "web-43210.pid"
            assert pid_path.is_file()
            captured["pid_data"] = json.loads(pid_path.read_text("utf-8"))
            captured["sockets"] = sockets

    monkeypatch.setattr(server.uvicorn, "Server", _FakeServer)

    server.serve(_dummy_settings(), tmp_path, hosts=("127.0.0.1",), port=0, open_browser=False)

    assert captured["pid_data"]["pid"] == os.getpid()
    assert captured["pid_data"]["port"] == 43210
    assert captured["pid_data"]["hosts"] == ["127.0.0.1"]
    assert fake_sock.closed is True
    assert not (tmp_path / "run" / "web-43210.pid").exists()


def test_serve_does_not_delete_overwritten_pid_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """服务运行期间若 PID 文件被后来者接管重写，退出时不得删除新 PID 文件。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    fake_sock = _FakeSocket("127.0.0.1", 5080)
    pid_path = tmp_path / "run" / "web-5080.pid"

    monkeypatch.setattr(server, "_listen", lambda _h, _p: fake_sock)
    monkeypatch.setattr(server, "load_token", lambda: "t" * 40)
    monkeypatch.setattr(server, "select_sandbox_provider", lambda: None)
    monkeypatch.setattr(server.ExtensionRuntime, "create", staticmethod(lambda *_a, **_k: None))
    monkeypatch.setattr(server, "create_app", lambda _hub, _token: object())

    class _FakeServer:
        def __init__(self, _config: Any) -> None:
            pass

        def run(self, sockets: list[Any]) -> None:
            del sockets
            pid_path.write_text(json.dumps({"pid": os.getpid() + 999, "port": 5080}), "utf-8")

    monkeypatch.setattr(server.uvicorn, "Server", _FakeServer)

    server.serve(_dummy_settings(), tmp_path, hosts=("127.0.0.1",), port=5080, open_browser=False)

    assert pid_path.exists()
    assert json.loads(pid_path.read_text("utf-8"))["pid"] == os.getpid() + 999


# ---- find_stale_web_pids -----------------------------------------------------------


def test_find_stale_web_pids_verifies_cmdline_and_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PID 文件必须复核 cmdline 防复用；同时扫描 /proc 覆盖无 PID 文件的旧进程并去重。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    pid_path = server._pid_file_path(5080)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(json.dumps({"pid": 1001, "port": 5080}), "utf-8")

    self_pid = os.getpid()
    cmdlines = {
        self_pid: ["xsgent", "web", "--port", "5080"],
        1001: ["/venv/bin/xsgent", "web", "--port", "5080"],  # PID 文件命中且有效
        1002: ["python3", "-m", "xsgent", "web"],  # 无 PID 文件，默认 5080
        1003: ["nginx", "-g", "daemon off;"],  # 无关进程
        1004: ["xsgent", "web", "--port", "6080"],  # 其他端口
        1005: ["xsgent", "web", "--port", "5080"],  # 已退出
    }
    alive = {self_pid, 1001, 1002, 1003, 1004}

    monkeypatch.setattr(server, "_iter_proc_pids", lambda: [self_pid, 1001, 1002, 1003, 1004, 1005])
    monkeypatch.setattr(server, "_pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(server, "_cmdline_for_pid", lambda pid: cmdlines.get(pid))

    assert server.find_stale_web_pids(5080) == [1001, 1002]
    assert server.find_stale_web_pids(0) == []


def test_find_stale_web_pids_rejects_reused_pid_in_pid_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PID 文件里的 PID 若已被无关进程复用，绝不可返回该 PID。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    pid_path = server._pid_file_path(5080)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(json.dumps({"pid": 2222, "port": 5080}), "utf-8")

    monkeypatch.setattr(server, "_iter_proc_pids", lambda: [])
    monkeypatch.setattr(server, "_pid_alive", lambda pid: pid == 2222)
    monkeypatch.setattr(
        server, "_cmdline_for_pid", lambda pid: ["vim", "notes.md"] if pid == 2222 else None
    )

    assert server.find_stale_web_pids(5080) == []


# ---- stop_stale_web_processes ------------------------------------------------------


def test_stop_stale_web_processes_sigterm_then_clean_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """优先发送 SIGTERM；进程在超时内退出时不发 SIGKILL，并清理对应 PID 文件。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    fake_pid = os.getpid() + 10_001
    pid_path = server._pid_file_path(5080)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(json.dumps({"pid": fake_pid, "port": 5080}), "utf-8")

    alive = {fake_pid}
    sent: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        sent.append((pid, sig))
        if sig == signal.SIGTERM:
            alive.discard(pid)

    monkeypatch.setattr(server.os, "kill", fake_kill)
    monkeypatch.setattr(server, "_pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(server.time, "sleep", lambda _s: None)

    stopped = server.stop_stale_web_processes(
        5080, timeout=1.0, pids=[os.getpid(), -1, 0, fake_pid, fake_pid + 1]
    )

    assert stopped == [fake_pid]
    assert sent == [(fake_pid, signal.SIGTERM)]
    assert not pid_path.exists()


def test_stop_stale_web_processes_escalates_to_sigkill_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGTERM 超时后仍存活的进程必须升级为 SIGKILL。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    fake_pid = os.getpid() + 10_001
    pid_path = server._pid_file_path(5080)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(json.dumps({"pid": fake_pid, "port": 5080}), "utf-8")

    alive = {fake_pid}
    sent: list[tuple[int, int]] = []
    kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
    clock = [0.0]

    def fake_kill(pid: int, sig: int) -> None:
        sent.append((pid, sig))
        if sig == kill_sig:
            alive.discard(pid)

    def fake_sleep(dt: float) -> None:
        clock[0] += dt

    monkeypatch.setattr(server.os, "kill", fake_kill)
    monkeypatch.setattr(server, "_pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(server.time, "sleep", fake_sleep)

    stopped = server.stop_stale_web_processes(5080, timeout=0.2, pids=[fake_pid])

    assert stopped == [fake_pid]
    assert sent == [(fake_pid, signal.SIGTERM), (fake_pid, kill_sig)]
    assert not pid_path.exists()


def test_stop_stale_web_processes_handles_race_process_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发送 SIGTERM 时进程恰好已退出（ProcessLookupError）应安全跳过。"""
    fake_pid = os.getpid() + 10_001
    monkeypatch.setattr(server, "_pid_alive", lambda pid: pid == fake_pid)

    def fake_kill(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(server.os, "kill", fake_kill)
    assert server.stop_stale_web_processes(5080, pids=[fake_pid]) == []


# ---- _bind_listeners / serve(replace_existing=...) ---------------------------------


def test_bind_listeners_default_does_not_kill_stale_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """replace_existing=False 时不自动杀进程，而是给出旧 PID、kill 与 --replace 提示。"""
    stop_called = False

    def fake_stop(*_args: Any, **_kwargs: Any) -> list[int]:
        nonlocal stop_called
        stop_called = True
        return []

    monkeypatch.setattr(server, "_listen", lambda h, p: (_ for _ in ()).throw(_in_use_exc(h, p)))
    monkeypatch.setattr(server, "find_stale_web_pids", lambda _p: [1578929])
    monkeypatch.setattr(server, "stop_stale_web_processes", fake_stop)

    with pytest.raises(click.ClickException) as exc_info:
        server._bind_listeners(("127.0.0.1",), 5080, replace_existing=False)

    message = str(exc_info.value)
    assert "1578929" in message
    assert "kill 1578929" in message
    assert "--replace" in message
    assert stop_called is False


def test_bind_listeners_non_xsgent_conflict_keeps_port_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 xsgent web 进程占用端口时，保留 --port 换端口提示且不调用停止逻辑。"""
    monkeypatch.setattr(server, "_listen", lambda h, p: (_ for _ in ()).throw(_in_use_exc(h, p)))
    monkeypatch.setattr(server, "find_stale_web_pids", lambda _p: [])

    with pytest.raises(click.ClickException, match="--port"):
        server._bind_listeners(("127.0.0.1",), 5080, replace_existing=True)


def test_bind_listeners_replace_closes_partial_sockets_and_retries_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """replace_existing=True 遇 EADDRINUSE 时先关已绑定的部分 socket，清理后重试一次成功。"""
    first_partial = _FakeSocket("127.0.0.1", 5080)
    retry_socks = [_FakeSocket("127.0.0.1", 5080), _FakeSocket("10.0.0.2", 5080)]
    calls: list[tuple[str, int]] = []
    stopped_calls: list[tuple[int, Any]] = []

    def fake_listen(host: str, port: int) -> _FakeSocket:
        calls.append((host, port))
        if len(calls) == 1:
            return first_partial
        if len(calls) == 2:
            raise _in_use_exc(host, port)
        return retry_socks[len(calls) - 3]

    def fake_stop(port: int, *, timeout: float = 5.0, pids: Any = None) -> list[int]:
        del timeout
        stopped_calls.append((port, list(pids) if pids is not None else None))
        return [8888]

    monkeypatch.setattr(server, "_listen", fake_listen)
    monkeypatch.setattr(server, "find_stale_web_pids", lambda _p: [8888])
    monkeypatch.setattr(server, "stop_stale_web_processes", fake_stop)

    listeners, actual_port = server._bind_listeners(
        ("127.0.0.1", "10.0.0.2"), 5080, replace_existing=True
    )

    assert actual_port == 5080
    assert listeners == retry_socks
    assert first_partial.closed is True
    assert stopped_calls == [(5080, [8888])]
    assert "8888" in capsys.readouterr().err


def test_bind_listeners_replace_failure_after_retry_raises_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清理旧进程后重试仍 EADDRINUSE 时抛出清晰 ClickException，且不无限重试。"""
    attempts = 0

    def fake_listen(host: str, port: int) -> _FakeSocket:
        nonlocal attempts
        attempts += 1
        raise _in_use_exc(host, port)

    monkeypatch.setattr(server, "_listen", fake_listen)
    monkeypatch.setattr(server, "find_stale_web_pids", lambda _p: [7777])
    monkeypatch.setattr(server, "stop_stale_web_processes", lambda *_a, **_k: [7777])

    with pytest.raises(click.ClickException, match="仍被占用"):
        server._bind_listeners(("127.0.0.1",), 5080, replace_existing=True)

    assert attempts == 2


def test_bind_listeners_non_eaddrinuse_does_not_probe_stale_pids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 EADDRINUSE 错误直接抛出，不扫描旧进程。"""
    err = click.ClickException("权限不足")
    err.__cause__ = OSError(errno.EACCES, "Permission denied")

    def fail_probe(_port: int) -> list[int]:
        raise AssertionError("不应该扫描旧进程")

    monkeypatch.setattr(server, "_listen", lambda _h, _p: (_ for _ in ()).throw(err))
    monkeypatch.setattr(server, "find_stale_web_pids", fail_probe)

    with pytest.raises(click.ClickException, match="权限不足"):
        server._bind_listeners(("127.0.0.1",), 80, replace_existing=True)


# ---- CLI --replace 透传 ------------------------------------------------------------


@pytest.mark.parametrize(("extra_args", "expected"), [([], False), (["--replace"], True)])
def test_cli_web_passes_replace_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str],
    expected: bool,
) -> None:
    """xsgent web --replace 正确透传 replace_existing 给 server.serve。"""
    captured: dict[str, Any] = {}

    monkeypatch.setattr(cli, "_load_settings", _dummy_settings)
    monkeypatch.setattr(server, "serve", lambda *_a, **kwargs: captured.update(kwargs))

    result = CliRunner().invoke(
        cli.main,
        ["web", "--no-open", "--port", "6080", "--cwd", str(tmp_path), *extra_args],
    )

    assert result.exit_code == 0, result.output
    assert captured["port"] == 6080
    assert captured["replace_existing"] is expected
