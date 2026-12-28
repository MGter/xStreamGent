"""终端后端与 TUI 终端面板：PTY 读写、缩放、回放、SSH 目标解析、按键归属。"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from pathlib import Path
from typing import Any

import pytest

from xsgent.cli import _slash_candidates
from xsgent.terminal import (
    Terminal,
    TerminalPool,
    TerminalReader,
    TerminalSpec,
    ssh_config_hosts,
    ssh_spec,
    workspace_spec,
)
from xsgent.tui.keymap import load_keymap
from xsgent.tui.preferences import write_json
from xsgent.tui.terminal_panel import TerminalEmulator, TerminalPanel, TerminalView
from xsgent.tui.widgets import PromptInput


def _shell(tmp_path: Path) -> TerminalSpec:
    return TerminalSpec(key="t", title="t", argv=("/bin/sh",), cwd=tmp_path)


async def _until(reader: TerminalReader, needle: bytes, seen: bytes = b"") -> bytes:
    async with asyncio.timeout(10):
        while needle not in seen:
            data = await reader.read()
            assert data is not None, seen
            seen += data
    return seen


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY 集成测试")
async def test_terminal_runs_shell_with_controlling_tty(tmp_path: Path) -> None:
    terminal = Terminal(_shell(tmp_path), columns=90, lines=20)
    reader = terminal.attach()
    terminal.write(b"stty size; pwd; tty\n")
    out = await _until(reader, b"/dev/pts")
    assert b"20 90" in out and str(tmp_path).encode() in out
    terminal.resize(70, 10)
    terminal.write(b"stty size\n")
    await _until(reader, b"10 70")
    # 由子进程自己报告就绪：此时它已是前台进程，Ctrl+C 不会落在 shell 的 fork 空档里
    terminal.write(b"sh -c 'echo go-$((1+1)); exec sleep 60'\n")
    await _until(reader, b"go-2")
    terminal.write(b"\x03")  # 有控制终端时才能打断
    await asyncio.sleep(0.5)
    terminal.write(b"echo alive-$((40+2))\n")
    await _until(reader, b"alive-42")
    late = terminal.attach()  # 后来的订阅者先收到回放
    assert b"alive-42" in (await late.read() or b"")
    terminal.write(b"exit 3\n")
    async with asyncio.timeout(10):
        while await reader.read() is not None:
            pass
        await terminal.aclose()
    assert terminal.closed and terminal.exit_code == 3


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY 集成测试")
async def test_slow_reader_pauses_output_and_close_kills_program(tmp_path: Path) -> None:
    pool = TerminalPool()
    terminal = pool.get(_shell(tmp_path))
    assert pool.get(_shell(tmp_path)) is terminal
    reader = terminal.attach()
    terminal.write(b"yes\n")
    await asyncio.sleep(0.5)
    assert 0 < reader.pending < 2 * 1024 * 1024  # 没人读就不再无限堆积
    assert len(await reader.read() or b"") > 0
    started = time.monotonic()
    await pool.aclose()
    assert terminal.closed and terminal.exit_code is not None
    assert time.monotonic() - started < 5


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY 集成测试")
async def test_ctrl_c_works_when_started_with_ignored_sigint(tmp_path: Path) -> None:
    """``xsgent web &`` / nohup 启动时进程忽略 SIGINT，不能传染给终端里的程序。"""
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        terminal = Terminal(_shell(tmp_path))
    finally:
        signal.signal(signal.SIGINT, previous)
    reader = terminal.attach()
    terminal.write(b"grep SigIgn /proc/self/status; echo end-$((1+1))\n")
    out = await _until(reader, b"end-2")
    await terminal.aclose()
    mask = int(out.split(b"SigIgn:")[1].split()[0], 16)
    assert not mask & (1 << (signal.SIGINT - 1))


def test_ssh_spec_builds_safe_argv() -> None:
    spec = ssh_spec("ssh://me@10.0.0.5:2222/srv/a b".replace(" ", "_"))
    assert spec.argv[:2] == ("ssh", "-t") and "2222" in spec.argv
    assert spec.argv[-2] == "me@10.0.0.5" and "/srv/a_b" in spec.argv[-1]
    assert ssh_spec("box").argv[-1] == "box"
    assert "'$(id)'" in ssh_spec("me@h:~/$(id)").argv[-1]
    for bad in ("", "-oProxyCommand=x", "a b"):
        with pytest.raises(ValueError):
            ssh_spec(bad)


def test_ssh_config_hosts_and_completion(monkeypatch: Any, tmp_path: Path) -> None:
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "config").write_text("Host *\n  X y\nHost dev build-*\nhost=lab !no\n")
    # Windows Path.home() 优先 USERPROFILE，而非 POSIX HOME。
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert Path.home() == tmp_path
    assert ssh_config_hosts() == ["dev", "lab"]
    assert _slash_candidates("/ssh ") == ["local", "dev", "lab"]
    assert _slash_candidates("/ssh d") == ["dev"]


def test_emulator_alternate_screen_history_and_split_sequences() -> None:
    emulator = TerminalEmulator(20, 4)
    emulator.feed("".join(f"line{n}\r\n" for n in range(6)).encode() + "中文$ ".encode())
    screen = emulator.screen
    assert screen.display[3].startswith("中文$") and len(screen.history) == 3
    emulator.feed(b"\x1b[?1049h\x1b[2J\x1b[HVIM\x1b[>4;2m\x1b[>")
    emulator.feed(b"0qok")  # 被拆成两段的序列不能漏成文字
    assert screen.display[0].startswith("VIMok") and not screen.buffer[0][3].underscore
    emulator.feed(b"\x1b[?1049l")
    assert screen.display[3].startswith("中文$")
    screen.resize(2, 20)  # 变矮时保留光标所在的提示符行
    assert screen.display[1].startswith("中文$")
    assert emulator.feed(b"\x1b[6n").startswith("\x1b[2;")
    emulator.feed(b"\x1b[?4mok")  # vim 查询键盘模式：不能当成样式解析而丢掉后面的输出
    assert "ok" in "".join(screen.display)


def test_new_default_key_yields_to_user_binding(_isolated_xsgent_home: Path) -> None:
    write_json(_isolated_xsgent_home / "tui-keys.json", {"panel.files": "alt+j"})
    keys = load_keymap()
    assert keys["panel.files"] == "alt+j" and keys["panel.terminal"] == "alt+x"


async def _screen_has(pilot: Any, view: TerminalView, text: str) -> None:
    for _ in range(100):
        await pilot.pause(0.05)
        if view.emulator is not None and text in "\n".join(view.emulator.screen.display):
            return
    raise AssertionError(view.emulator and view.emulator.screen.display)


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY 集成测试")
async def test_tui_terminal_panel(monkeypatch: Any, tmp_path: Path) -> None:
    """Alt+J 在对话框下方打开终端；聚焦时 Ctrl+C 归终端，定位键仍可离开；关掉再开程序还在。"""
    from test_tui import _make_app

    monkeypatch.setenv("SHELL", "/bin/sh")
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(TerminalPanel)
        assert not panel.display
        await pilot.press("alt+j")
        await pilot.pause(0.2)
        view = panel.view
        assert panel.display and view.has_focus
        assert panel.region.y >= app.query_one("#chat").region.bottom
        await pilot.press(*"echo hi-$((1+1))", "enter")
        await _screen_has(pilot, view, "hi-2")
        await pilot.press(*"sh -c 'echo go-$((3+3)); exec sleep 60'", "enter")
        await _screen_has(pilot, view, "go-6")
        await pilot.press("ctrl+c")
        await pilot.pause(0.5)
        await pilot.press(*"echo ok-$((2+2))", "enter")
        await _screen_has(pilot, view, "ok-4")
        assert app.is_running and not app.query_one(PromptInput).value
        await pilot.press("alt+j")
        assert not panel.display and app.query_one(PromptInput).has_focus
        await pilot.press("alt+j")
        await _screen_has(pilot, view, "ok-4")
        await pilot.press("alt+i")
        assert app.query_one(PromptInput).has_focus
        app.query_one(PromptInput).value = "/ssh local"
        await pilot.press("enter")
        await pilot.pause()
        assert view.has_focus and panel.ssh is None


def test_workspace_spec_uses_remote_shell(monkeypatch: Any, tmp_path: Path) -> None:
    from xsgent.remote import active
    from xsgent.remote.client import RemoteWorkspace
    from xsgent.remote.target import RemoteTarget

    assert workspace_spec(tmp_path).cwd == tmp_path
    workspace = RemoteWorkspace(RemoteTarget.parse("me@box:/srv/my app"))
    monkeypatch.setattr(active, "_active", workspace)
    spec = workspace_spec(Path("/srv/my app"))
    assert spec.argv[0] == "ssh" and "-t" in spec.argv and "-T" not in spec.argv
    assert "cd '/srv/my app'" in spec.argv[-1]


async def test_windows_conpty_backpressure_and_utf8_incremental_write() -> None:
    """Windows ConPTY 路径：高水位背压暂停读取、读完恢复，且跨块 UTF-8 写入不产生乱码。"""
    import codecs
    import queue
    import threading

    from xsgent.terminal import _HIGH_WATER

    written: list[str] = []
    done = threading.Event()

    class FakePty:
        exitstatus = 0

        def write(self, text: str) -> None:
            written.append(text)
            if "".join(written) == "中文ok":
                done.set()

    term = object.__new__(Terminal)
    term.spec = TerminalSpec(key="win", title="win", argv=("cmd.exe",))
    term.closed = False
    term.exit_code = None
    term._loop = asyncio.get_running_loop()
    term._readers = []
    term._history = bytearray()
    term._outgoing = bytearray()
    term._reading = False
    term._waiter = None
    term._win_pty = FakePty()
    term._win_thread = None
    term._win_can_read = threading.Event()
    term._win_can_read.set()
    term._win_decoder = codecs.getincrementaldecoder("utf-8")("replace")
    term._win_write_queue = queue.Queue(maxsize=16)
    term._win_write_thread = threading.Thread(
        target=term._win_write_loop, daemon=True
    )
    term._win_write_thread.start()
    term._master = -1

    reader = term.attach()
    # 超过高水位时暂停 ConPTY 读线程，读取消费后恢复
    term._push_output(b"x" * (_HIGH_WATER + 16))
    assert not term._win_can_read.is_set()
    chunk = await reader.read()
    assert chunk is not None and len(chunk) == _HIGH_WATER + 16
    assert term._win_can_read.is_set()

    # 将多字节 UTF-8 拆分在两次 write() 中，异步写线程应拼出完整字符而非 U+FFFD
    payload = "中文ok".encode()
    term.write(payload[:2])
    term.write(payload[2:])
    assert await asyncio.to_thread(done.wait, 2.0)
    assert "".join(written) == "中文ok"
    assert "�" not in "".join(written)
    from xsgent.terminal import _WIN_INPUT_MAX_BYTES

    term.write(b"x" * (_WIN_INPUT_MAX_BYTES + 1))
    notice = await asyncio.wait_for(reader.read(), timeout=2)
    assert notice is not None and "未发送本次输入" in notice.decode()
    assert "".join(written) == "中文ok"

    term._finish_windows()
    term._win_write_thread.join(timeout=2.0)
    assert term.closed and term._win_can_read.is_set()


async def test_windows_read_thread_respects_loop_backpressure() -> None:
    """真实读线程与假 ConPTY：事件循环未接纳上一块输出前不能堆积回调。"""
    import threading

    from xsgent.terminal import _HIGH_WATER

    class FakePty:
        exitstatus = 0

        def __init__(self) -> None:
            self.reads = 0

        def isalive(self) -> bool:
            return True

        def read(self, count: int) -> bytes:
            self.reads += 1
            return b"x" * count

    term = object.__new__(Terminal)
    term.spec = TerminalSpec(key="win-read", title="win-read", argv=("cmd.exe",))
    term.closed = False
    term.exit_code = None
    term._loop = asyncio.get_running_loop()
    term._readers = []
    term._history = bytearray()
    term._win_pty = FakePty()
    term._win_can_read = threading.Event()
    term._win_can_read.set()
    term._win_write_queue = None
    reader = term.attach()
    worker = threading.Thread(target=term._win_read_loop, daemon=True)
    worker.start()
    try:
        async with asyncio.timeout(3):
            while term._win_can_read.is_set():
                await asyncio.sleep(0.005)
        assert _HIGH_WATER < reader.pending <= _HIGH_WATER + 4096
        reads = term._win_pty.reads
        await asyncio.sleep(0.02)
        assert term._win_pty.reads == reads
    finally:
        term._finish_windows()
        await asyncio.to_thread(worker.join, 1)
    assert not worker.is_alive()
