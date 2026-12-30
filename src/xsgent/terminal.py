"""交互终端后端：在伪终端（PTY）里跑本机 shell 或 ssh，供 TUI 终端面板与 Web 终端共用。

- 本机工作区：在工作区目录里开用户自己的 ``$SHELL``。
- 远程工作区：``ssh -t`` 到那台机器并进入工作区目录，复用已有连接，不必再次认证。
- 任意主机：``ssh -t user@host``，密码等交互直接在终端里完成。

终端是用户自己的 shell，不经过 Agent 的沙箱与审批，模型也看不到其中的内容。
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import queue
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xsgent.logs import get_logger
from xsgent.remote.active import workspace_for
from xsgent.remote.target import RemoteTarget

_log = get_logger("terminal")

SCROLLBACK_BYTES = 256 * 1024  # 重新连上（切面板、刷新网页）时回放的最近输出
_READ_CHUNK = 64 * 1024
_WIN_INPUT_MAX_BYTES = 256 * 1024
_WIN_INPUT_QUEUE_ITEMS = 16
_HIGH_WATER = 512 * 1024  # 有订阅者积压超过这么多就暂停读取，让程序自己停下来等
# 子进程先把 PTY 设为控制终端再 exec：Ctrl+C、作业控制才正常。比 preexec_fn 在多线程下安全
# 同时恢复默认信号处置：用 `xsgent web &` 或 nohup 启动时会继承“忽略 SIGINT”，终端里就按不动 Ctrl+C
_CTTY_EXEC = (
    "import fcntl,os,signal,sys,termios;"
    "[signal.signal(s,signal.SIG_DFL) for s in signal.valid_signals()"
    " if s not in (signal.SIGKILL,signal.SIGSTOP) and signal.getsignal(s)==signal.SIG_IGN];"
    "signal.pthread_sigmask(signal.SIG_SETMASK,[]);"
    "fcntl.ioctl(0,termios.TIOCSCTTY,0);"
    "os.execvp(sys.argv[1],sys.argv[1:])"
)


class TerminalError(RuntimeError):
    """终端无法启动（已转换成面向用户的说明）。"""


@dataclass(frozen=True)
class TerminalSpec:
    """启动一个终端需要的全部信息；key 相同的终端会被复用。"""

    key: str
    title: str
    argv: tuple[str, ...]
    cwd: Path | None = None
    env: Mapping[str, str] | None = None


def parse_ssh_destination(text: str) -> RemoteTarget:
    """解析 ``[user@]host[:/目录]`` 或 ``ssh://user@host:2222``；不合法时抛 ValueError。"""
    value = text.strip()
    if not value or any(char.isspace() for char in value):
        raise ValueError("请输入 SSH 目标，例如 user@10.0.0.5 或 ~/.ssh/config 里的主机名")
    return RemoteTarget.parse_login(value)


def _default_windows_shell() -> str:
    """Windows 本地终端优先选择 PowerShell 7（pwsh），其次 Windows PowerShell，最后 cmd.exe。"""
    for candidate in ("pwsh.exe", "pwsh", "powershell.exe"):
        found = shutil.which(candidate)
        if found:
            return found
    return os.environ.get("COMSPEC", "cmd.exe")


def workspace_spec(root: Path) -> TerminalSpec:
    """root 所在机器上的终端：远程工作区走 ssh，否则是本机 shell。"""
    workspace = workspace_for(root)
    if workspace is not None:
        return TerminalSpec(
            key=f"workspace:{workspace.target.origin}{root}",
            title=f"{workspace.target.destination}:{root}",
            argv=tuple(workspace.shell_argv()),
            env=workspace.ssh_env(),
        )
    shell = _default_windows_shell() if os.name == "nt" else (os.environ.get("SHELL") or "/bin/sh")
    return TerminalSpec(key=f"workspace:{root}", title=f"本机 {root}", argv=(shell,), cwd=root)


def ssh_spec(destination: str) -> TerminalSpec:
    """直接 ssh 到任意主机；认证（密码、主机指纹确认）在终端里交互完成。"""
    target = parse_ssh_destination(destination)
    argv = ["ssh", "-t", "-o", "ServerAliveInterval=15"]
    if target.port:
        argv += ["-p", str(target.port)]
    argv.append(target.destination)
    if target.path != "~":
        folder = target.remote_path
        # ~ 开头的部分留给远端 shell 展开，其余按字面引用
        quoted = f"~/{shlex.quote(folder[2:])}" if folder.startswith("~/") else shlex.quote(folder)
        argv.append(f'cd {quoted} && exec "${{SHELL:-/bin/sh}}" -l')
    return TerminalSpec(
        key=f"ssh:{target.display()}",
        title=target.origin.removeprefix("ssh://"),
        argv=tuple(argv),
        cwd=Path.home(),
    )


def ssh_config_hosts(path: Path | None = None) -> list[str]:
    """``~/.ssh/config`` 里写明的主机别名（跳过通配），用作补全候选。"""
    config = path if path is not None else Path.home() / ".ssh" / "config"
    try:
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    hosts: list[str] = []
    for line in text.splitlines():
        match = re.match(r"\s*host(?:\s*=\s*|\s+)(.+)$", line, re.IGNORECASE)
        if match is None:
            continue
        for name in match.group(1).split():
            if not any(char in name for char in "*?!") and name not in hosts:
                hosts.append(name)
    return hosts


class TerminalReader:
    """一个订阅者：``read()`` 依次取输出；消费慢时终端会暂停读取。"""

    def __init__(self, terminal: Terminal, backlog: bytes) -> None:
        self._terminal = terminal
        self._chunks: deque[bytes] = deque([backlog] if backlog else [])
        self.pending = 0
        self.replaying = bool(backlog)  # 下一次 read() 含回放内容：其中的查询不应再应答
        self._ready = asyncio.Event()
        if backlog:
            self._ready.set()

    def push(self, data: bytes) -> None:
        self._chunks.append(data)
        self.pending += len(data)
        self._ready.set()

    def wake(self) -> None:
        self._ready.set()

    async def read(self) -> bytes | None:
        """下一段输出；终端已结束且没有剩余输出时返回 None。"""
        while not self._chunks:
            if self._terminal.closed:
                return None
            self._ready.clear()
            await self._ready.wait()
        data = b"".join(self._chunks)
        self._chunks.clear()
        self.pending = 0
        self.replaying = False
        self._terminal.resume_reading()
        return data

    def close(self) -> None:
        self._terminal.detach(self)


class Terminal:
    """一个正在运行的伪终端；必须在事件循环里创建和使用。"""

    def __init__(self, spec: TerminalSpec, *, columns: int = 80, lines: int = 24) -> None:
        self.spec = spec
        self.closed = False
        self.exit_code: int | None = None
        self._loop = asyncio.get_running_loop()
        self._readers: list[TerminalReader] = []
        self._history = bytearray()
        self._outgoing = bytearray()
        self._reading = False
        self._waiter: asyncio.Task[None] | None = None
        self._win_pty: Any = None
        self._win_thread: threading.Thread | None = None
        self._win_can_read = threading.Event()
        self._win_can_read.set()
        self._win_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._win_write_queue: queue.Queue[str | None] | None = None
        self._win_write_thread: threading.Thread | None = None
        self._master: int = -1

        if os.name == "nt":
            self._init_windows_conpty(spec, columns=columns, lines=lines)
            return
        if os.name != "posix":
            raise TerminalError("当前系统暂不支持内置终端面板")
        import pty
        env = dict(spec.env if spec.env is not None else os.environ)
        env.update(TERM="xterm-256color", COLORTERM="truecolor")
        if sys.platform == "linux" and not any(env.get(n) for n in ("LC_ALL", "LC_CTYPE", "LANG")):
            env["LC_CTYPE"] = "C.UTF-8"  # 由 systemd 等启动时没有 locale，中文会显示成乱码
        for name in ("TMUX", "TMUX_PANE", "COLUMNS", "LINES"):  # 不继承外层终端的状态
            env.pop(name, None)
        self._master, slave = pty.openpty()
        try:
            self.resize(columns, lines)
            self._process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _CTTY_EXEC, *spec.argv],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=spec.cwd,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            os.close(self._master)
            raise TerminalError(f"无法启动终端：{exc}") from exc
        finally:
            os.close(slave)
        os.set_blocking(self._master, False)
        self.resume_reading()
        _log.info("终端启动 %s pid=%d", spec.key, self._process.pid)

    def _init_windows_conpty(self, spec: TerminalSpec, *, columns: int, lines: int) -> None:
        """Windows 端基于 pywinpty（ConPTY）启动交互终端；未安装依赖时给出清晰提示。"""
        try:
            from winpty import PtyProcess  # type: ignore[import-not-found]
        except ImportError as exc:
            if getattr(sys, "frozen", False):
                raise TerminalError(
                    "当前打包版本未内置 Windows 终端组件（pywinpty），请改用外部终端或源码环境运行"
                ) from exc
            raise TerminalError(
                "Windows 终端面板需要安装 pywinpty（例如执行 uv add pywinpty 后重启服务）"
            ) from exc
        env = dict(spec.env if spec.env is not None else os.environ)
        env.setdefault("TERM", "xterm-256color")
        try:
            self._win_pty = PtyProcess.spawn(
                list(spec.argv),
                cwd=str(spec.cwd) if spec.cwd is not None else None,
                env=env,
                dimensions=(max(1, min(lines, 1000)), max(2, min(columns, 1000))),
            )
        except Exception as exc:
            raise TerminalError(f"无法启动 Windows 终端：{exc}") from exc
        self._win_write_queue = queue.Queue(maxsize=_WIN_INPUT_QUEUE_ITEMS)
        self._win_write_thread = threading.Thread(
            target=self._win_write_loop, name="xsgent-winpty-write", daemon=True
        )
        self._win_write_thread.start()
        self._win_thread = threading.Thread(
            target=self._win_read_loop, name="xsgent-winpty-read", daemon=True
        )
        self._win_thread.start()
        _log.info("Windows ConPTY 终端启动 %s", spec.key)

    def _win_read_loop(self) -> None:
        pty_proc = self._win_pty
        if pty_proc is None:
            return
        try:
            while not self.closed and pty_proc.isalive():
                if not self._win_can_read.wait(timeout=0.1):
                    if self._loop.is_closed():
                        break
                    continue
                if self.closed or self._loop.is_closed():
                    break
                try:
                    chunk = pty_proc.read(4096)
                except EOFError:
                    break
                except Exception:
                    break
                if not chunk:
                    break
                data = chunk.encode("utf-8", "replace") if isinstance(chunk, str) else bytes(chunk)
                if self._loop.is_closed():
                    break
                # 等待事件循环接纳本块数据；不能只检查订阅者积压而让线程排队无界回调。
                delivered = threading.Event()

                def deliver(payload: bytes = data, ack: threading.Event = delivered) -> None:
                    try:
                        self._push_output(payload)
                    finally:
                        ack.set()

                self._loop.call_soon_threadsafe(deliver)
                while not delivered.wait(timeout=0.1):
                    if self.closed or self._loop.is_closed():
                        return
        finally:
            if not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._finish_windows)

    def _win_write_loop(self) -> None:
        pty_proc = self._win_pty
        write_queue = self._win_write_queue
        if pty_proc is None or write_queue is None:
            return
        while True:
            item = write_queue.get()
            if item is None or self.closed:
                break
            try:
                pty_proc.write(item)
            except Exception:
                break

    def _push_output(self, data: bytes) -> None:
        if self.closed or not data:
            return
        self._history += data
        if len(self._history) > 2 * SCROLLBACK_BYTES:
            del self._history[:-SCROLLBACK_BYTES]
        for reader in self._readers:
            reader.push(data)
        if any(reader.pending > _HIGH_WATER for reader in self._readers):
            self._win_can_read.clear()

    def _finish_windows(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._win_can_read.set()
        if self._win_write_queue is not None:
            with contextlib.suppress(queue.Full):
                self._win_write_queue.put_nowait(None)
        pty_proc = self._win_pty
        if pty_proc is not None:
            with contextlib.suppress(Exception):
                self.exit_code = getattr(pty_proc, "exitstatus", None)
        _log.info("Windows 终端结束 %s 退出码=%s", self.spec.key, self.exit_code)
        for reader in self._readers:
            reader.wake()

    # ---- 输出 ------------------------------------------------------------------

    def attach(self) -> TerminalReader:
        """新增订阅者；先回放最近的输出（从整行开始，避免截断的转义序列）。"""
        backlog = bytes(self._history)
        if len(backlog) >= SCROLLBACK_BYTES:
            backlog = backlog[backlog.find(b"\n") + 1 :]
        reader = TerminalReader(self, backlog)
        self._readers.append(reader)
        return reader

    def detach(self, reader: TerminalReader) -> None:
        if reader in self._readers:
            self._readers.remove(reader)
        self.resume_reading()

    def resume_reading(self) -> None:
        if self.closed:
            return
        if any(reader.pending > _HIGH_WATER for reader in self._readers):
            return
        if self._win_pty is not None:
            self._win_can_read.set()
            return
        if self._reading:
            return
        self._reading = True
        self._loop.add_reader(self._master, self._on_readable)

    def _pause_reading(self) -> None:
        if self._reading:
            self._reading = False
            self._loop.remove_reader(self._master)

    def _on_readable(self) -> None:
        try:
            data = os.read(self._master, _READ_CHUNK)
        except BlockingIOError:
            return
        except OSError:  # Linux 上另一端全部关闭时返回 EIO
            data = b""
        if not data:
            self._finish()
            return
        self._history += data
        if len(self._history) > 2 * SCROLLBACK_BYTES:
            del self._history[:-SCROLLBACK_BYTES]
        for reader in self._readers:
            reader.push(data)
        if any(reader.pending > _HIGH_WATER for reader in self._readers):
            self._pause_reading()

    # ---- 输入 ------------------------------------------------------------------

    def write(self, data: bytes) -> None:
        if self.closed or not data:
            return
        if self._win_pty is not None:
            if len(data) > _WIN_INPUT_MAX_BYTES or (
                self._win_write_queue is not None and self._win_write_queue.full()
            ):
                self._win_decoder.reset()
                self._push_output(
                    "\r\n[终端输入过大或积压，未发送本次输入，请核对命令后重试]\r\n".encode()
                )
                return
            text = self._win_decoder.decode(data, final=False)
            if not text:
                return
            if self._win_write_queue is not None:
                self._win_write_queue.put_nowait(text)
            else:
                with contextlib.suppress(Exception):
                    self._win_pty.write(text)
            return
        idle = not self._outgoing
        self._outgoing += data
        if idle:
            self._flush()

    def _flush(self) -> None:
        try:
            written = os.write(self._master, self._outgoing)
        except BlockingIOError:
            written = 0
        except OSError:
            self._outgoing.clear()
            self._loop.remove_writer(self._master)
            return
        del self._outgoing[:written]
        if self._outgoing:  # 程序没在读输入：等可写时继续，不阻塞界面
            self._loop.add_writer(self._master, self._flush)
        else:
            self._loop.remove_writer(self._master)

    def resize(self, columns: int, lines: int) -> None:
        if self.closed:
            return
        if self._win_pty is not None:
            with contextlib.suppress(Exception):
                self._win_pty.setwinsize(max(1, min(lines, 1000)), max(2, min(columns, 1000)))
            return
        import fcntl
        import termios

        size = struct.pack("HHHH", max(1, min(lines, 1000)), max(2, min(columns, 1000)), 0, 0)
        fcntl.ioctl(self._master, termios.TIOCSWINSZ, size)

    # ---- 结束 ------------------------------------------------------------------

    def _finish(self) -> None:
        """PTY 已断开（shell 退出或被关闭）：释放描述符，在后台回收子进程。"""
        if self.closed:
            return
        self._pause_reading()
        self._loop.remove_writer(self._master)
        self.closed = True
        os.close(self._master)
        self._waiter = self._loop.create_task(self._reap(), name="xsgent-terminal-reap")

    async def _reap(self) -> None:
        for sig in (None, signal.SIGHUP, signal.SIGKILL):
            if sig is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self._process.pid, sig)
            for _ in range(20):
                self.exit_code = self._process.poll()
                if self.exit_code is not None:
                    break
                await asyncio.sleep(0.05)
            if self.exit_code is not None:
                break
        _log.info("终端结束 %s 退出码=%s", self.spec.key, self.exit_code)
        for reader in self._readers:
            reader.wake()

    async def aclose(self) -> None:
        """结束终端：挂断整个会话，不肯退出的强制结束。"""
        if self._win_pty is not None:
            if not self.closed:
                with contextlib.suppress(Exception):
                    self._win_pty.close(force=True)
                self._finish_windows()
            return
        if not self.closed:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self._process.pid, signal.SIGHUP)
            self._finish()
        if self._waiter is not None:
            await self._waiter


class TerminalPool:
    """按 key 复用终端：切换会话、关掉面板或刷新网页都不会丢掉正在跑的程序。"""

    def __init__(self) -> None:
        self._terminals: dict[str, Terminal] = {}

    def get(self, spec: TerminalSpec, *, columns: int = 80, lines: int = 24) -> Terminal:
        """取正在运行的同 key 终端；没有或已结束时新开一个。"""
        terminal = self._terminals.get(spec.key)
        if terminal is None or terminal.closed:
            terminal = Terminal(spec, columns=columns, lines=lines)
            self._terminals[spec.key] = terminal
        return terminal

    def has_live(self) -> bool:
        return any(not terminal.closed for terminal in self._terminals.values())

    async def aclose(self) -> None:
        terminals = list(self._terminals.values())
        self._terminals.clear()
        await asyncio.gather(*(terminal.aclose() for terminal in terminals))
