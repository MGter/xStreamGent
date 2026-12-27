"""桌面端本地服务管理：选端口、拉起 ``xsgent web`` 子进程、健康检查与停止。

桌面壳（托盘 + 原生窗口）不自己跑 Web 服务，而是在后台挂一个独立子进程（同一个 exe 的
``--serve`` 模式）。这样关掉窗口、甚至桌面壳崩溃，正在跑的回合也不受影响；桌面壳退出时
只停自己拉起（或接管）的那个服务进程。

状态文件 ``~/.xsgent/desktop/state.json`` 记住上次端口与服务 PID；服务日志写到
``~/.xsgent/desktop/server.log``。
"""

from __future__ import annotations

import contextlib
import dataclasses
import hmac
import http.client
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from xsgent.app.pairing import create_pairing_ticket
from xsgent.paths import xsgent_home
from xsgent.winconsole import hidden_window_kwargs

DEFAULT_PORT = 5080
_LOOPBACK = "127.0.0.1"
_PROBE_TIMEOUT = 1.5
_READY_TIMEOUT = 30.0
_STOP_TIMEOUT = 5.0
_STILL_ACTIVE = 259  # Windows GetExitCodeProcess 的 STILL_ACTIVE


class DesktopStartupError(RuntimeError):
    """后台服务没能启动；带上详细原因与日志路径，方便界面直接弹给用户看。"""

    def __init__(self, message: str, *, log_path: Path | None = None) -> None:
        super().__init__(message)
        self.log_path = log_path


@dataclasses.dataclass(frozen=True)
class Endpoint:
    """本地服务地址（只监听回环地址）。"""

    port: int

    @property
    def url(self) -> str:
        return f"http://{_LOOPBACK}:{self.port}/"

    def login_url(self, token: str) -> str:
        """带短期配对票据的首页地址：服务端会把它换成 Cookie 并 303 到 /。"""
        if not probe_xsgent_server(self.port, token):
            logging.warning("端口 %s 身份校验失败，取消自动登录", self.port)
            return "about:blank"
        return f"{self.url}?{urlencode({'ticket': create_pairing_ticket(token)})}"


@dataclasses.dataclass
class DesktopState:
    """``~/.xsgent/desktop/state.json``：上次用过的端口与桌面壳拉起的服务 PID。"""

    port: int
    server_pid: int | None = None
    started_at: str | None = None

    launcher_pid: int | None = None
    launcher_create_time: int | None = None
    server_create_time: int | None = None
    owned: bool = False

    def to_json(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def desktop_dir(home: Path | None = None) -> Path:
    """桌面端运行数据目录：``~/.xsgent/desktop``。"""
    return (home if home is not None else xsgent_home()) / "desktop"


def state_file(home: Path | None = None) -> Path:
    return desktop_dir(home) / "state.json"


def server_log_file(home: Path | None = None) -> Path:
    return desktop_dir(home) / "server.log"


def webview_storage_dir(home: Path | None = None) -> Path:
    """WebView2 用户数据目录（Cookie、localStorage 靠它持久化）。"""
    return desktop_dir(home) / "webview"


def read_state(home: Path | None = None) -> DesktopState | None:
    try:
        raw = json.loads(state_file(home).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    port = raw.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        return None

    def positive(key: str, maximum: int = 2**64 - 1) -> int | None:
        value = raw.get(key)
        return value if type(value) is int and 0 < value <= maximum else None

    started = raw.get("started_at")
    return DesktopState(
        port=port,
        server_pid=positive("server_pid", 2**31 - 1),
        launcher_pid=positive("launcher_pid", 2**31 - 1),
        launcher_create_time=positive("launcher_create_time"),
        server_create_time=positive("server_create_time"),
        owned=raw.get("owned") is True,
        started_at=started if isinstance(started, str) else None,
    )


def write_state(state: DesktopState, home: Path | None = None) -> None:
    """原子写状态文件；失败只影响“记住端口/接管旧进程”，不阻断桌面使用。"""
    path = state_file(home)
    temp: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".state.")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state.to_json(), stream, ensure_ascii=False)
        os.replace(temp, path)
        temp = None
    except OSError:
        pass
    finally:
        if temp is not None:
            with contextlib.suppress(OSError):
                Path(temp).unlink(missing_ok=True)


def read_token(home: Path | None = None) -> str:
    """读取网页访问令牌（服务启动时写进 ``~/.xsgent/web-token``）；读不到返回空串。"""
    path = (home if home is not None else xsgent_home()) / "web-token"
    try:
        return path.read_text("utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def _control(
    port: int, path: str, timeout: float, headers: dict[str, str] | None = None
) -> dict[str, object]:
    # 直接连接回环地址，不经过系统代理，不跟随任何 HTTP 重定向。
    conn = http.client.HTTPConnection(_LOOPBACK, port, timeout=timeout)
    try:
        conn.request("POST" if headers else "GET", "/api/desktop/" + path, headers=headers or {})
        with conn.getresponse() as response:
            if response.status == 200:
                data = json.loads(response.read(4096))
                if isinstance(data, dict):
                    return data
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        pass
    finally:
        conn.close()
    return {}


def probe_xsgent_server(
    port: int, token: str, *, timeout: float = _PROBE_TIMEOUT
) -> dict[str, object] | None:
    if not token or not 0 < port < 65536:
        return None
    nonce = f"port-{port}-{secrets.token_hex(24)}"
    data = _control(port, f"health?nonce={nonce}", timeout)
    expected = hmac.new(token.encode(), f"xsgent-health:{nonce}".encode(), "sha256").hexdigest()
    proof, pid = data.get("proof"), data.get("pid")
    if (
        data.get("service") == "xsgent"
        and data.get("nonce") == nonce
        and type(pid) is int
        and 0 < pid < 2**31
        and isinstance(proof, str)
        and proof.isascii()
        and hmac.compare_digest(proof, expected)
    ):
        return data
    return None


def _shutdown(port: int, token: str, pid: int) -> None:
    health = probe_xsgent_server(port, token, timeout=0.5)
    if not health or health["pid"] != pid:
        return
    nonce = health.get("challenge")
    if not isinstance(nonce, str) or len(nonce) != 48 or not nonce.isascii() or not nonce.isalnum():
        return
    proof = hmac.new(token.encode(), f"xsgent-shutdown:{nonce}".encode(), "sha256")
    _control(
        port,
        "shutdown",
        0.5,
        {"X-Xsgent-Shutdown-Nonce": nonce, "X-Xsgent-Shutdown-Proof": proof.hexdigest()},
    )


def port_available(port: int) -> bool:
    """端口当前能否在 127.0.0.1 上监听（Windows 用独占绑定，避免被别的进程悄悄抢走）。"""
    if not 0 < port < 65536:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        try:
            sock.bind((_LOOPBACK, port))
        except OSError:
            return False
    return True


def free_port() -> int:
    """让系统分配一个空闲的回环端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((_LOOPBACK, 0))
        return int(sock.getsockname()[1])


def choose_port(preferred: int | None = None, *, saved: int | None = None) -> int:
    """选端口：用户指定端口 > 上次用过的端口 > 默认 5080，都被占用时让系统分配。"""
    candidates = [port for port in (preferred, saved, DEFAULT_PORT) if port and 0 < port < 65536]
    for candidate in dict.fromkeys(candidates):
        if port_available(candidate):
            return candidate
    return free_port()


def log_tail(path: Path, *, lines: int = 20) -> str:
    try:
        text = path.read_text("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _linux_stat(pid: int) -> list[bytes]:
    try:
        return Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[-1].split()
    except OSError:
        return []


def get_process_create_time(pid: int) -> int | None:
    if os.name == "nt":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = (ctypes.c_uint, ctypes.c_int, ctypes.c_uint)
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel.GetProcessTimes.argtypes = (ctypes.c_void_p,) + (
            ctypes.POINTER(ctypes.c_uint64),
        ) * 4
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            times = [ctypes.c_uint64() for _ in range(4)]
            if kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return times[0].value
        finally:
            kernel.CloseHandle(handle)
    elif sys.platform.startswith("linux"):
        with contextlib.suppress(IndexError, ValueError):
            return int(_linux_stat(pid)[19])  # comm 后从第 3 字段开始
    return None


def pid_matches(pid: int, expected_create_time: int | None) -> bool:
    return pid_alive(pid) and (
        expected_create_time is None or get_process_create_time(pid) == expected_create_time
    )


def pid_alive(pid: int) -> bool:
    """进程是否还活着（Windows 用 OpenProcess + GetExitCodeProcess，POSIX 用 kill 0）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = (ctypes.c_uint, ctypes.c_int, ctypes.c_uint)
        kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    if os.name == "posix":
        if sys.platform.startswith("linux") and _linux_stat(pid)[:1] == [b"Z"]:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    return False


def terminate_pid(pid: int, *, timeout: float = _STOP_TIMEOUT) -> None:
    """尽力终止进程及其子进程树：Windows 用 ``taskkill /T /F``，POSIX 先 SIGTERM 再 SIGKILL。"""
    if pid <= 0 or not pid_alive(pid):
        return
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
                **hidden_window_kwargs(),
            )
        return
    # 仅对独立会话的组长发送组信号，避免波及桌面壳所在的进程组。
    with contextlib.suppress(ProcessLookupError, PermissionError):
        send = os.killpg if os.getsid(pid) == pid else os.kill
        send(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if send is os.kill and not pid_alive(pid):
                return
            send(pid, 0)
            time.sleep(0.05)
        send(pid, signal.SIGKILL)


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def server_command(
    port: int, cwd: Path, *, home: Path | None = None
) -> list[str]:
    """拉起服务子进程的命令。

    打包（PyInstaller 冻结）后是同一个 exe 的 ``--serve`` 模式；开发时是
    ``python -m xsgent.desktop --serve``。
    默认仅监听 ``127.0.0.1``；若用户在设置页修改了绑定 IP，重启后按设置监听并保留回环健康探测。
    """
    from xsgent.web.network import load_web_network_config

    hosts = load_web_network_config(home).effective_bind_hosts(ensure_loopback=True)
    args = ["--serve"]
    for host in hosts:
        args.extend(["--host", host])
    args.extend(["--port", str(port), "--cwd", str(cwd)])
    if _is_frozen():
        return [sys.executable, *args]
    return [sys.executable, "-m", "xsgent.desktop", *args]


class DesktopService:
    """管理桌面壳背后的本地 Web 服务：复用已运行的、没有就拉起、退出时只停自己拉起的。"""

    def __init__(
        self,
        *,
        home: Path | None = None,
        cwd: Path | None = None,
        preferred_port: int | None = None,
        command: list[str] | None = None,
        ready_timeout: float = _READY_TIMEOUT,
    ) -> None:
        self.home = home if home is not None else xsgent_home()
        self.cwd = cwd if cwd is not None else Path.home()
        self.preferred_port = preferred_port
        self._command = command
        self._ready_timeout = ready_timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._owned: DesktopState | None = None
        self.endpoint: Endpoint | None = None

    @property
    def log_path(self) -> Path:
        return server_log_file(self.home)

    def ensure_running(self) -> Endpoint:
        """保证本地服务在跑，返回它的地址。"""
        state = self._owned or read_state(self.home)
        saved = state.port if state else None
        if state and self.preferred_port in (None, state.port):
            health = probe_xsgent_server(state.port, read_token(self.home))
            if health:
                if (
                    state.owned
                    and state.server_pid
                    and state.server_pid == health["pid"]
                    and state.server_create_time is not None
                    and pid_matches(state.server_pid, state.server_create_time)
                ):
                    self._owned = state
                else:
                    self._owned = None
                self.endpoint = Endpoint(state.port)
                return self.endpoint
            logging.warning("端口 %s 未通过服务身份校验，尝试启动新服务", state.port)
        port = choose_port(self.preferred_port, saved=saved)
        return self._start_with_retry(port)

    def _start_with_retry(self, port: int) -> Endpoint:
        try:
            return self._start(port)
        except DesktopStartupError:
            if self.preferred_port is not None or port_available(port):
                raise
            return self._start(free_port())

    def _start(self, port: int) -> Endpoint:
        log_path = self.log_path
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DesktopStartupError(f"无法创建数据目录 {log_path.parent}：{exc}") from exc
        command = (
            self._command
            if self._command is not None
            else server_command(port, self.cwd, home=self.home)
        )
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["XSGENT_DESKTOP_LOG"] = str(log_path)
        env["XSGENT_HOME"] = str(self.home.resolve())
        instance = secrets.token_hex(24)
        env["XSGENT_DESKTOP_INSTANCE"] = instance
        flags = int(hidden_window_kwargs(new_process_group=True).get("creationflags", 0))
        stamp = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
        try:
            if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
                log_path.replace(log_path.with_suffix(".log.1"))
            with open(log_path, "ab") as log:
                log.write(f"\n===== {stamp} 启动 xsgent web（端口 {port}）=====\n".encode())
                log.flush()
                proc = subprocess.Popen(
                    command,
                    cwd=str(self.cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=env,
                    creationflags=flags,
                    start_new_session=os.name != "nt",
                    close_fds=True,
                )
        except OSError as exc:
            raise DesktopStartupError(f"无法启动后台服务进程：{exc}", log_path=log_path) from exc
        self._proc = proc
        created = get_process_create_time(proc.pid)
        pid = self._wait_ready(proc, port, log_path, instance)
        self.endpoint = Endpoint(port)
        self._owned = DesktopState(
            port=port,
            server_pid=pid,
            launcher_pid=proc.pid,
            launcher_create_time=created,
            server_create_time=get_process_create_time(pid),
            owned=True,
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        write_state(self._owned, self.home)
        return self.endpoint

    def _wait_ready(
        self, proc: subprocess.Popen[bytes], port: int, log_path: Path, instance: str
    ) -> int:
        deadline = time.monotonic() + self._ready_timeout
        while time.monotonic() < deadline:
            code = proc.poll()
            if code is not None:
                self._proc = None
                detail = f"后台服务启动失败（退出码 {code}）。"
                tail = log_tail(log_path)
                if tail:
                    detail += f"\n\n最近日志：\n{tail}"
                raise DesktopStartupError(detail, log_path=log_path)
            health = probe_xsgent_server(port, read_token(self.home), timeout=0.5)
            if health and health.get("instance") == instance and isinstance(health["pid"], int):
                return health["pid"]
            time.sleep(0.1)
        self._proc = None
        if proc.poll() is None:
            terminate_pid(proc.pid, timeout=1)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1)
        raise DesktopStartupError(
            f"等待后台服务就绪超时（{self._ready_timeout:.0f} 秒，端口 {port}）。",
            log_path=log_path,
        )

    def restart(self) -> Endpoint:
        """重启后台服务（先停再起，端口沿用）。"""
        endpoint = self.endpoint
        if endpoint is None:
            return self.ensure_running()
        if self._owned is None:
            raise DesktopStartupError("当前为外部服务，无法代为重启，请手动停止。")
        self.stop()
        health = probe_xsgent_server(endpoint.port, read_token(self.home))
        if self._owned or health:
            raise DesktopStartupError("旧服务仍在运行，无法重启。")
        return self._start_with_retry(endpoint.port)

    def stop(self) -> None:
        """停止本桌面壳拉起的（或接管的）服务进程；不属于自己的服务不动。"""
        state = self._owned
        if not state or not state.server_pid:
            self.endpoint = None
            return
        targets = [
            (state.launcher_pid, state.launcher_create_time),
            (state.server_pid, state.server_create_time),
        ]

        def alive(pid: int | None, created: int | None) -> bool:
            if not pid or pid == os.getpid():
                return False
            if self._proc and pid == self._proc.pid and self._proc.poll() is not None:
                return False
            if created is None:
                return self._proc is not None and self._proc.pid == pid
            return pid_matches(pid, created)

        def stopped() -> bool:
            return not any(alive(*target) for target in targets) and port_available(state.port)

        deadline = time.monotonic() + 4
        if alive(state.server_pid, state.server_create_time):
            _shutdown(state.port, read_token(self.home), state.server_pid)
            while time.monotonic() < deadline and not stopped():
                time.sleep(0.05)
        if not stopped():
            for pid, created in dict.fromkeys(targets):
                if pid and alive(pid, created):
                    terminate_pid(pid, timeout=5 if os.name == "nt" else 1)
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and not stopped():
                time.sleep(0.05)
        if any(alive(*target) for target in targets):
            logging.warning("服务进程仍存活，保留状态以便重试")
            return
        self._cleanup(state)
        self._proc = None
        self._owned = None
        self.endpoint = None

    def _cleanup(self, owned: DesktopState) -> None:
        """清掉强杀后残留的 PID 文件，并在状态文件里抹掉服务 PID（保留端口）。

        不比对 PID 是否等于 ``proc.pid``：开发模式下 venv 的 ``python.exe`` 是转发器，
        真正的服务进程是它的子进程，PID 文件里记的是子进程 PID。
        """
        port = owned.port
        pid_file = self.home / "run" / f"web-{port}.pid"
        try:
            data = json.loads(pid_file.read_text("utf-8"))
        except (OSError, ValueError):
            data = None
        recorded = data.get("pid") if isinstance(data, dict) else None
        if (
            isinstance(recorded, int)
            and not isinstance(recorded, bool)
            and recorded == owned.server_pid
            and not pid_alive(recorded)
        ):
            with contextlib.suppress(OSError):
                pid_file.unlink(missing_ok=True)
        state = read_state(self.home)
        if state == owned:
            write_state(DesktopState(port=port, server_pid=None), self.home)
