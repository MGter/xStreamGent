"""TUI 终端面板：对话框下方的交互终端（本机 shell 或 SSH），用 pyte 解释转义序列。

面板聚焦时，除定位面板的键（默认 Alt+字母）外都交给终端里的程序（包括 Ctrl+C、Esc）；
按 Alt+I 等定位键即可离开。终端由 ``TerminalPool`` 按目标复用，关掉面板不影响正在跑的程序。
"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Any

import pyte
from pyte.screens import Char, Margins
from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.strip import Strip
from textual.widget import Widget

from xsgent.logs import get_logger
from xsgent.terminal import (
    Terminal,
    TerminalError,
    TerminalPool,
    TerminalReader,
    TerminalSpec,
    workspace_spec,
)

_log = get_logger(__name__)

_HISTORY_LINES = 5000
_FEED_CHUNK = 16 * 1024  # 每解析这么多就让出一次事件循环，大量输出时界面仍可操作
_REFRESH_SECONDS = 1 / 30
_APP_CURSOR = 1 << 5  # DECCKM：全屏程序要求方向键用 ESC O 前缀
_BRACKETED_PASTE = 2004 << 5
_ALT_SCREEN_MODES = {47, 1047, 1049}
# pyte 不认识的序列会显示成乱码或抛异常，先去掉：
# DCS/APC/PM 字符串、带 > < = 前缀的 CSI、CSI ? … m
_UNSUPPORTED = re.compile(
    r"\x1b[P_^][^\x1b]*\x1b\\|\x1b\[[><=][0-9;:]*[ -/]*[@-~]|\x1b\[\?[0-9;:]*m"
)
# 段尾可能被截断的转义序列：留到下一段再解析
_PARTIAL = re.compile(r"\x1b(?:[P_^][^\x1b]*\x1b?|\[[0-9;:<=>?]*[ -/]*)?$")

_KEYS = {
    "enter": "\r",
    "tab": "\t",
    "shift+tab": "\x1b[Z",
    "backspace": "\x7f",
    "ctrl+backspace": "\x17",
    "escape": "\x1b",
    "delete": "\x1b[3~",
    "insert": "\x1b[2~",
    "pageup": "\x1b[5~",
    "pagedown": "\x1b[6~",
    "ctrl+@": "\x00",
    "ctrl+space": "\x00",
    "ctrl+backslash": "\x1c",
    "ctrl+right_square_bracket": "\x1d",
    "ctrl+circumflex_accent": "\x1e",
    "ctrl+underscore": "\x1f",
    "ctrl+slash": "\x1f",
}
_CURSOR_KEYS = {"up": "A", "down": "B", "right": "C", "left": "D", "home": "H", "end": "F"}
_MODIFIER_CODES = {"shift": 1, "alt": 2, "ctrl": 4}
_COLOR_NAMES = {
    "brown": "yellow",
    "brightbrown": "bright_yellow",
    "bfightmagenta": "bright_magenta",
}


def encode_key(event: events.Key, *, app_cursor: bool = False) -> str | None:
    """把 Textual 按键翻译成终端输入；不认识的返回 None。"""
    key = event.key
    if key in _KEYS:
        return _KEYS[key]
    *modifiers, base = key.split("+")
    if base in _CURSOR_KEYS:
        final = _CURSOR_KEYS[base]
        code = 1 + sum(_MODIFIER_CODES.get(name, 0) for name in modifiers)
        if code > 1:
            return f"\x1b[1;{code}{final}"
        return f"\x1b{'O' if app_cursor else '['}{final}"
    if modifiers == ["ctrl"] and len(base) == 1 and base.isalpha():
        return chr(ord(base.lower()) & 0x1F)
    if modifiers == ["alt"] and len(base) == 1:
        return f"\x1b{base}"
    if event.character is not None and event.is_printable:
        return event.character
    return None


class _Screen(pyte.Screen):
    """补上 pyte 缺的三件事：回滚历史、备用屏幕（vim/less 退出后还原）、缩放时保留底部。"""

    def __init__(self, columns: int, lines: int) -> None:
        self.history: deque[Any] = deque(maxlen=_HISTORY_LINES)
        self.replies: list[str] = []
        self._saved: tuple[dict[int, Any], int, int] | None = None
        super().__init__(columns, lines)

    @property
    def alternate(self) -> bool:
        return self._saved is not None

    def write_process_input(self, data: str) -> None:
        self.replies.append(data)  # 光标位置、设备属性等查询的应答

    def index(self) -> None:
        top, bottom = self.margins or Margins(0, self.lines - 1)
        if self.cursor.y == bottom and top == 0 and not self.alternate:
            self.history.append(self.buffer[0])
        super().index()

    def set_mode(self, *modes: int, **kwargs: Any) -> None:
        if kwargs.get("private") and _ALT_SCREEN_MODES & set(modes) and self._saved is None:
            self._saved = (dict(self.buffer), self.cursor.x, self.cursor.y)
            self.buffer.clear()
            self.dirty.update(range(self.lines))
        super().set_mode(*modes, **kwargs)

    def reset_mode(self, *modes: int, **kwargs: Any) -> None:
        if kwargs.get("private") and _ALT_SCREEN_MODES & set(modes) and self._saved is not None:
            saved, x, y = self._saved
            self._saved = None
            self.buffer.clear()
            self.buffer.update(saved)
            self.margins = None
            self.cursor.x, self.cursor.y = min(x, self.columns - 1), min(y, self.lines - 1)
            self.dirty.update(range(self.lines))
        super().reset_mode(*modes, **kwargs)

    def resize(self, lines: int | None = None, columns: int | None = None) -> None:
        lines, columns = lines or self.lines, columns or self.columns
        drop = max(0, self.cursor.y - lines + 1)  # 只丢光标放不下的那几行，不丢提示符
        if drop:
            if not self.alternate:
                self.history.extend(self.buffer[y] for y in range(drop))
            kept = {y - drop: self.buffer[y] for y in range(drop, self.lines) if y in self.buffer}
            self.buffer.clear()
            self.buffer.update(kept)
            self.cursor.y -= drop
        for y in [y for y in self.buffer if y >= lines]:
            del self.buffer[y]
        self.lines, self.columns = lines, columns
        self.cursor.x = min(self.cursor.x, columns - 1)
        self.margins = None
        self.tabstops = set(range(8, columns, 8))
        self.dirty.update(range(lines))


class TerminalEmulator:
    """字节流 → 屏幕内容；与界面无关，便于单独测试。"""

    def __init__(self, columns: int, lines: int) -> None:
        import codecs

        self.screen = _Screen(columns, lines)
        self._stream = pyte.Stream(self.screen)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._tail = ""

    def feed(self, data: bytes) -> str:
        """解析一段输出，返回需要写回终端的应答。"""
        text = self._tail + self._decoder.decode(data)
        partial = _PARTIAL.search(text)
        self._tail = ""
        if partial is not None and len(partial.group()) < 4096:
            text, self._tail = text[: partial.start()], partial.group()
        try:
            self._stream.feed(_UNSUPPORTED.sub("", text))
        except Exception:  # pyte 对少数序列会抛异常：丢掉这一段，换新解析器继续
            _log.exception("终端输出解析失败")
            self._stream = pyte.Stream(self.screen)
        replies = "".join(self.screen.replies)
        self.screen.replies.clear()
        return replies


@lru_cache(maxsize=4096)
def _style(
    fg: str, bg: str, bold: bool, italic: bool, underline: bool, strike: bool, reverse: bool
) -> Style:
    return Style(
        color=_color(fg),
        bgcolor=_color(bg),
        bold=bold,
        italic=italic,
        underline=underline,
        strike=strike,
        reverse=reverse,
    )


def _color(name: str) -> str | None:
    if name == "default":
        return None
    if name in _COLOR_NAMES:
        return _COLOR_NAMES[name]
    if name.startswith("bright"):
        return f"bright_{name.removeprefix('bright')}"
    return f"#{name}" if re.fullmatch(r"[0-9a-fA-F]{6}", name) else name


class TerminalView(Widget, can_focus=True):
    """终端画面：按行渲染；滚轮翻看历史，输入任何内容回到底部。"""

    DEFAULT_CSS = "TerminalView { width: 1fr; height: 1fr; padding: 0 1; }"

    def __init__(self, panel: TerminalPanel) -> None:
        super().__init__(id="terminal-view")
        self._panel = panel
        self.emulator: TerminalEmulator | None = None
        self.offset_lines = 0  # 往回翻了多少行；0 表示跟随最新输出

    def render_line(self, y: int) -> Strip:
        width = self.content_size.width
        if self.emulator is None:
            return Strip.blank(width)
        screen = self.emulator.screen
        self.offset_lines = min(self.offset_lines, len(screen.history))
        index = y - self.offset_lines
        if index >= screen.lines:
            return Strip.blank(width)
        row = screen.history[index] if index < 0 else screen.buffer[index]
        cursor_x = (
            screen.cursor.x
            if index == screen.cursor.y and self.has_focus and not screen.cursor.hidden
            else -1
        )
        segments: list[Segment] = []
        text, current = "", None
        for x in range(min(screen.columns, width)):
            char: Char = row[x]
            style = _style(
                char.fg,
                char.bg,
                char.bold,
                char.italics,
                char.underscore,
                char.strikethrough,
                char.reverse != (x == min(cursor_x, screen.columns - 1)),
            )
            if style is not current:
                if text and current is not None:
                    segments.append(Segment(text, current))
                text, current = "", style
            text += char.data  # 宽字符的占位格 data 为空串
        if text and current is not None:
            segments.append(Segment(text, current))
        return Strip(segments).adjust_cell_length(width)

    def on_key(self, event: events.Key) -> None:
        app_cursor = self.emulator is not None and _APP_CURSOR in self.emulator.screen.mode
        data = encode_key(event, app_cursor=app_cursor)
        if data is None:
            return
        event.stop()
        event.prevent_default()
        self._panel.send(data)

    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        event.prevent_default()
        text = event.text.replace("\r\n", "\r").replace("\n", "\r")
        if self.emulator is not None and _BRACKETED_PASTE in self.emulator.screen.mode:
            text = f"\x1b[200~{text.replace(chr(27), '')}\x1b[201~"
        self._panel.send(text)

    def _scroll_by(self, lines: int) -> None:
        if self.emulator is None:
            return
        limit = len(self.emulator.screen.history)
        self.offset_lines = max(0, min(self.offset_lines + lines, limit))
        self.refresh()

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        event.stop()
        self._scroll_by(3)

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        event.stop()
        self._scroll_by(-3)

    def on_focus(self) -> None:
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()

    def on_resize(self) -> None:
        self._panel.sync()


class TerminalPanel(Vertical):
    """对话框下方的终端面板；第一次显示时才真正启动终端。"""

    DEFAULT_CSS = """
    TerminalPanel { display: none; height: 40%; min-height: 6; border: round $panel;
        border-title-color: $text-muted; border-subtitle-color: $text-muted; }
    TerminalPanel:focus-within { border: round $primary; }
    """

    def __init__(self, root: Path) -> None:
        super().__init__(id="terminal")
        self.root = root
        self.ssh: TerminalSpec | None = None  # /ssh 指定的主机；None 表示跟随当前工作区
        self.pool = TerminalPool()
        self.view = TerminalView(self)
        self._session: Terminal | None = None
        self._output: TerminalReader | None = None
        self._pump_task: asyncio.Task[None] | None = None

    def compose(self) -> ComposeResult:
        yield self.view

    def _spec(self) -> TerminalSpec:
        return self.ssh or workspace_spec(self.root)

    def show_target(self, root: Path, ssh: TerminalSpec | None = None) -> None:
        """切到另一个工作区或 SSH 主机；原来的终端留在后台继续跑。"""
        self.root, self.ssh = root, ssh
        self.sync()

    def sync(self) -> None:
        """面板可见时保证终端在跑，且尺寸、目标与面板一致。"""
        width, height = self.view.content_size
        if not self.display or width < 2 or height < 1:
            return
        spec = self._spec()
        if self._session is not None and self._session.spec.key == spec.key:
            emulator = self.view.emulator
            if emulator is not None and (emulator.screen.columns, emulator.screen.lines) != (
                width,
                height,
            ):
                emulator.screen.resize(height, width)
                self._session.resize(width, height)
                self.view.refresh()
            return
        self._open(spec, width, height)

    def _open(self, spec: TerminalSpec, width: int, height: int) -> None:
        self._detach()
        try:
            terminal = self.pool.get(spec, columns=width, lines=height)
        except TerminalError as exc:
            self.notify(str(exc), severity="error")
            return
        terminal.resize(width, height)
        self._session = terminal
        self.view.emulator = TerminalEmulator(width, height)
        self.view.offset_lines = 0
        self._output = terminal.attach()
        self.border_title = spec.title.replace("[", r"\[")
        self.border_subtitle = r"滚轮翻历史 · Alt+I 回到对话 · /ssh 账号@主机"
        self._pump_task = asyncio.create_task(
            self._pump(terminal, self._output, self.view.emulator), name="xsgent-terminal-view"
        )

    async def _pump(
        self, terminal: Terminal, reader: TerminalReader, emulator: TerminalEmulator
    ) -> None:
        loop = asyncio.get_running_loop()
        while True:
            replaying = reader.replaying
            data = await reader.read()
            if data is None:
                break
            drawn = loop.time()
            for start in range(0, len(data), _FEED_CHUNK):
                reply = emulator.feed(data[start : start + _FEED_CHUNK])
                if reply and not replaying:
                    terminal.write(reply.encode())
                if loop.time() - drawn >= _REFRESH_SECONDS:
                    self.view.refresh()
                    drawn = loop.time()
                await asyncio.sleep(0)
            self.view.refresh()
        emulator.feed(f"\r\n[已结束，退出码 {terminal.exit_code}；按 Enter 重新打开]\r\n".encode())
        self.view.refresh()

    def send(self, data: str) -> None:
        if self._session is None:
            return
        if self._session.closed:
            if data == "\r":  # 重新打开；跑完的 /ssh 会话同样按原目标重连
                self._session = None
                self.sync()
            return
        if self.view.offset_lines:
            self.view.offset_lines = 0
            self.view.refresh()
        self._session.write(data.encode())

    def _detach(self) -> None:
        if self._pump_task is not None:
            self._pump_task.cancel()
            self._pump_task = None
        if self._output is not None:
            self._output.close()
            self._output = None
        self._session = None

    async def aclose(self) -> None:
        self._detach()
        await self.pool.aclose()
