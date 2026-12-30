"""本地的远程工作区客户端：一条 SSH 连接上跑远端宿主，按请求 id 复用并发。

连接跑在后台线程的事件循环里（同 LSP/MCP 管理器）：行模式每回合 ``asyncio.run`` 换新循环，
TUI 用自己的循环，都能共用同一条连接。连接断开后，下一次调用自动重连一次。

认证沿用系统 ssh：``~/.ssh/config``、密钥、ssh-agent、known_hosts（首次连接 accept-new）。
需要密码时通过临时 ``SSH_ASKPASS`` 脚本从子进程环境变量交给 ssh，密码不落盘、不进日志；
POSIX 下同一目标的多次 ssh（探测、上传、宿主）通过 ControlMaster 复用，只认证一次；
Windows OpenSSH 不支持 Unix socket ControlMaster，自动关闭复用并改用 ``.cmd`` + Python askpass。
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import itertools
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import Future as ConcurrentFuture
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from typing import Any, TypeVar

from xsgent.agent.sandbox_linux import SandboxBackend
from xsgent.agent.tools import ToolError
from xsgent.config import xsgent_home
from xsgent.logs import get_logger
from xsgent.remote.protocol import (
    CANCELLABLE_METHODS,
    MAX_LINE_BYTES,
    PROTOCOL_POLICY_VERSION,
    PROTOCOL_VERSION,
    RemoteError,
    backend_from_json,
    decode,
    encode,
)
from xsgent.remote.target import RemoteTarget
from xsgent.winconsole import hidden_window_kwargs

T = TypeVar("T")
_log = get_logger("remote")

CONNECT_TIMEOUT = 30.0
SSH_CONNECT_TIMEOUT_SECONDS = 10
CALL_TIMEOUT = 3600.0  # 单次调用上限；命令自己的超时由远端工具控制
SYNC_CALL_TIMEOUT = 60.0
STDERR_TAIL_LINES = 30
PASSWORD_ENV = "XSGENT_SSH_PASSWORD"
CONTROL_DIR_MAX = 40  # 目录 + "/" + 40 + 17 不超过 sun_path 上限

# 测试与“本机模拟”用：返回启动宿主的 argv（不经 ssh、不部署）
Launcher = Callable[[], list[str]]


def _is_windows() -> bool:
    return os.name == "nt"


def _ssh_binary() -> str:
    """探测本地 ssh 可执行文件；缺失时立即失败，不等超时。"""
    found = shutil.which("ssh")
    if found is None:
        hint = (
            "（Windows 可在“可选功能”中安装 OpenSSH 客户端，或安装 Git for Windows 并加入 PATH）"
            if _is_windows()
            else "（请安装 openssh-client 并确认 ssh 在 PATH 中）"
        )
        raise RemoteError(f"未在 PATH 中找到 ssh 可执行文件{hint}")
    return found


class RemoteWorkspace:
    """一个远端工作区的连接。线程安全；任意事件循环里都可以 await 它的方法。"""

    def __init__(
        self,
        target: RemoteTarget,
        *,
        password: str | None = None,
        launcher: Launcher | None = None,
        notice: Callable[[str], None] | None = None,
        platform: str | None = None,
    ) -> None:
        from xsgent.remote.bundle import RemotePlatform, normalize_platform

        self.target = target
        self._password = password
        self._launcher = launcher
        self._notice = notice
        self._platform: RemotePlatform | None = normalize_platform(platform)
        self._host_command: list[str] | None = None
        self.hello: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._ids = itertools.count(1)
        self._stderr: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._connecting: asyncio.Future[None] | None = None
        self._askpass_dir: tempfile.TemporaryDirectory[str] | None = None
        self._askpass_path: Path | None = None
        self._environment: str | None = None
        self.uploaded: tuple[str, ...] = ()
        self._readers: set[asyncio.Task[None]] = set()

    # ---- 公共接口 ----------------------------------------------------------------

    @property
    def remote_os(self) -> str:
        """远端操作系统标识：``linux`` / ``macos`` / ``windows``。"""
        os_field = str(self.hello.get("os") or "").strip().lower()
        if os_field in ("linux", "macos", "windows"):
            return os_field
        plat = str(self.hello.get("platform") or "").strip().lower()
        if plat.startswith("windows"):
            return "windows"
        if plat.startswith("darwin") or plat.startswith("macos"):
            return "macos"
        if self._platform in ("linux", "macos", "windows"):
            return self._platform
        return "linux"

    @property
    def is_windows_remote(self) -> bool:
        return self.remote_os == "windows"

    @property
    def path_sep(self) -> str:
        return "\\" if self.is_windows_remote else "/"

    def format_remote_path(self, path: Path | str) -> str:
        """按远端平台风格序列化路径，避免 Windows 客户端把 POSIX 路径变成反斜杠。"""
        if self.is_windows_remote:
            return str(path).replace("/", "\\")
        if isinstance(path, Path):
            return path.as_posix()
        return str(path).replace("\\", "/")

    @property
    def root_remote(self) -> str:
        """远端工作区的规范路径字符串（严格保持远端平台分隔符）。"""
        raw = str(self.hello.get("root") or self.target.path)
        return self.format_remote_path(raw)

    @property
    def root(self) -> Path:
        """远端工作区的绝对路径（宿主 resolve 后的结果；连接前为目标里的原样路径）。"""
        return Path(str(self.hello.get("root") or self.target.path))

    @property
    def policy_version(self) -> int:
        raw = self.hello.get("policy_version")
        return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else 1

    @property
    def backend(self) -> SandboxBackend | None:
        backend = backend_from_json(self.hello.get("backend"))
        if backend is not None and self.policy_version < PROTOCOL_POLICY_VERSION:
            # 旧协议的能力不能证明 strict 会被目标侧消费，展示与执行均保持保守。
            return replace(backend, capabilities=None)
        return backend

    @property
    def tool_names(self) -> list[str]:
        return [str(name) for name in self.hello.get("tools") or []]

    def describe(self) -> str:
        info = self.hello
        if not info:
            return self.target.display()
        return (
            f"{self.target.display()}（{info.get('user')}@{info.get('hostname')}，"
            f"{info.get('platform')}，Python {info.get('python')}）"
        )

    def start(self) -> dict[str, Any]:
        """同步：部署（如需要）并连接，返回宿主的 hello 信息。"""
        self._submit(self._ensure_connected()).result(CONNECT_TIMEOUT + 900)
        return self.hello

    async def start_async(self) -> dict[str, Any]:
        """同 start，但不占线程等待；取消时连接过程一并取消（之后仍需 close）。"""
        await asyncio.wrap_future(self._submit(self._ensure_connected()))
        return self.hello

    def moved(self, path: str) -> RemoteWorkspace:
        """同一台机器、同样的凭据，换一个工作区目录；返回尚未连接的新对象。"""
        return RemoteWorkspace(
            replace(self.target, path=path),
            password=self._password,
            notice=self._notice,
            platform=self._platform or self.remote_os,
        )

    async def browse(self, path: str) -> tuple[str, list[str]]:
        """远端任意目录的规范路径与子目录名（选择工作区用）。"""
        norm = self.format_remote_path(path) if path else ""
        try:
            data = await self.call("browse", {"path": norm})
        except _RemoteCallError as exc:
            raise RemoteError(f"无法打开目录 {norm or path}：{exc.message}") from exc
        return str(data["path"]), [str(name) for name in data["dirs"]]

    async def browse_detail(self, path: str) -> tuple[str, list[str], list[str]]:
        """同 browse，同时返回 Windows 远端的磁盘根列表（POSIX 远端为空）。"""
        norm = self.format_remote_path(path) if path else ""
        try:
            data = await self.call("browse", {"path": norm})
        except _RemoteCallError as exc:
            raise RemoteError(f"无法打开目录 {norm or path}：{exc.message}") from exc
        drives = [str(d) for d in data.get("drives") or ()]
        return str(data["path"]), [str(name) for name in data["dirs"]], drives

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """在任意事件循环里调用一个远端方法。"""
        return await asyncio.wrap_future(self._submit(self._call(method, params or {})))

    def call_sync(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = SYNC_CALL_TIMEOUT
    ) -> Any:
        """同步调用（用于系统提示词拼装等同步代码）；不能在后台循环线程里调用。"""
        future = self._submit(self._call(method, params or {}))
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise

    async def execute_structured(
        self, name: str, arguments: str, policy: dict[str, Any] | None
    ) -> tuple[str, dict[str, Any] | None]:
        """执行远端工具并返回 (文本输出, 结构化元信息)；旧版纯文本协议返回 meta=None。"""
        if isinstance(policy, dict) and policy.get("strict_isolation"):
            from xsgent.agent.sandbox_linux import SandboxUnavailable
            from xsgent.remote.protocol import (
                policy_from_json,
                validate_remote_strict_capability,
            )

            peer_ver = self.policy_version
            try:
                validate_remote_strict_capability(
                    policy_from_json(policy),
                    self.backend,
                    peer_policy_version=peer_ver,
                )
            except SandboxUnavailable as exc:
                raise ToolError(str(exc)) from None
        try:
            result = await self.call(
                "execute",
                {
                    "name": name,
                    "arguments": arguments,
                    "policy": policy,
                    "structured": True,
                },
            )
        except _RemoteCallError as exc:
            if exc.kind == "ToolError":
                raise ToolError(exc.message) from None
            raise ToolError(f"远端错误（{exc.kind}）：{exc.message}") from None
        except (RemoteError, TimeoutError) as exc:
            # 请求可能已经在远端执行；不得把无响应误认成确定失败或自动重试。
            return (
                f"远端执行结果未知：{exc}；请核实远端实际状态后再决定是否重试。",
                {"version": 1, "status": "unknown", "reason_code": "REMOTE_UNSTRUCTURED"},
            )
        if isinstance(result, dict) and "output" in result:
            raw_meta = result.get("meta")
            return str(result["output"]), raw_meta if isinstance(raw_meta, dict) else None
        return str(result), None

    async def execute(self, name: str, arguments: str, policy: dict[str, Any] | None) -> str:
        """执行远端工具；工具错误还原成 ToolError，连接错误也包装成 ToolError 交给模型。"""
        output, _ = await self.execute_structured(name, arguments, policy)
        return output

    def context_notes(self, *, environment: bool) -> dict[str, str | None]:
        """项目指令、缺 AGENTS.md 提示与（可选）环境信息，都从远端采集。"""
        data = self.call_sync("context", {"environment": environment})
        notes = {key: (str(value) if value else None) for key, value in dict(data).items()}
        env = notes.get("environment")
        if env:
            notes["environment"] = env + (
                f"\n- Remote workspace via SSH: {self.target.display()}. Every tool (files, "
                "search, commands, git) runs on that machine; paths are remote paths."
            )
        return notes

    def environment_note(self) -> str:
        """会话内缓存的远端环境信息（首次调用时采集）。"""
        if self._environment is None:
            self._environment = self.context_notes(environment=True).get("environment") or ""
        return self._environment

    # ---- 界面（TUI 文件浏览器）用的辅助 ---------------------------------------------
    # 远端与连接错误统一转成 OSError：界面按本地文件错误处理并显示，不会让整个 TUI 退出

    def stat(self, path: Path) -> tuple[int, int, bool, bool] | None:
        """(mtime_ns, size, 是否普通文件, 是否目录)；不存在返回 None。"""
        with _as_os_error():
            data = self.call_sync("stat", {"path": self.format_remote_path(path)})
        if not isinstance(data, list) or len(data) < 4:
            return None
        return int(data[0]), int(data[1]), bool(data[2]), bool(data[3])

    def listdir(self, folder: Path) -> list[tuple[str, bool]]:
        with _as_os_error():
            data = self.call_sync("listdir", {"path": self.format_remote_path(folder)})
        return [(str(name), bool(is_dir)) for name, is_dir in data]

    def read_bytes(self, path: Path, limit: int) -> bytes:
        with _as_os_error():
            params = {"path": self.format_remote_path(path), "limit": limit}
            data = self.call_sync("read_bytes", params)
        return base64.b64decode(data)

    async def exec(
        self, argv: list[str], *, limit: int = 1 << 20, timeout: float = 15
    ) -> tuple[int, bytes]:
        """在远端工作区根执行 git / rg（只读辅助命令），返回 (退出码, stdout)。"""
        try:
            with _as_os_error():
                data = await self.call("exec", {"argv": argv, "limit": limit, "timeout": timeout})
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"远端找不到 {argv[0]}，请在 {self.target.display()} 上安装并确认它在 PATH 中"
            ) from exc
        return int(data["code"]), base64.b64decode(data["stdout"])

    def editor_argv(self, path: Path) -> list[str]:
        """在远端用 $EDITOR（没有则 vim / vi）打开文件：ssh -t 交互会话。"""
        if self.is_windows_remote:
            # 路径是远端 Windows 的，不能用本机的 Path.parent/name 解析反斜杠。
            remote_path = PureWindowsPath(self.format_remote_path(path))
            parent_q = "'" + str(remote_path.parent).replace("'", "''") + "'"
            name_q = "'" + remote_path.name.replace("'", "''") + "'"
            ps_script = (
                f"Set-Location -LiteralPath {parent_q}; "
                "$ed = if ($env:VISUAL) { $env:VISUAL } "
                "elseif ($env:EDITOR) { $env:EDITOR } "
                "elseif (Get-Command nvim -ErrorAction SilentlyContinue) { 'nvim' } "
                "elseif (Get-Command vim -ErrorAction SilentlyContinue) { 'vim' } "
                "elseif (Get-Command nano -ErrorAction SilentlyContinue) { 'nano' } "
                "else { 'notepad' }; "
                f"& $ed {name_q}"
            )
            encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
            script = f"powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand {encoded}"
        else:
            script = (
                f"cd {shlex.quote(self.format_remote_path(path.parent))} && "
                "${VISUAL:-${EDITOR:-$(command -v vim || echo vi)}} "
                f"{shlex.quote(path.name)}"
            )
        argv = self.ssh_argv(script)
        argv.insert(1, "-t")
        argv.remove("-T")
        return argv

    def shell_argv(self) -> list[str]:
        """在远端工作区目录里开一个交互 shell（ssh -t，复用已有连接）；给终端面板用。"""
        if self.is_windows_remote:
            quoted = "'" + self.root_remote.replace("'", "''") + "'"
            cmd = f"powershell -NoLogo -NoExit -Command Set-Location -LiteralPath {quoted}"
            argv = self.ssh_argv(cmd)
        else:
            argv = self.ssh_argv(
                f'cd {shlex.quote(self.root_remote)} && exec "${{SHELL:-/bin/sh}}" -l'
            )
        argv.insert(1, "-t")
        argv.remove("-T")
        return argv

    def close(self) -> None:
        with self._lock:
            loop, thread = self._loop, self._thread
            self._loop = None
            self._thread = None
        if loop is not None:
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(self._shutdown(), loop).result(10)
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None:
                thread.join(timeout=10)
            with contextlib.suppress(RuntimeError):
                loop.close()
        if self._askpass_dir is not None:
            self._askpass_dir.cleanup()
            self._askpass_dir = None
            self._askpass_path = None

    # ---- ssh ----------------------------------------------------------------------

    def _control_path(self) -> str | None:
        """ControlMaster socket 路径（仅 POSIX）。

        Windows OpenSSH 不支持 Unix socket ControlMaster，直接返回 None。
        POSIX 下 Unix socket 路径上限约 104 字节，ssh 还要在 %C（40 字符）
        后面加 17 字符的临时后缀：目录太长时退回临时目录下按 uid 区分的私有短目录。
        """
        if _is_windows():
            return None
        uid = os.getuid()  # pyright: ignore[reportAttributeAccessIssue]
        directory = xsgent_home() / "remote" / "cm"
        if len(str(directory)) > CONTROL_DIR_MAX:
            directory = Path(tempfile.gettempdir()) / f"xsgent-cm-{uid}"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = directory.stat()
        if info.st_uid != uid or info.st_mode & 0o077:
            with contextlib.suppress(OSError):
                directory.chmod(0o700)
            if directory.stat().st_uid != uid or directory.stat().st_mode & 0o077:
                raise RemoteError(f"ControlMaster 目录不安全（属主或权限不对）：{directory}")
        return str(directory / "%C")

    def ssh_argv(self, remote_command: str) -> list[str]:
        _ssh_binary()
        argv = [
            "ssh",
            "-T",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=4",
            "-o",
            f"ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}",
        ]
        control_path = self._control_path()
        if control_path is not None:
            argv += [
                "-o",
                "ControlMaster=auto",
                "-o",
                f"ControlPath={control_path}",
                "-o",
                "ControlPersist=120",
            ]
        if self._password is None:
            argv += ["-o", "BatchMode=yes"]
        else:
            argv += ["-o", "NumberOfPasswordPrompts=1"]
        if self.target.port:
            argv += ["-p", str(self.target.port)]
        argv += [self.target.destination, remote_command]
        return argv

    def ssh_env(self) -> dict[str, str]:
        """ssh 子进程的环境（含密码认证所需的 SSH_ASKPASS）；给界面里的 ssh -t 用。"""
        return self._ssh_env()

    def _ssh_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self._password is None:
            return env
        if self._askpass_dir is None or self._askpass_path is None:
            self._askpass_dir = tempfile.TemporaryDirectory(prefix="xsgent-askpass-")
            base = Path(self._askpass_dir.name)
            # 脚本本身不含密码：密码只在 ssh 子进程的环境变量里
            if _is_windows():
                cmd_script = base / "askpass.cmd"
                if getattr(sys, "frozen", False):
                    # 冻结 exe 不能执行 .py 脚本，改走内置 --ssh-askpass 分支；
                    # 先切 UTF-8 代码页避免中文路径乱码
                    cmd_script.write_text(
                        f'@echo off\r\nchcp 65001 >nul\r\n"{sys.executable}" --ssh-askpass\r\n',
                        "utf-8",
                        newline="",
                    )
                else:
                    py_script = base / "askpass.py"
                    py_script.write_text(
                        (
                            "import os, sys\n"
                            f"sys.stdout.write(os.environ.get({PASSWORD_ENV!r}, '') + '\\n')\n"
                        ),
                        "utf-8",
                    )
                    cmd_script.write_text(
                        f'@echo off\r\nchcp 65001 >nul\r\n"{sys.executable}" "%~dp0askpass.py"\r\n',
                        "utf-8",
                        newline="",
                    )
                self._askpass_path = cmd_script
            else:
                script = base / "askpass.sh"
                script.write_text(f'#!/bin/sh\nprintf "%s\\n" "${PASSWORD_ENV}"\n', "utf-8")
                script.chmod(0o700)
                self._askpass_path = script
        env["SSH_ASKPASS"] = str(self._askpass_path)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env.setdefault("DISPLAY", ":0")
        env[PASSWORD_ENV] = self._password
        return env

    def run_script(self, script: str, stdin_file: Path | None, timeout: float) -> str:
        """同步执行一段远端 sh 脚本（POSIX 部署用）。"""
        return self.run_raw(f"sh -c {shlex.quote(script)}", stdin_file, timeout)

    def run_raw(self, command: str, stdin_file: Path | None, timeout: float) -> str:
        """同步执行远端原始命令（不包裹 sh -c，供 Windows PowerShell 等使用）。"""
        argv = self.ssh_argv(command)
        try:
            if stdin_file is not None:
                with stdin_file.open("rb") as handle:
                    result = subprocess.run(
                        argv,
                        stdin=handle,
                        capture_output=True,
                        timeout=timeout,
                        env=self._ssh_env(),
                        **hidden_window_kwargs(),
                    )
            else:
                result = subprocess.run(
                    argv,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=timeout,
                    env=self._ssh_env(),
                    **hidden_window_kwargs(),
                )
        except subprocess.TimeoutExpired as exc:
            raise RemoteError(f"连接 {self.target.display()} 超时（{timeout:g} 秒）") from exc
        except FileNotFoundError as exc:
            raise RemoteError("未在 PATH 中找到 ssh 可执行文件，无法建立远程连接") from exc
        except OSError as exc:
            raise RemoteError(f"无法执行 ssh：{exc}") from exc
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", "replace").strip()[-800:]
            raise RemoteError(
                f"ssh {self.target.destination} 失败（退出码 {result.returncode}）：{detail}"
            )
        return result.stdout.decode("utf-8", "replace")

    # ---- 后台循环 -----------------------------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                thread = threading.Thread(
                    target=loop.run_forever, name="xsgent-remote", daemon=True
                )
                thread.start()
                self._loop, self._thread = loop, thread
                atexit.register(self.close)
            return self._loop

    def _submit(self, coro: Coroutine[Any, Any, T]) -> ConcurrentFuture[T]:
        return asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())

    async def _ensure_connected(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        if self._connecting is not None:
            await asyncio.shield(self._connecting)
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._connecting = future
        try:
            try:
                await self._connect()
            except OSError as exc:  # 本机打包、临时目录等 IO 错误：调用方只需处理 RemoteError
                raise RemoteError(f"准备远程连接失败：{exc}") from exc
            future.set_result(None)
        except BaseException as exc:
            future.set_exception(exc if isinstance(exc, Exception) else RemoteError("连接被取消"))
            future.exception()
            raise
        finally:
            self._connecting = None

    def _command(self) -> list[str]:
        if self._launcher is not None:
            return self._launcher()
        if self._host_command is None:
            from xsgent.remote.bundle import deploy

            deployment = deploy(
                self.run_script,
                notice=self._notice,
                platform=self._platform,
                raw_ssh=self.run_raw,
                origin=self.target.origin,
                host_display=self.target.destination,
            )
            self._platform = deployment.target_os
            self.uploaded = deployment.uploaded
            self._host_command = self.ssh_argv(deployment.host_command(self.target.remote_path))
        return self._host_command

    async def _connect(self) -> None:
        _conn_started = time.monotonic()
        from xsgent.agent.toolchain.worker import run_thread_settled

        # Deployment may still be writing its private bundle/cache if the
        # caller cancels; do not release the connection owner until it settles.
        argv = await run_thread_settled(self._command)
        _log.info("远程宿主启动：%s", self.target.display())
        self._stderr.clear()
        env = self._ssh_env() if self._launcher is None else None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_LINE_BYTES,
                env=env,
                **hidden_window_kwargs(),
            )
        except FileNotFoundError as exc:
            raise RemoteError(f"未找到可执行文件：{argv[0]}") from exc
        except OSError as exc:
            raise RemoteError(f"无法启动远程连接：{exc}") from exc
        self._proc = proc
        for reader in (self._read_stdout(proc), self._read_stderr(proc)):
            task = asyncio.create_task(reader)
            self._readers.add(task)
            task.add_done_callback(self._readers.discard)
        try:
            hello = await asyncio.wait_for(self._request(proc, "hello", {}), CONNECT_TIMEOUT)
        except asyncio.CancelledError:
            if proc.stdin is not None:
                proc.stdin.close()
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)
            if self._proc is proc:
                self._proc = None
            raise
        except (TimeoutError, RemoteError, _RemoteCallError) as exc:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            from xsgent.agent.trace_audit import append_global_trace

            append_global_trace(
                "remote/connect",
                target=self.target.display(),
                ok=False,
                duration_ms=max(0, round((time.monotonic() - _conn_started) * 1000)),
                error=str(exc)[:160],
            )
            raise RemoteError(f"远端宿主没有正常启动：{exc}{self._stderr_tail()}") from exc
        if hello.get("protocol") != PROTOCOL_VERSION:
            proc.kill()
            raise RemoteError(
                f"远端宿主协议版本 {hello.get('protocol')} 与本地 {PROTOCOL_VERSION} 不一致"
            )
        self.hello = dict(hello)
        from xsgent.agent.trace_audit import append_global_trace

        append_global_trace(
            "remote/connect",
            target=self.target.display(),
            ok=True,
            duration_ms=max(0, round((time.monotonic() - _conn_started) * 1000)),
        )

    def _stderr_tail(self) -> str:
        lines = [line for line in self._stderr if line.strip()]
        return ("\n远端输出：\n" + "\n".join(lines[-10:])) if lines else ""

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    message = decode(line)
                except ValueError:
                    self._stderr.append(line.decode("utf-8", "replace").rstrip())
                    continue
                future = self._pending.pop(int(message.get("id") or 0), None)
                if future is None or future.done():
                    continue
                if "error" in message:
                    error = message.get("error") or {}
                    future.set_exception(
                        _RemoteCallError(str(error.get("type")), str(error.get("message")))
                    )
                else:
                    future.set_result(message.get("result"))
        except (ValueError, asyncio.LimitOverrunError) as exc:
            self._stderr.append(f"协议读取错误：{exc}")
            # 响应超过单行上限，后续数据已无法对齐：结束连接，否则等待中的调用会一直挂着
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        finally:
            await proc.wait()
            failure = RemoteError(
                f"与 {self.target.display()} 的连接已断开（退出码 {proc.returncode}）"
                f"{self._stderr_tail()}"
            )
            for request_id, future in list(self._pending.items()):
                if not future.done():
                    future.set_exception(failure)
                self._pending.pop(request_id, None)

    async def _read_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            self._stderr.append(text)
            _log.debug("remote stderr: %s", text)

    async def _request(
        self, proc: asyncio.subprocess.Process, method: str, params: dict[str, Any]
    ) -> Any:
        assert proc.stdin is not None
        request_id = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        sent = False
        try:
            proc.stdin.write(encode({"id": request_id, "method": method, "params": params}))
            sent = True
            await proc.stdin.drain()
            return await asyncio.wait_for(future, CALL_TIMEOUT)
        except (ConnectionError, RuntimeError) as exc:
            raise RemoteError(f"发送请求失败：{exc}") from exc
        except (asyncio.CancelledError, TimeoutError):
            # Old hosts ignore capability-free cancellation. Never retry a
            # mutation or claim remote rollback merely because local wait ends.
            if sent and self.hello.get("request_cancel") is True and method in CANCELLABLE_METHODS:
                with contextlib.suppress(Exception):
                    proc.stdin.write(
                        encode(
                            {
                                "id": next(self._ids),
                                "method": "cancel",
                                "params": {"request_id": request_id},
                            }
                        )
                    )
                    await asyncio.wait_for(proc.stdin.drain(), 1)
            raise
        finally:
            self._pending.pop(request_id, None)

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        for attempt in (1, 2):
            await self._ensure_connected()
            proc = self._proc
            assert proc is not None
            try:
                return await self._request(proc, method, params)
            except RemoteError:
                # 连接在调用中断开：重连后重试一次（execute 只在请求没送达时才安全，
                # 这里宿主已死，未完成的调用本就没有结果；写操作由模型看到错误后自行判断）
                if attempt == 2 or method in {"execute", "exec", "checkpoint"}:
                    raise
                _log.info("远程连接断开，重连：%s", self.target.display())
        raise AssertionError("unreachable")

    async def _shutdown(self) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._request(proc, "shutdown", {}), 5)
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), 5)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    def kill_connection_for_test(self) -> None:
        """测试用：直接杀掉宿主进程，模拟断线。"""
        proc = self._proc
        if proc is not None and proc.returncode is None:
            self._submit(_kill(proc)).result(10)


async def _kill(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()


class _RemoteCallError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message


@contextlib.contextmanager
def _as_os_error() -> Iterator[None]:
    """把远端方法抛出的错误与连接错误转成 OSError（远端文件不存在仍是 FileNotFoundError）。"""
    try:
        yield
    except _RemoteCallError as exc:
        kind = FileNotFoundError if exc.kind == "FileNotFoundError" else OSError
        raise kind(exc.message or exc.kind) from exc
    except RemoteError as exc:
        raise OSError(str(exc)) from exc


def run_ssh_askpass() -> int:
    """冻结模式下的 ``--ssh-askpass`` 内部入口：将环境变量中的 SSH 密码输出到 stdout。"""
    sys.stdout.write(os.environ.get(PASSWORD_ENV, "") + "\n")
    sys.stdout.flush()
    return 0
