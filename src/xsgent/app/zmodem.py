"""经终端的 ZMODEM 传输（lrzsz 的 ``sz`` / ``rz``），带看门狗。TUI 与行模式共用。

``sz`` / ``rz`` 对着终端说话：终端支持 ZMODEM（Xshell、SecureCRT、MobaXterm、WindTerm、Tabby，
iTerm2 要配触发器）才会应答。不支持的终端永远不应答，``sz`` 会一直等到自己放弃（几分钟），屏幕上
只留下一串乱码，人还以为卡死了。所以不让它直接用终端，而是夹在中间转发字节并盯着：

- 终端迟迟没有回 ZMODEM 帧（握手超时）→ 结束进程，告诉用户这个终端大概不支持；
- 传到一半，两边都没有字节流动（停滞超时）→ 结束进程；
- 握手之前按 Ctrl+C → 立即取消。

结束进程后向终端发 ZMODEM 的取消序列，让已经进入接收状态的终端也退出来。
"""

from __future__ import annotations

import contextlib
import os
import select
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

SEND_HANDSHAKE_TIMEOUT = 20.0  # 下载：支持 ZMODEM 的终端看到 sz 的开场帧会立刻应答
RECEIVE_HANDSHAKE_TIMEOUT = 120.0  # 上传：终端先弹出选文件的窗口，人要花时间挑
STALL_TIMEOUT = 60.0  # 握手之后：终端可能在问“存到哪里”，给足时间
_REPLY = b"*\x18"  # 对方发来的任何 ZMODEM 帧头都以 ZPAD + ZDLE 开头
_CANCEL = b"\x18" * 8 + b"\x08" * 8  # ZMODEM 取消序列：8 个 CAN 加 8 个退格
_CTRL_C = b"\x03"


@dataclass(frozen=True)
class TransferResult:
    """一次传输的结果；``message`` 是给用户看的一句话。"""

    ok: bool
    message: str
    reason: str = ""  # "" 成功 / missing / no-tty / no-reply / stalled / cancelled / failed
    returncode: int | None = None


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _stop(process: subprocess.Popen[bytes]) -> None:
    """结束 sz / rz：先客气地请它退出，一秒内不走就强制结束。"""
    for stop in (process.terminate, process.kill):
        if process.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            stop()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(1)


def _last_line(raw: bytes) -> str:
    lines = [
        line.strip() for line in raw.decode("utf-8", "replace").replace("\r", "\n").split("\n")
    ]
    return next((line for line in reversed(lines) if line), "")


def transfer(
    command: Sequence[str],
    cwd: Path,
    label: str,
    *,
    handshake_timeout: float = SEND_HANDSHAKE_TIMEOUT,
    stall_timeout: float = STALL_TIMEOUT,
    tty: int | None = None,
) -> TransferResult:
    """在 ``cwd`` 里运行 ``command``（sz / rz）并把它接到终端上；调用前界面要先让出终端。

    ``tty`` 是终端的文件描述符，默认打开 ``/dev/tty``（测试里传伪终端）。
    """
    if shutil.which(command[0]) is None:
        return TransferResult(False, f"找不到 {command[0]}，请先安装 lrzsz", "missing")
    try:
        import termios
        import tty as tty_module
    except ImportError:  # Windows
        return TransferResult(False, f"这个系统不支持经终端{label}", "no-tty")
    own_tty = tty is None
    try:
        terminal = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY) if tty is None else tty
        saved = termios.tcgetattr(terminal)
    except (OSError, termios.error):
        return TransferResult(False, f"没有可用的终端，无法{label}", "no-tty")

    reason = ""
    errors = bytearray()
    process: subprocess.Popen[bytes] | None = None
    try:
        _write_all(
            terminal,
            f"\r\n[xsgent] 正在{label}：等待终端响应 ZMODEM，{handshake_timeout:.0f} 秒内"
            "没有响应会自动取消，按 Ctrl+C 立即取消\r\n".encode(),
        )
        tty_module.setraw(terminal, termios.TCSANOW)
        process = subprocess.Popen(
            list(command),
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert process.stdin is not None and process.stdout is not None
        assert process.stderr is not None
        to_child, from_child, child_errors = (
            process.stdin.fileno(),
            process.stdout.fileno(),
            process.stderr.fileno(),
        )
        open_pipes = {from_child, child_errors}
        started = last_activity = time.monotonic()
        handshaken = False
        heard = b""  # 握手前终端发来的最后几十个字节：帧头可能被拆成两次读到
        while not reason:
            now = time.monotonic()
            if not handshaken and now - started > handshake_timeout:
                reason = "no-reply"
                break
            if handshaken and now - last_activity > stall_timeout:
                reason = "stalled"
                break
            if from_child not in open_pipes and process.poll() is not None:
                break  # 进程已退出，输出也转发完了
            readable, _, _ = select.select([terminal, *open_pipes], [], [], 0.2)
            for fd in readable:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""
                if fd == terminal:
                    if not data:
                        reason = "cancelled"  # 终端没了（窗口被关掉）
                        break
                    if not handshaken:
                        heard = (heard + data)[-64:]
                        if _REPLY in heard:
                            handshaken = True
                        elif _CTRL_C in data:
                            reason = "cancelled"
                            break
                    last_activity = time.monotonic()
                    with contextlib.suppress(OSError):  # 进程刚好退出：剩下的不用送了
                        _write_all(to_child, data)
                elif not data:
                    open_pipes.discard(fd)
                elif fd == from_child:
                    _write_all(terminal, data)
                    last_activity = time.monotonic()
                else:
                    errors += data
                    del errors[:-4096]
        if reason:
            _stop(process)
            with contextlib.suppress(OSError):
                _write_all(terminal, _CANCEL)
    except OSError as exc:
        if process is not None:
            _stop(process)
        return TransferResult(False, f"{label}失败：{exc}", "failed")
    finally:
        if process is not None:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(2)
        with contextlib.suppress(OSError, termios.error):
            termios.tcsetattr(terminal, termios.TCSANOW, saved)
        with contextlib.suppress(OSError):
            _write_all(terminal, b"\r\n")
        if own_tty:
            os.close(terminal)

    assert process is not None  # 启动失败时上面已经返回
    code = process.returncode
    if reason == "no-reply":
        text = (
            f"终端在 {handshake_timeout:.0f} 秒内没有响应 ZMODEM，已取消{label}："
            "这个终端可能不支持 rz/sz"
        )
        return TransferResult(False, text, reason, code)
    if reason == "stalled":
        text = f"{label}超过 {stall_timeout:.0f} 秒没有进展，已取消"
        return TransferResult(False, text, reason, code)
    if reason == "cancelled":
        return TransferResult(False, f"已取消{label}", reason, code)
    if code != 0:
        detail = _last_line(bytes(errors)) or f"退出码 {code}"
        return TransferResult(False, f"{label}失败：{detail}", "failed", code)
    return TransferResult(True, f"{label}完成", "", code)


def send(
    path: Path,
    *,
    handshake_timeout: float = SEND_HANDSHAKE_TIMEOUT,
    stall_timeout: float = STALL_TIMEOUT,
    tty: int | None = None,
) -> TransferResult:
    """把本机的一个文件发给终端（下载）。"""
    name = path.name
    if name.startswith("-"):  # 不让 sz 把文件名当成选项
        name = f"./{name}"
    return transfer(
        ["sz", "-b", name],
        path.parent,
        "下载",
        handshake_timeout=handshake_timeout,
        stall_timeout=stall_timeout,
        tty=tty,
    )


def receive(
    folder: Path,
    *,
    handshake_timeout: float = RECEIVE_HANDSHAKE_TIMEOUT,
    stall_timeout: float = STALL_TIMEOUT,
    tty: int | None = None,
) -> TransferResult:
    """从终端接收文件到 ``folder``（上传）。"""
    return transfer(
        ["rz", "-b"],
        folder,
        "上传",
        handshake_timeout=handshake_timeout,
        stall_timeout=stall_timeout,
        tty=tty,
    )
