"""虚拟化文件预览：只高亮看得见的部分、缓存复用、Markdown 后台排版。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from textual.app import App, ComposeResult

from xsgent.tui.preview import (
    DocumentCache,
    PreviewView,
    build_document,
    message_document,
    warm,
)

_LINES = 20_000


class _PreviewApp(App[None]):
    def compose(self) -> ComposeResult:
        yield PreviewView(id="preview")


def _big_source() -> str:
    return "".join(f"value_{i} = {i}  # comment\n" for i in range(_LINES))


async def _until(predicate, timeout: float = 5.0) -> None:  # type: ignore[no-untyped-def]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "等待超时"
        await asyncio.sleep(0.01)


def test_build_document_defers_highlighting() -> None:
    doc = build_document(_big_source(), Path("big.py"), kind="code")
    assert len(doc.lines) == _LINES and doc.highlighter is not None
    assert doc.styled == []  # 构建时不做任何高亮
    warm(doc)
    assert 0 < len(doc.styled) < _LINES  # 只预热第一屏
    assert doc.styled[0].plain == doc.lines[0]
    assert len(doc.styled[0].spans) > 0  # 确实上了色


def test_unknown_extension_is_plain_text() -> None:
    doc = build_document("a\tb\n", Path("notes.unknown-ext"), kind="code")
    assert doc.highlighter is None and doc.done
    assert doc.lines == ["a   b"]  # tab 展开成空格，宽度计算才准确


def test_cache_evicts_least_recent() -> None:
    cache = DocumentCache(size=2)
    docs = [message_document(str(i)) for i in range(3)]
    keys = [(Path(f"/f{i}"), 0, 0) for i in range(3)]
    cache.put(keys[0], docs[0])
    cache.put(keys[1], docs[1])
    assert cache.get(keys[0]) is docs[0]  # 访问后变成最近使用
    cache.put(keys[2], docs[2])
    assert cache.get(keys[1]) is None and docs[1].closed
    assert cache.get(keys[0]) is docs[0] and cache.get(keys[2]) is docs[2]


async def test_highlights_only_near_viewport() -> None:
    app = _PreviewApp()
    async with app.run_test(size=(80, 24)) as pilot:
        view = app.query_one(PreviewView)
        doc = build_document(_big_source(), Path("big.py"), kind="code")
        view.show(doc)
        await pilot.pause()
        await _until(lambda: len(doc.styled) >= 24)
        await asyncio.sleep(0.2)
        assert len(doc.styled) < 2_000  # 没滚到的部分不做词法分析
        assert view.virtual_size.height == _LINES

        view.scroll_to(y=15_000, animate=False, immediate=True)
        await pilot.pause()
        await _until(lambda: len(doc.styled) > 15_024)
        assert not doc.done or len(doc.styled) == _LINES
        assert "value_15000" in view.render_line(0).text


async def test_switching_documents_pauses_and_resumes() -> None:
    app = _PreviewApp()
    async with app.run_test(size=(80, 24)) as pilot:
        view = app.query_one(PreviewView)
        first = build_document(_big_source(), Path("a.py"), kind="code")
        view.show(first)
        await _until(lambda: len(first.styled) > 0)
        view.show(message_document("其他"))
        await _until(lambda: not first.running)
        assert view.plain_text() == "其他"

        view.show(first)  # 从缓存重新打开：接着高亮，之前的结果保留
        await pilot.pause()  # 等虚拟高度生效，否则滚动范围还是上一个文档的
        view.scroll_to(y=5_000, animate=False, immediate=True)
        await pilot.pause()
        await _until(lambda: len(first.styled) > 5_024)


async def test_markdown_lays_out_in_background() -> None:
    app = _PreviewApp()
    async with app.run_test(size=(60, 20)) as pilot:
        view = app.query_one(PreviewView)
        view.show(build_document("# 标题\n\n正文 **加粗**\n", Path("a.md"), kind="markdown"))
        assert "# 标题" in view.plain_text()  # 排版前先显示原文
        await _until(lambda: "#" not in view.plain_text())
        await pilot.pause()
        assert "标题" in view.plain_text() and "加粗" in view.plain_text()
