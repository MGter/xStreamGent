"""语言后端注册表：按文件后缀选择解析器，可选依赖按需加载。

- Python 用标准库 ast，始终可用。
- C/C++ 需要可选依赖组 ``cpp``（tree-sitter + tree-sitter-c + tree-sitter-cpp），
  HTML/CSS 需要 ``web``（tree-sitter + tree-sitter-html + tree-sitter-css），
  TypeScript/TSX/JavaScript/Rust/Go/Java 需要 ``langs``（各语言独立的语法 wheel）。
  ``langs`` 里的语言也可以由 ``tree-sitter-language-pack`` 提供：独立 wheel 没装、但装了
  language pack 时自动用它（它的 2.x 版在首次使用某语言时联网下载语法并缓存）。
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
from xsgent.agent.symbols.generic_lang import (
    GO,
    JAVA,
    JAVASCRIPT,
    RUST,
    TSX,
    TYPESCRIPT,
    LangSpec,
    parse_generic_tree,
)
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
    pack_name: str | None = None  # tree-sitter-language-pack 里的语法名（可作为备选来源）

    def dedicated_available(self) -> bool:
        return all(importlib.util.find_spec(name) is not None for name in self.modules)

    def pack_available(self) -> bool:
        return self.pack_name is not None and all(
            importlib.util.find_spec(name) is not None for name in _PACK_MODULES
        )

    def available(self) -> bool:
        return self.dedicated_available() or self.pack_available()

    def install_hint(self) -> str:
        if self.extra is None:
            return ""
        hint = (
            f"安装：pip install 'xsgent[{self.extra}]'，"
            f"或 uv tool install 'xsgent[{self.extra}]'；"
            f"在源码仓库里开发：uv sync --extra {self.extra}"
        )
        if self.pack_name is not None:
            hint += "；也可以装 tree-sitter-language-pack（首次使用时联网下载语法）"
        return hint


_PACK_MODULES = ("tree_sitter", "tree_sitter_language_pack")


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
    Language(
        "typescript",
        "TypeScript",
        (".ts", ".mts", ".cts"),
        "langs",
        ("tree_sitter", "tree_sitter_typescript"),
        "typescript",
    ),
    Language("tsx", "TSX", (".tsx",), "langs", ("tree_sitter", "tree_sitter_typescript"), "tsx"),
    Language(
        "javascript",
        "JavaScript",
        (".js", ".mjs", ".cjs", ".jsx"),
        "langs",
        ("tree_sitter", "tree_sitter_javascript"),
        "javascript",
    ),
    Language("rust", "Rust", (".rs",), "langs", ("tree_sitter", "tree_sitter_rust"), "rust"),
    Language("go", "Go", (".go",), "langs", ("tree_sitter", "tree_sitter_go"), "go"),
    Language("java", "Java", (".java",), "langs", ("tree_sitter", "tree_sitter_java"), "java"),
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
# 语言 key → (语法模块, 返回语言指针的函数名)
_GRAMMAR_MODULES = {
    "c": ("tree_sitter_c", "language"),
    "cpp": ("tree_sitter_cpp", "language"),
    "html": ("tree_sitter_html", "language"),
    "css": ("tree_sitter_css", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx"),
    "javascript": ("tree_sitter_javascript", "language"),
    "rust": ("tree_sitter_rust", "language"),
    "go": ("tree_sitter_go", "language"),
    "java": ("tree_sitter_java", "language"),
}
_GENERIC_SPECS: dict[str, LangSpec] = {
    "typescript": TYPESCRIPT,
    "tsx": TSX,
    "javascript": JAVASCRIPT,
    "rust": RUST,
    "go": GO,
    "java": JAVA,
}


def _by_key(key: str) -> Language | None:
    return next((lang for lang in LANGUAGES if lang.key == key), None)


def _ts_language(key: str) -> Any:
    """取 tree-sitter Language：优先独立语法 wheel，其次 tree-sitter-language-pack。"""
    lang = _by_key(key)
    if lang is None or lang.dedicated_available() or not lang.pack_available():
        from tree_sitter import Language as TsLanguage

        module, attr = _GRAMMAR_MODULES[key]
        grammar: Any = importlib.import_module(module)
        return TsLanguage(getattr(grammar, attr)())
    pack: Any = importlib.import_module("tree_sitter_language_pack")
    try:
        from tree_sitter import Language as TsLanguage

        return TsLanguage(pack.get_language(lang.pack_name))
    except Exception as exc:  # 基础包/下载失败、语法不存在等：给出可操作的提示
        raise SymbolError(
            f"tree-sitter-language-pack 无法加载 {lang.label} 语法（{exc}）。"
            f"它首次使用时需要联网下载语法；离线环境请改装独立语法："
            f"pip install 'xsgent[{lang.extra}]'。现在可以先用 grep + read_file。"
        ) from exc


def _parser(key: str) -> Parser:
    parser = _PARSERS.get(key)
    if parser is None:
        language = _ts_language(key)
        from tree_sitter import Parser as TsParser

        parser = TsParser(language)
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
    spec = _GENERIC_SPECS.get(language.key)
    if spec is not None:
        return parse_generic_tree(root, spec, data)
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

get_parser = _parser
