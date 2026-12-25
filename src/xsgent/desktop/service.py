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
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from xsgent.paths import xsgent_home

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
        """带令牌的首页地址：服务端会把它换成 Cookie 并 303 到 /。"""
        return f"{self.url}?token={token}"


@dataclasses.dataclass
class DesktopState:
    """``~/.xsgent/desktop/state.json``：上次用过的端口与桌面壳拉起的服务 PID。"""

    port: int
    server_pid: int | None = None
    started_at: str | None = None

    def to_json(self) -> dict[str, object]:
        return {"port": self.port, "server_pid": self.server_pid, "started_at": self.started_at}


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
    pid = raw.get("server_pid")
    server_pid = pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None
    started = raw.get("started_at")
    return DesktopState(
        port=port,
        server_pid=server_pid,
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
    except OSError:
        return ""


def _opener() -> urllib.request.OpenerDirector:
    # 绕开系统代理：全局代理（Clash 等）有时会把 127.0.0.1 也接管走
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_xsgent_server(port: int, *, timeout: float = _PROBE_TIMEOUT) -> bool:
    """探测 ``127.0.0.1:port`` 上是否是 xSgent Web 服务。

    未登录访问首页会得到 401 + 登录页（标题 xSgent），跟随 303 后也是这个结果。
    """
    if not 0 < port < 65536:
        return False
    url = f"http://{_LOOPBACK}:{port}/"
    try:
        with _opener().open(url, timeout=timeout) as response:
            body = response.read(4096).decode("utf-8", "replace")
            return "xSgent" in body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(4096).decode("utf-8", "replace")
        except OSError:
            return False
        finally:
            exc.close()
        return exc.code == 401 and "xSgent" in body
    except (OSError, urllib.error.URLError, ValueError):
        return False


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
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                timeout=timeout,
                check=False,
            )
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def server_command(port: int, cwd: Path) -> list[str]:
    """拉起服务子进程的命令。

    打包（PyInstaller 冻结）后是同一个 exe 的 ``--serve`` 模式；开发时是
    ``python -m xsgent.desktop --serve``。
    """
    args = ["--serve", "--host", _LOOPBACK, "--port", str(port), "--cwd", str(cwd)]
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
        self._pid: int | None = None  # 本桌面壳负责停止的服务 PID（自己拉起的，或接管上次遗留的）
        self.endpoint: Endpoint | None = None

    @property
    def log_path(self) -> Path:
        return server_log_file(self.home)

    def ensure_running(self) -> Endpoint:
        """保证本地服务在跑，返回它的地址。"""
        if self.endpoint is not None and is_xsgent_server(self.endpoint.port):
            return self.endpoint
        state = read_state(self.home)
        if state is not None and is_xsgent_server(state.port):
            # 已在运行：上次桌面壳异常退出留下的，或用户自己开的 `xsgent web`
            self.endpoint = Endpoint(state.port)
            if state.server_pid is not None and pid_alive(state.server_pid):
                self._pid = state.server_pid
            return self.endpoint
        port = choose_port(self.preferred_port, saved=state.port if state is not None else None)
        return self._start(port)

    def _start(self, port: int) -> Endpoint:
        log_path = self.log_path
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DesktopStartupError(f"无法创建数据目录 {log_path.parent}：{exc}") from exc
        command = self._command if self._command is not None else server_command(port, self.cwd)
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["XSGENT_DESKTOP_LOG"] = str(log_path)
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        stamp = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
        try:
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
            raise DesktopStartupError(
                f"无法启动后台服务进程：{exc}", log_path=log_path
            ) from exc
        self._proc = proc
        self._pid = proc.pid
        self._wait_ready(proc, port, log_path)
        self.endpoint = Endpoint(port)
        write_state(
            DesktopState(
                port=port,
                server_pid=proc.pid,
                started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            ),
            self.home,
        )
        return self.endpoint

    def _wait_ready(self, proc: subprocess.Popen[bytes], port: int, log_path: Path) -> None:
        deadline = time.monotonic() + self._ready_timeout
        while time.monotonic() < deadline:
            code = proc.poll()
            if code is not None:
                self._proc = None
                self._pid = None
                detail = f"后台服务启动失败（退出码 {code}）。"
                tail = log_tail(log_path)
                if tail:
                    detail += f"\n\n最近日志：\n{tail}"
                raise DesktopStartupError(detail, log_path=log_path)
            if is_xsgent_server(port, timeout=0.5):
                return
            time.sleep(0.1)
        self._proc = None
        self._pid = None
        terminate_pid(proc.pid)
        raise DesktopStartupError(
            f"等待后台服务就绪超时（{self._ready_timeout:.0f} 秒，端口 {port}）。",
            log_path=log_path,
        )

    def restart(self) -> Endpoint:
        """重启后台服务（先停再起，端口沿用）。"""
        self.stop()
        return self.ensure_running()

    def stop(self) -> None:
        """停止本桌面壳拉起的（或接管的）服务进程；不属于自己的服务不动。"""
        proc, pid = self._proc, self._pid
        self._proc = None
        self._pid = None
        endpoint, self.endpoint = self.endpoint, None
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=1.0)
            # 进程树里的终端等子进程一起清掉
            terminate_pid(proc.pid)
        elif pid is not None:
            terminate_pid(pid)
        if endpoint is not None:
            self._cleanup(port=endpoint.port)

    def _cleanup(self, *, port: int) -> None:
        """清掉强杀后残留的 PID 文件，并在状态文件里抹掉服务 PID（保留端口）。

        不比对 PID 是否等于 ``proc.pid``：开发模式下 venv 的 ``python.exe`` 是转发器，
        真正的服务进程是它的子进程，PID 文件里记的是子进程 PID。
        """
        pid_file = self.home / "run" / f"web-{port}.pid"
        try:
            data = json.loads(pid_file.read_text("utf-8"))
        except (OSError, ValueError):
            data = None
        recorded = data.get("pid") if isinstance(data, dict) else None
        if (
            isinstance(recorded, int)
            and not isinstance(recorded, bool)
            and not pid_alive(recorded)
        ):
            with contextlib.suppress(OSError):
                pid_file.unlink(missing_ok=True)
        state = read_state(self.home)
        if state is not None and state.port == port:
            write_state(DesktopState(port=port, server_pid=None), self.home)
