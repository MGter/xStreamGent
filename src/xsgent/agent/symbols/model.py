"""符号表的统一数据结构与名字匹配规则（与具体语言无关）。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

# C++ 的 :: 与 Python 的 . 都当作限定名分隔符
_QUALIFIER = re.compile(r"::|\.")
MAX_SIGNATURE_CHARS = 120


def collapse(text: str, limit: int = MAX_SIGNATURE_CHARS) -> str:
    """把多行文本压成一行并截断（签名、选择器展示用）。"""
    flat = " ".join(text.split())
    if len(flat) > limit:
        flat = flat[: limit - 1] + "…"
    # 保留开头的一个空格：签名常以空格开头（例如 " override"、HTML 标题文字）
    return f" {flat}" if flat and text[:1].isspace() else flat


@dataclass
class Symbol:
    """文件里的一个符号：函数、类、方法、命名空间、HTML 元素、CSS 规则……

    行号 1 起、闭区间。``qualname`` 是带外层作用域的全名（C++ 用 ``::``，Python 用 ``.``）；
    HTML / CSS 没有作用域，``qualname`` 等于 ``name``，靠 ``aliases`` 提供别名匹配。
    """

    name: str
    kind: str
    start: int
    end: int
    qualname: str = ""
    signature: str = ""  # 名字之后的一行签名，例如 "(int x) const"
    decl: bool = False  # True 表示只是声明（函数原型、类内方法声明）
    secondary: bool = False  # 附属块（Rust 的 impl）：同档匹配时排在正式定义之后
    aliases: tuple[str, ...] = ()
    children: list[Symbol] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.qualname:
            self.qualname = self.name

    def walk(self, depth: int = 0) -> Iterator[tuple[Symbol, int]]:
        yield self, depth
        for child in self.children:
            yield from child.walk(depth + 1)

    def label(self) -> str:
        return f"{self.kind} {self.qualname}{self.signature}"


@dataclass
class ParseResult:
    """一个文件的解析结果。"""

    language: str
    symbols: list[Symbol]
    has_errors: bool = False  # 解析器报告语法错误（结果可能不完整）

    def walk(self) -> Iterator[tuple[Symbol, int]]:
        for symbol in self.symbols:
            yield from symbol.walk()


def _components(name: str) -> list[str]:
    return [part for part in _QUALIFIER.split(name.strip()) if part]


def match_tier(symbol: Symbol, query: str) -> int | None:
    """符号与查询的匹配程度：0 全名相等，1 短名或别名相等，2 限定名后缀相等；不匹配返回 None。"""
    query = query.strip()
    if not query:
        return None
    if symbol.qualname == query:
        return 0
    if symbol.name == query or query in symbol.aliases:
        return 1
    wanted = _components(query)
    have = _components(symbol.qualname)
    if wanted and len(have) >= len(wanted) and have[-len(wanted) :] == wanted:
        return 2
    return None


def find_matches(result: ParseResult, query: str, line: int | None = None) -> list[Symbol]:
    """按匹配程度挑出最好的一档；同档里定义优先于声明；给了 line 时取包含该行的那个。"""
    tiers: dict[int, list[Symbol]] = {}
    for symbol, _depth in result.walk():
        tier = match_tier(symbol, query)
        if tier is not None:
            tiers.setdefault(tier, []).append(symbol)
    if not tiers:
        return []
    best = tiers[min(tiers)]
    if line is not None:
        containing = [s for s in best if s.start <= line <= s.end]
        if containing:
            # 嵌套时取范围最小的那个
            return [min(containing, key=lambda s: s.end - s.start)]
        return []
    primary = [s for s in best if not s.decl and not s.secondary]
    definitions = [s for s in best if not s.decl]
    return primary or definitions or best
