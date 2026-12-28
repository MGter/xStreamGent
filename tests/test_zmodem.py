"""经终端的 ZMODEM 传输：用伪终端扮演“终端”，验证看门狗与真实的 sz → rz 传输。"""

from __future__ import annotations

import os
import pty
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from xsgent.app import zmodem
from xsgent.app.zmodem import TransferResult

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="需要伪终端")

# 假的 sz：先发一个开场帧，然后按脚本行事（真的 sz 在没有应答时会一直等）
_OPENING = r"import os, sys, time; os.write(1, b'**\x18B00000000000000\r\n'); "
HANG = [sys.executable, "-c", _OPENING + "time.sleep(60)"]
WAIT_REPLY_THEN_HANG = [sys.executable, "-c", _OPENING + "os.read(0, 64); time.sleep(60)"]
WAIT_REPLY_THEN_EXIT = [
    sys.executable,
    "-c",
    _OPENING + "data = os.read(0, 64); os.write(1, b'got:' + data[:2]); sys.exit(0)",
]
FAIL = [sys.executable, "-c", "import sys; sys.stderr.write('cannot open x\\n'); sys.exit(3)"]
REPLY = b"**\x18B0100000023be50\r\n"


def _run(
    command: list[str], terminal: Callable[[int], None], cwd: Path, **options: float
) -> tuple[TransferResult, bytes, float]:
    """在线程里跑 transfer，主线程用伪终端的另一头扮演终端；返回结果、终端收到的字节、耗时。"""
    master, slave = pty.openpty()
    received = bytearray()
    done = threading.Event()
    results: list[TransferResult] = []

    def work() -> None:
        try:
            results.append(zmodem.transfer(command, cwd, "下载", tty=slave, **options))
        finally:
            done.set()

    os.set_blocking(master, False)

    def drain() -> None:
        idle_since: float | None = None
        while True:
            try:
                data = os.read(master, 65536)
            except BlockingIOError:
                if done.is_set():
                    if idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since > 0.1:
                        return
                time.sleep(0.005)
                continue
            except OSError:
                return
            if not data:
                return
            idle_since = None
            received.extend(data)

    started = time.monotonic()
    worker = threading.Thread(target=work)
    reader = threading.Thread(target=drain, daemon=True)
    worker.start()
    reader.start()
    try:
        terminal(master)
        worker.join(20)
        assert not worker.is_alive(), "transfer 没有结束"
        reader.join(3)
        assert not reader.is_alive(), "终端输出读取线程没有结束"
    finally:
        elapsed = time.monotonic() - started
        os.close(slave)
        os.close(master)
    return results[0], bytes(received), elapsed


def test_terminal_that_never_answers_is_given_up_on(tmp_path: Path) -> None:
    """终端不支持 ZMODEM：等到握手超时就结束进程，而不是陪 sz 等几分钟。"""
    result, received, elapsed = _run(HANG, lambda master: None, tmp_path, handshake_timeout=0.6)
    assert not result.ok and result.reason == "no-reply"
    assert "没有响应 ZMODEM" in result.message and "不支持" in result.message
    assert elapsed < 6  # 进程被结束了，没有等它自己的 60 秒
    assert result.returncode is not None and result.returncode != 0
    assert b"**\x18B00000000000000" in received  # 开场帧转发给了终端
    assert received.rstrip(b"\r\n").endswith(b"\x18" * 8 + b"\x08" * 8)  # 结束后发了取消序列


def test_ctrl_c_before_the_handshake_cancels_at_once(tmp_path: Path) -> None:
    def press_ctrl_c(master: int) -> None:
        time.sleep(0.3)
        os.write(master, b"\x03")

    result, _, elapsed = _run(HANG, press_ctrl_c, tmp_path, handshake_timeout=30)
    assert result.reason == "cancelled" and result.message == "已取消下载"
    assert elapsed < 5


def test_transfer_that_stops_moving_is_killed(tmp_path: Path) -> None:
    """握手成功后两边都不再有字节：按停滞处理。"""

    def answer_once(master: int) -> None:
        time.sleep(0.2)
        os.write(master, REPLY)

    result, _, elapsed = _run(
        WAIT_REPLY_THEN_HANG, answer_once, tmp_path, handshake_timeout=5, stall_timeout=0.6
    )
    assert result.reason == "stalled" and "没有进展" in result.message
    assert elapsed < 6


def test_answer_reaches_the_program_and_success_is_reported(tmp_path: Path) -> None:
    def answer_once(master: int) -> None:
        time.sleep(0.2)
        os.write(master, REPLY)

    result, received, _ = _run(WAIT_REPLY_THEN_EXIT, answer_once, tmp_path, handshake_timeout=5)
    assert result.ok and result.message == "下载完成" and result.returncode == 0
    assert b"got:**" in received


def test_failure_reports_the_programs_last_words(tmp_path: Path) -> None:
    result, _, _ = _run(FAIL, lambda master: None, tmp_path, handshake_timeout=5)
    assert result.reason == "failed" and result.returncode == 3
    assert result.message == "下载失败：cannot open x"


def test_missing_program_is_explained(tmp_path: Path) -> None:
    result = zmodem.transfer(["sz-not-installed"], tmp_path, "下载", tty=0)
    assert result.reason == "missing" and "lrzsz" in result.message


@pytest.mark.skipif(shutil.which("sz") is None or shutil.which("rz") is None, reason="需要 lrzsz")
def test_real_sz_reaches_a_zmodem_terminal(tmp_path: Path) -> None:
    """真实的 sz 经过转发，把文件完整送到“终端”那头的 rz。"""
    source = tmp_path / "src"
    target = tmp_path / "dst"
    source.mkdir()
    target.mkdir()
    payload = os.urandom(300_000) + b"\x03\x18\x11\x13" * 100  # 含控制字符：握手后不能再当成取消
    (source / "data.bin").write_bytes(payload)

    master, slave = pty.openpty()
    # 终端那头：把伪终端的字节原样接到 rz 上（先设成原始模式，否则 0x03、换行会被行规程改写）
    import termios
    import tty

    tty.setraw(master, termios.TCSANOW)
    receiver = subprocess.Popen(["rz", "-b", "-q"], cwd=target, stdin=master, stdout=master)
    try:
        result = zmodem.send(source / "data.bin", tty=slave, handshake_timeout=10)
        receiver.wait(15)
    finally:
        receiver.kill()
        os.close(master)
        os.close(slave)
    assert result.ok, result
    assert (target / "data.bin").read_bytes() == payload
