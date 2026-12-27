"""写文件/编辑文件之后的即时语法检查（H10.1）。

只做“能不能解析”，毫秒级、零模型成本：发现问题就把“第 N 行语法错误”附在工具结果里，
模型不用等到编译/运行才发现。C/C++/HTML/CSS 依赖可选的 tree-sitter 语法包，没装就跳过。
"""

from __future__ import annotations

import ast
import json
import tomllib
from pathlib import Path
from typing import Any

MAX_CHECK_BYTES = 2 * 1024 * 1024  # 太大的文件不检查


def _python(text: str) -> str | None:
    try:
        ast.parse(text)
    except SyntaxError as exc:
        return f"第 {exc.lineno} 行第 {exc.offset} 列：{exc.msg}"
    return None


def _json(text: str) -> str | None:
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        return f"第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}"
    return None


def _toml(text: str) -> str | None:
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return str(exc)
    return None


def _yaml(text: str) -> str | None:
    try:
        import yaml  # type: ignore[import-untyped]  # 可选：装了 PyYAML 才检查
    except ImportError:
        return None
    try:
        list(yaml.safe_load_all(text))
    except yaml.YAMLError as exc:
        mark: Any = getattr(exc, "problem_mark", None)
        where = f"第 {mark.line + 1} 行：" if mark is not None else ""
        return f"{where}{getattr(exc, 'problem', None) or exc}"
    return None


def _tree_sitter(path: Path, text: str) -> str | None:
    from xsgent.agent.symbols.languages import language_for

    language = language_for(path)
    if language is None or language.key == "python" or not language.available():
        return None
    from xsgent.agent.symbols.languages import get_parser  # 复用缓存的解析器

    root = get_parser(language.key).parse(text.encode("utf-8")).root_node
    if not root.has_error:
        return None
    # 深度优先找第一个 ERROR / MISSING 节点
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            line, column = node.start_point
            what = f"缺少 {node.type}" if node.is_missing else "无法解析"
            snippet = text.splitlines()[line].strip() if line < len(text.splitlines()) else ""
            return f"第 {line + 1} 行第 {column + 1} 列{what}：{snippet[:120]}"
        if node.has_error:
            stack.extend(reversed(node.children))
    return "存在语法错误（未定位到具体节点）"


_CHECKERS = {
    ".py": _python,
    ".pyi": _python,
    ".json": _json,
    ".toml": _toml,
    ".yaml": _yaml,
    ".yml": _yaml,
}


def check_syntax(path: Path, text: str) -> str | None:
    """返回语法问题描述；没问题、不支持或检查本身出错都返回 None。"""
    if len(text) > MAX_CHECK_BYTES:
        return None
    try:
        checker = _CHECKERS.get(path.suffix.lower())
        if checker is not None:
            return checker(text)
        return _tree_sitter(path, text)
    except Exception:  # 检查只是辅助，任何意外都不影响写入结果
        return None


def syntax_note(path: Path, text: str) -> str:
    """供工具结果追加的一段提示；没问题时为空串。"""
    problem = check_syntax(path, text)
    if problem is None:
        return ""
    return f"\n⚠ 语法检查：{path.name} {problem}。请确认是否是有意的中间状态，否则修正。"
