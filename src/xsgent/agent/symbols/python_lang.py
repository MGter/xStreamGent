"""Python 符号解析：标准库 ast，零依赖。"""

from __future__ import annotations

import ast

from xsgent.agent.symbols.model import ParseResult, Symbol, collapse


class PythonSyntaxError(ValueError):
    """源码有语法错误，ast 无法解析。"""


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        args = ast.unparse(node.args)
        returns = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    except Exception:  # unparse 极少失败，失败就不显示签名
        return "(…)"
    return collapse(f"({args}){returns}")


def _start(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    """装饰器也算进符号范围。"""
    return min([node.lineno, *(dec.lineno for dec in node.decorator_list)])


def _collect(body: list[ast.stmt], parent: Symbol | None, in_class: bool) -> list[Symbol]:
    symbols: list[Symbol] = []
    for node in body:
        if isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(base) for base in node.bases)
            symbol = Symbol(
                name=node.name,
                kind="class",
                start=_start(node),
                end=node.end_lineno or node.lineno,
                qualname=f"{parent.qualname}.{node.name}" if parent else node.name,
                signature=collapse(f"({bases})") if bases else "",
            )
            symbol.children = _collect(node.body, symbol, in_class=True)
            symbols.append(symbol)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            kind = "method" if in_class else "function"
            if isinstance(node, ast.AsyncFunctionDef):
                kind = f"async {kind}"
            symbol = Symbol(
                name=node.name,
                kind=kind,
                start=_start(node),
                end=node.end_lineno or node.lineno,
                qualname=f"{parent.qualname}.{node.name}" if parent else node.name,
                signature=_signature(node),
            )
            # 函数里的嵌套函数/类也列出来（闭包、局部类在 Python 里很常见）
            symbol.children = _collect(node.body, symbol, in_class=False)
            symbols.append(symbol)
        elif isinstance(node, ast.If | ast.Try | ast.With):
            # 顶层的 if TYPE_CHECKING / try-except ImportError 里也常有定义
            nested: list[ast.stmt] = list(node.body)
            if isinstance(node, ast.If):
                nested += node.orelse
            elif isinstance(node, ast.Try):
                for handler in node.handlers:
                    nested += handler.body
                nested += node.orelse + node.finalbody
            symbols.extend(_collect(nested, parent, in_class))
    return symbols


def parse_python(source: str) -> ParseResult:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise PythonSyntaxError(f"第 {exc.lineno} 行语法错误：{exc.msg}") from exc
    return ParseResult(language="Python", symbols=_collect(tree.body, None, in_class=False))
