"""文件预览视图：参照 yazi 的做法，只为看得见的行付出代价。

旧做法是把整份 Rich ``Syntax`` / ``Markdown`` 塞进 ``Static``：Textual 在 UI 线程里
一次性高亮、排版整个文件（56 KB 的 .py 约 300 ms，期间界面卡住），窗口宽度一变还要重来。

这里的做法：

- **虚拟化**：``PreviewView`` 基于 Textual 的 Line API（``ScrollView.render_line``），
  只渲染视口里的行，打开和滚动的代价与文件大小基本无关。
- **按需、增量高亮**：Pygments 的 token 生成器在后台线程里只推进到“视口底部 + 余量”，
  没滚到的部分不做词法分析；高亮到达前先显示纯文本，不阻塞首屏。
- **可暂停**：切到别的文件时高亮线程退出；缓存里的文档再打开时从断点接着高亮。
- **缓存**：按 (路径, mtime, 大小) 缓存最近打开的文档及其已高亮的行，重复打开即时显示。
- Markdown 在后台线程排版成行，宽度变化时在后台重排，UI 线程只拷贝现成的行。
"""

from __future__ import annotations

import contextlib
import threading
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from rich.cells import cell_len
from rich.console import Console
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.geometry import Size
from textual.scroll_view import ScrollView
from textual.strip import Strip

if TYPE_CHECKING:
    from pygments.lexer import Lexer

_THEME = "monokai"  # 与原先 rich.syntax.Syntax 的默认主题一致
_CHUNK = 200  # 后台线程每次交付多少行
_LOOKAHEAD = 300  # 视口之外再预先高亮多少行（滚动时不露出未上色的行）
_WARM_LINES = 120  # 打开前先高亮的行数，足够填满第一屏
_CACHE_SIZE = 8  # 缓存最近打开的文档数量
_TAB = 4
_GUTTER_STYLE = Style(dim=True)

# 只用来把 Text / Markdown 转成 Segment；宽度按需覆盖，与真实终端无关
_console = Console(width=200, color_system="truecolor", force_terminal=True, legacy_windows=False)


def _lexer_for(path: Path | None, kind: str) -> Lexer | None:
    """按文件名挑 Pygments 词法分析器；认不出来就返回 None（纯文本，不高亮）。"""
    from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
    from pygments.util import ClassNotFound

    options = {"stripnl": False, "ensurenl": False, "tabsize": _TAB}
    try:
        if kind == "diff":
            return get_lexer_by_name("diff", **options)
        if path is not None:
            return get_lexer_for_filename(path.name, **options)
    except ClassNotFound:
        pass
    return None


class _Highlighter:
    """包装一个 Pygments token 生成器：可以只推进到第 N 行，之后接着推进。"""

    def __init__(self, text: str, lexer: Lexer) -> None:
        from rich.syntax import PygmentsSyntaxTheme

        self._theme = PygmentsSyntaxTheme(_THEME)
        self._tokens: Iterator[tuple[object, str]] | None = iter(lexer.get_tokens(text))
        self._styles: dict[object, Style] = {}
        self._line = Text()

    def take(self, count: int) -> list[Text]:
        """再产出最多 count 行高亮好的 Text；生成器耗尽后返回剩余部分。"""
        lines: list[Text] = []
        tokens = self._tokens
        if tokens is None:
            return lines
        for token_type, value in tokens:
            style = self._styles.get(token_type)
            if style is None:
                style = self._styles[token_type] = self._theme.get_style_for_token(
                    token_type  # type: ignore[arg-type]
                )
            while True:
                head, newline, value = value.partition("\n")
                if head:
                    self._line.append(head, style)
                if not newline:
                    break
                lines.append(self._line)
                self._line = Text()
            if len(lines) >= count:
                return lines
        self._tokens = None
        if self._line:
            lines.append(self._line)
        return lines


@dataclass(eq=False)
class PreviewDocument:
    """一份可以预览的内容：纯文本行 + 逐步补上的高亮行。"""

    kind: str  # code / diff / markdown / message
    lines: list[str]
    width: int  # 最长一行的显示宽度
    line_numbers: bool = False
    source: str = ""  # Markdown 原文（按宽度重排时使用）
    truncated: bool = False  # 内容超过读取上限被截断
    styled: list[Text] = field(default_factory=list)
    highlighter: _Highlighter | None = None
    # 后台线程与 UI 线程之间的协调（以下字段受 lock 保护）
    lock: threading.Condition = field(default_factory=threading.Condition)
    target: int = 0  # 希望至少高亮到第几行
    running: bool = False  # 是否有后台线程在为它工作
    closed: bool = False  # 被挤出缓存后不再高亮

    @property
    def done(self) -> bool:
        return self.highlighter is None

    def plain_text(self) -> str:
        return "\n".join(self.lines)


def message_document(message: str) -> PreviewDocument:
    lines = message.splitlines() or [""]
    return PreviewDocument("message", lines, max(map(cell_len, lines)))


def build_document(content: str, path: Path | None, *, kind: str) -> PreviewDocument:
    """在后台线程里调用：切行、量宽度、准备词法分析器（不做高亮本身）。"""
    lines = content.expandtabs(_TAB).split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    width = max(map(cell_len, lines), default=0)
    if kind == "markdown":  # 排版好之前先按纯文本显示原文
        return PreviewDocument("markdown", lines, width, source=content)
    doc = PreviewDocument(kind, lines, width, line_numbers=kind == "code")
    lexer = _lexer_for(path, kind)
    if lexer is not None and lines:
        doc.highlighter = _Highlighter("\n".join(lines) + "\n", lexer)
    return doc


def warm(doc: PreviewDocument, lines: int = _WARM_LINES) -> None:
    """在文档交给视图之前（后台线程里）先高亮第一屏，打开时不会先闪一下纯文本。"""
    highlighter = doc.highlighter
    if highlighter is None or doc.styled:
        return
    want = min(lines, len(doc.lines))
    doc.styled = highlighter.take(want)
    if len(doc.styled) < want or len(doc.styled) >= len(doc.lines):
        doc.highlighter = None


def render_markdown(source: str, width: int) -> list[Strip]:
    """把 Markdown 排版成固定宽度的行（后台线程调用）。"""
    from rich.markdown import Markdown

    options = _console.options.update(width=width, max_width=width)
    rendered = _console.render_lines(Markdown(source), options, pad=False)
    return [Strip(Segment.simplify(line)) for line in rendered]


class DocumentCache:
    """按 (路径, mtime, 大小) 缓存最近的文档：重复打开时连同已高亮的行一起复用。"""

    def __init__(self, size: int = _CACHE_SIZE) -> None:
        self._size = size
        self._items: OrderedDict[tuple[Path, int, int], PreviewDocument] = OrderedDict()

    def get(self, key: tuple[Path, int, int]) -> PreviewDocument | None:
        doc = self._items.get(key)
        if doc is not None:
            self._items.move_to_end(key)
        return doc

    def put(self, key: tuple[Path, int, int], doc: PreviewDocument) -> None:
        self._items[key] = doc
        self._items.move_to_end(key)
        while len(self._items) > self._size:
            _, old = self._items.popitem(last=False)
            with old.lock:
                old.closed = True
                old.lock.notify_all()


class PreviewView(ScrollView, can_focus=True):
    """虚拟化的只读预览：只渲染视口内的行，高亮在后台按需推进。"""

    DEFAULT_CSS = """
    PreviewView { background: transparent; }
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.document = message_document("")
        self._strips: dict[int, Strip] = {}  # 行号 → 已拼好的 Strip（含行号栏）
        self._markdown: list[Strip] = []  # Markdown 排版结果；空表示还没排好
        self._markdown_width = 0
        self._markdown_token = 0

    # ---- 对外接口 -------------------------------------------------------------

    @property
    def kind(self) -> str:
        return self.document.kind

    def plain_text(self) -> str:
        if self._markdown:
            return "\n".join(strip.text.rstrip() for strip in self._markdown)
        return self.document.plain_text()

    def show_message(self, message: str) -> None:
        self.show(message_document(message))

    def show(self, doc: PreviewDocument) -> None:
        old = self.document
        self.document = doc
        if old is not doc:
            # 只是暂停：线程发现文档已切走就退出，缓存里的文档再打开时接着高亮
            with old.lock:
                old.target = 0
                old.lock.notify_all()
        self._strips.clear()
        self._markdown = []
        self._markdown_width = 0
        self._markdown_token += 1
        self.scroll_to(0, 0, animate=False, immediate=True)
        self._update_virtual_size()
        if doc.kind == "markdown":
            self._layout_markdown()
        else:
            self._request(self.size.height)
        self.refresh()

    # ---- Line API ------------------------------------------------------------

    def render_line(self, y: int) -> Strip:
        scroll_x, scroll_y = self.scroll_offset
        index = scroll_y + y
        width = self.size.width
        base = self.rich_style
        if self._markdown:
            if index >= len(self._markdown):
                return Strip.blank(width, base)
            return self._markdown[index].crop_extend(scroll_x, scroll_x + width, base)
        doc = self.document
        if index >= len(doc.lines):
            return Strip.blank(width, base)
        if y == 0:  # 每帧一次：确保视口下方的行已在高亮队列里
            self._request(scroll_y + self.size.height)
        strip = self._strips.get(index)
        if strip is None:
            strip = self._build_strip(index)
            if doc.highlighter is None or index < len(doc.styled):
                self._strips[index] = strip  # 纯文本占位不缓存，高亮到了再重建
        return strip.crop_extend(scroll_x, scroll_x + width, base)

    def _gutter_width(self) -> int:
        doc = self.document
        return len(str(len(doc.lines))) + 1 if doc.line_numbers else 0

    def _build_strip(self, index: int) -> Strip:
        doc = self.document
        segments: list[Segment] = []
        if doc.line_numbers:
            digits = self._gutter_width() - 1
            segments.append(Segment(f"{index + 1:>{digits}} ", _GUTTER_STYLE))
        if index < len(doc.styled):
            segments.extend(doc.styled[index].render(_console, end=""))
        else:
            segments.append(Segment(doc.lines[index]))
        return Strip(segments)

    def _update_virtual_size(self) -> None:
        doc = self.document
        self.virtual_size = Size(doc.width + self._gutter_width(), len(doc.lines))

    # ---- 后台高亮 ------------------------------------------------------------

    def _request(self, bottom: int) -> None:
        """要求后台至少高亮到 bottom + 余量；没有线程在工作就启动一个。"""
        doc = self.document
        if doc.done:
            return
        target = min(len(doc.lines), bottom + _LOOKAHEAD)
        with doc.lock:
            if doc.closed or target <= doc.target:
                return
            doc.target = target
            doc.lock.notify_all()
            if not doc.running:
                doc.running = True
                threading.Thread(
                    target=self._highlight_loop, args=(doc,), name="preview-highlight", daemon=True
                ).start()

    def _highlight_loop(self, doc: PreviewDocument) -> None:
        try:
            self._highlight_chunks(doc)
        finally:
            with doc.lock:
                doc.running = False

    def _highlight_chunks(self, doc: PreviewDocument) -> None:
        highlighter = doc.highlighter
        assert highlighter is not None
        while True:
            with doc.lock:
                while not doc.closed and len(doc.styled) >= doc.target:
                    if self.document is not doc:
                        # 已切走：在锁内清掉 running，重新打开时 _request 会再起线程
                        doc.running = False
                        return
                    doc.lock.wait(timeout=1.0)
                if doc.closed:
                    return
                want = min(_CHUNK, doc.target - len(doc.styled))
            lines = highlighter.take(want)
            with doc.lock:
                start = len(doc.styled)
                doc.styled.extend(lines)
                finished = len(lines) < want or len(doc.styled) >= len(doc.lines)
                if finished:
                    doc.highlighter = None
            try:
                self.app.call_from_thread(self._highlighted, doc, start, start + len(lines))
            except RuntimeError:
                return  # 应用已退出
            if finished:
                return

    def _highlighted(self, doc: PreviewDocument, start: int, end: int) -> None:
        if doc is not self.document:
            return
        for index in range(start, end):
            self._strips.pop(index, None)
        top = self.scroll_offset.y
        if end > top and start < top + self.size.height:
            self.refresh()

    # ---- Markdown -----------------------------------------------------------

    def on_resize(self) -> None:
        if self.document.kind == "markdown":
            self._layout_markdown()
        else:
            self._request(self.scroll_offset.y + self.size.height)

    def _layout_markdown(self) -> None:
        width = max(self.scrollable_content_region.width or self.size.width, 20)
        if width == self._markdown_width:
            return
        self._markdown_width = width
        self._markdown_token += 1
        token, source = self._markdown_token, self.document.source

        def work() -> None:
            strips = render_markdown(source, width)
            with contextlib.suppress(RuntimeError):  # 应用已退出
                self.app.call_from_thread(self._markdown_ready, token, strips)

        threading.Thread(target=work, name="preview-markdown", daemon=True).start()

    def _markdown_ready(self, token: int, strips: list[Strip]) -> None:
        if token != self._markdown_token:
            return
        self._markdown = strips
        self._strips.clear()
        self.virtual_size = Size(self._markdown_width, len(strips))
        self.refresh()
