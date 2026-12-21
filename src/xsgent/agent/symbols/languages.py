"""语言后端注册表：按文件后缀选择解析器，可选依赖按需加载。

- Python 用标准库 ast，始终可用。
- C/C++ 需要可选依赖组 ``cpp``（tree-sitter + tree-sitter-c + tree-sitter-cpp），
  HTML/CSS 需要 ``web``（tree-sitter + tree-sitter-html + tree-sitter-css）。
  没装时不报 ImportError，而是给出可操作的安装提示；装上后无需改配置，下次调用即生效。
- 检查是否安装只用 ``importlib.util.find_spec``，不真正导入；真正的导入与 Parser
  创建发生在第一次解析该语言文件时，并缓存。
"""

from __future__ import annotations

import importlib
import importlib.util
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from xsgent.agent.symbols.cpp_lang import parse_tree as parse_cpp_tree
from xsgent.agent.symbols.model import ParseResult
from xsgent.agent.symbols.python_lang import PythonSyntaxError, parse_python
from xsgent.agent.symbols.web_lang import parse_css_tree, parse_html_tree

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

MAX_PARSE_BYTES = 5 * 1024 * 1024  # 超过 5 MiB 的文件不解析
_CACHE_SIZE = 256


class SymbolError(Exception):
    """无法给出符号信息：不支持的文件类型、缺少可选依赖、语法错误等。"""


@dataclass(frozen=True)
class Language:
    """一种语言（或一组共用同一依赖的语言）的后端描述。"""

    key: str  # 内部标识：python / c / cpp / html / css
    label: str  # 给人看的名字
    extensions: tuple[str, ...]
    extra: str | None  # 需要的可选依赖组；None 表示内置
    modules: tuple[str, ...]  # 需要能导入的模块

    def available(self) -> bool:
        return all(importlib.util.find_spec(name) is not None for name in self.modules)

    def install_hint(self) -> str:
        if self.extra is None:
            return ""
        return (
            f"安装：pip install 'xsgent[{self.extra}]'，"
            f"或 uv tool install 'xsgent[{self.extra}]'；"
            f"在源码仓库里开发：uv sync --extra {self.extra}"
        )


LANGUAGES: tuple[Language, ...] = (
    Language("python", "Python", (".py", ".pyi"), None, ()),
    Language("c", "C", (".c",), "cpp", ("tree_sitter", "tree_sitter_c")),
    Language(
        "cpp",
        "C++",
        (
            ".h",
            ".cc",
            ".cpp",
            ".cxx",
            ".c++",
            ".hpp",
            ".hh",
            ".hxx",
            ".h++",
            ".ipp",
            ".inl",
            ".tpp",
            ".cu",
            ".cuh",
        ),
        "cpp",
        ("tree_sitter", "tree_sitter_cpp"),
    ),
    Language(
        "html", "HTML", (".html", ".htm", ".xhtml"), "web", ("tree_sitter", "tree_sitter_html")
    ),
    Language("css", "CSS", (".css",), "web", ("tree_sitter", "tree_sitter_css")),
)
_BY_EXTENSION = {ext: lang for lang in LANGUAGES for ext in lang.extensions}


def language_for(path: Path) -> Language | None:
    return _BY_EXTENSION.get(path.suffix.lower())


def supported_extensions(*, available_only: bool) -> list[str]:
    return [
        ext
        for lang in LANGUAGES
        if not available_only or lang.available()
        for ext in lang.extensions
    ]


def describe_support() -> str:
    """一行说明：哪些语言可用、哪些需要安装（写进工具描述）。"""
    ready = [lang.label for lang in LANGUAGES if lang.available()]
    missing: dict[str, list[str]] = {}
    for lang in LANGUAGES:
        if not lang.available() and lang.extra is not None:
            missing.setdefault(lang.extra, []).append(lang.label)
    text = "当前可用：" + "、".join(ready)
    if missing:
        text += "；未安装：" + "，".join(
            f"{'/'.join(labels)}（可选依赖 xsgent[{extra}]）" for extra, labels in missing.items()
        )
    return text


# ---------------- tree-sitter 解析器（惰性创建并缓存） ----------------

_PARSERS: dict[str, Parser] = {}
_GRAMMAR_MODULES = {
    "c": "tree_sitter_c",
    "cpp": "tree_sitter_cpp",
    "html": "tree_sitter_html",
    "css": "tree_sitter_css",
}


def _parser(key: str) -> Parser:
    parser = _PARSERS.get(key)
    if parser is None:
        from tree_sitter import Language as TsLanguage
        from tree_sitter import Parser as TsParser

        grammar: Any = importlib.import_module(_GRAMMAR_MODULES[key])
        parser = TsParser(TsLanguage(grammar.language()))
        _PARSERS[key] = parser
    return parser


def _parse_ts(key: str, data: bytes) -> Node:
    return _parser(key).parse(data).root_node


def _css_parser() -> Callable[[bytes], Node] | None:
    css = next(lang for lang in LANGUAGES if lang.key == "css")
    if not css.available():
        return None
    return lambda data: _parse_ts("css", data)


def parse_source(language: Language, data: bytes) -> ParseResult:
    """按语言解析源码字节；缺依赖或语法错误抛 SymbolError。"""
    if not language.available():
        raise SymbolError(
            f"解析 {language.label} 需要可选依赖 xsgent[{language.extra}]，当前环境没有安装。"
            f"{language.install_hint()}。安装前可以先用 grep + read_file。"
        )
    if language.key == "python":
        try:
            return parse_python(data.decode("utf-8", errors="replace"))
        except PythonSyntaxError as exc:
            raise SymbolError(f"无法解析 Python 文件：{exc}；可以改用 grep + read_file。") from exc
    root = _parse_ts(language.key, data)
    if language.key in ("c", "cpp"):
        return parse_cpp_tree(root, language.label)
    if language.key == "html":
        return parse_html_tree(root, _css_parser())
    return parse_css_tree(root)


# ---------------- 带缓存的文件解析 ----------------

_CACHE: OrderedDict[tuple[Path, int, int], ParseResult] = OrderedDict()


def parse_file(path: Path) -> ParseResult:
    """解析文件；按 (路径, mtime, 大小) 缓存，文件没变就不重复解析。"""
    language = language_for(path)
    if language is None:
        supported = "、".join(sorted({lang.label for lang in LANGUAGES}))
        raise SymbolError(
            f"不支持的文件类型：{path.name}（支持 {supported}）；可以改用 grep + read_file。"
        )
    try:
        stat = path.stat()
    except FileNotFoundError as exc:
        raise SymbolError(f"文件不存在：{path}") from exc
    except OSError as exc:
        raise SymbolError(f"无法读取文件：{exc}") from exc
    if path.is_dir():
        raise SymbolError(f"目标是目录，不是文件：{path}")
    if stat.st_size > MAX_PARSE_BYTES:
        raise SymbolError(f"文件太大（{stat.st_size} 字节），不做符号解析；请用 grep + read_file。")
    key = (path, stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get(key)
    if cached is not None:
        _CACHE.move_to_end(key)
        return cached
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SymbolError(f"无法读取文件：{exc}") from exc
    result = parse_source(language, data)
    _CACHE[key] = result
    if len(_CACHE) > _CACHE_SIZE:
        _CACHE.popitem(last=False)
    return result
