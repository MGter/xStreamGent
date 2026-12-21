"""HTML / CSS 符号解析：tree-sitter 语法树（可选依赖 ``xsgent[web]``）。

HTML 的“符号”是有定位价值的元素：带 id 的元素、页面结构元素（header/nav/main/section/
article/aside/footer/form/dialog/template/table）、标题 h1–h6、自定义元素（标签名带 -）、
以及 <script> / <style> 块（<style> 里的 CSS 规则会作为子符号列出）。
CSS 的符号是规则集（按选择器命名）与 @media / @supports / @keyframes / @font-face 等 at 规则。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from xsgent.agent.symbols.model import ParseResult, Symbol, collapse

if TYPE_CHECKING:
    from tree_sitter import Node

STRUCTURAL_TAGS = frozenset(
    {
        "head",
        "body",
        "header",
        "nav",
        "main",
        "section",
        "article",
        "aside",
        "footer",
        "form",
        "dialog",
        "template",
        "table",
    }
)
HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
MAX_HEADING_CHARS = 60

# 解析 <style> 里的 CSS：由调用方注入（web 依赖齐全时才有）
CssParser = Callable[[bytes], "Node"]


def _text(node: Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="replace")


def _lines(node: Node, offset: int = 0) -> tuple[int, int]:
    end = node.end_point.row + 1
    if node.end_point.column == 0 and end > node.start_point.row + 1:
        end -= 1
    return node.start_point.row + 1 + offset, end + offset


# ---------------- CSS ----------------


def _css_symbols(node: Node, offset: int, has_error: list[bool]) -> list[Symbol]:
    symbols: list[Symbol] = []
    for child in node.named_children:
        kind = child.type
        if kind == "ERROR":
            has_error[0] = True
            continue
        start, end = _lines(child, offset)
        if kind == "rule_set":
            selectors_node = next((c for c in child.named_children if c.type == "selectors"), None)
            selectors = collapse(_text(selectors_node), 200)
            parts = tuple(
                collapse(_text(sel), 200)
                for sel in (selectors_node.named_children if selectors_node else [])
            )
            symbol = Symbol(name=selectors, kind="rule", start=start, end=end, aliases=parts)
            block = next((c for c in child.named_children if c.type == "block"), None)
            if block is not None:  # CSS 嵌套规则
                symbol.children = _css_symbols(block, offset, has_error)
            symbols.append(symbol)
        elif kind in ("media_statement", "supports_statement", "at_rule", "keyframes_statement"):
            block = next(
                (c for c in child.named_children if c.type in ("block", "keyframe_block_list")),
                None,
            )
            prelude_end = block.start_byte if block is not None else child.end_byte
            raw = child.text or b""
            prelude = (
                collapse(
                    raw[: prelude_end - child.start_byte].decode("utf-8", errors="replace"), 200
                )
                .rstrip("{ ")
                .strip()
            )
            aliases: tuple[str, ...] = ()
            if kind == "keyframes_statement":
                name_node = next(
                    (c for c in child.named_children if c.type == "keyframes_name"), None
                )
                aliases = (_text(name_node),) if name_node is not None else ()
            symbol = Symbol(name=prelude, kind="at-rule", start=start, end=end, aliases=aliases)
            if block is not None and kind != "keyframes_statement":
                symbol.children = _css_symbols(block, offset, has_error)
            symbols.append(symbol)
    return symbols


def parse_css_tree(root: Node, offset: int = 0) -> ParseResult:
    has_error = [root.has_error]
    symbols = _css_symbols(root, offset, has_error)
    return ParseResult(language="CSS", symbols=symbols, has_errors=has_error[0])


# ---------------- HTML ----------------


def _attributes(start_tag: Node | None) -> dict[str, str]:
    attrs: dict[str, str] = {}
    if start_tag is None:
        return attrs
    for attr in start_tag.named_children:
        if attr.type != "attribute":
            continue
        name_node = next((c for c in attr.named_children if c.type == "attribute_name"), None)
        value_node = next(
            (
                c
                for c in attr.named_children
                if c.type in ("quoted_attribute_value", "attribute_value")
            ),
            None,
        )
        value = _text(value_node).strip("\"'")
        if name_node is not None:
            attrs[_text(name_node).lower()] = value
    return attrs


def _inner_text(node: Node) -> str:
    parts: list[str] = []

    def visit(current: Node) -> None:
        for child in current.named_children:
            if child.type == "text":
                parts.append(_text(child))
            elif child.type == "element":
                visit(child)

    visit(node)
    return collapse(" ".join(parts), MAX_HEADING_CHARS)


class _HtmlWalker:
    def __init__(self, css_parser: CssParser | None) -> None:
        self.css_parser = css_parser
        self.has_errors = False
        self.counters: dict[str, int] = {}

    def _count(self, tag: str) -> int:
        self.counters[tag] = self.counters.get(tag, 0) + 1
        return self.counters[tag]

    def walk(self, node: Node) -> list[Symbol]:
        symbols: list[Symbol] = []
        for child in node.named_children:
            symbols.extend(self.visit(child))
        return symbols

    def visit(self, node: Node) -> list[Symbol]:
        kind = node.type
        if kind == "ERROR":
            self.has_errors = True
            return self.walk(node)
        if kind in ("script_element", "style_element"):
            return [self._raw_block(node)]
        if kind != "element":
            return []
        start_tag = next(
            (c for c in node.named_children if c.type in ("start_tag", "self_closing_tag")), None
        )
        tag_node = (
            next((c for c in start_tag.named_children if c.type == "tag_name"), None)
            if start_tag is not None
            else None
        )
        tag = _text(tag_node).lower()
        attrs = _attributes(start_tag)
        element_id = attrs.get("id", "")
        classes = attrs.get("class", "").split()
        notable = bool(element_id) or tag in STRUCTURAL_TAGS or tag in HEADINGS or "-" in tag
        children = self.walk(node)
        if not notable:
            return children  # 普通元素不单列，子符号上提一层
        name = tag + (f"#{element_id}" if element_id else "")
        if classes and not element_id:
            name += "." + ".".join(classes[:2])
        aliases: list[str] = [tag]
        if element_id:
            aliases += [f"#{element_id}", element_id]
        signature = ""
        if tag in HEADINGS:
            heading = _inner_text(node)
            signature = f" “{heading}”" if heading else ""
            if heading:
                aliases.append(heading)
        start, end = _lines(node)
        symbol = Symbol(
            name=name,
            kind="element",
            start=start,
            end=end,
            signature=signature,
            aliases=tuple(aliases),
        )
        symbol.children = children
        return [symbol]

    def _raw_block(self, node: Node) -> Symbol:
        start_tag = next((c for c in node.named_children if c.type == "start_tag"), None)
        attrs = _attributes(start_tag)
        tag = "script" if node.type == "script_element" else "style"
        index = self._count(tag)
        name = f"{tag}[{index}]"
        aliases = [tag]
        if attrs.get("src"):
            aliases.append(attrs["src"])
        if attrs.get("id"):
            aliases += [f"#{attrs['id']}", attrs["id"]]
        start, end = _lines(node)
        symbol = Symbol(
            name=name,
            kind=tag,
            start=start,
            end=end,
            signature=f" src={attrs['src']}" if attrs.get("src") else "",
            aliases=tuple(aliases),
        )
        if tag == "style" and self.css_parser is not None:
            raw = next((c for c in node.named_children if c.type == "raw_text"), None)
            if raw is not None and raw.text:
                css = parse_css_tree(self.css_parser(raw.text), offset=raw.start_point.row)
                # raw_text 从 <style> 同一行开始时，第一行的行号偏移已经包含在 offset 里
                symbol.children = css.symbols
        return symbol


def parse_html_tree(root: Node, css_parser: CssParser | None) -> ParseResult:
    walker = _HtmlWalker(css_parser)
    symbols = walker.walk(root)
    return ParseResult(
        language="HTML", symbols=symbols, has_errors=walker.has_errors or root.has_error
    )
