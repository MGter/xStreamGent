"""C / C++ 符号解析：tree-sitter 语法树（可选依赖 ``xsgent[cpp]``）。

纯语法级：不需要编译参数，也不展开宏。识别命名空间、类/结构体/联合/枚举（带定义体的）、
函数定义（含类内定义、类外 ``Foo::bar`` 定义、模板）、函数声明（原型、类内方法声明，标记 decl）、
typedef 出来的匿名结构体；``extern "C" {}`` 与 ``#if/#ifdef`` 的各个分支都会进入。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from xsgent.agent.symbols.model import ParseResult, Symbol, collapse

if TYPE_CHECKING:
    from tree_sitter import Node

_TYPE_KINDS = {
    "class_specifier": "class",
    "struct_specifier": "struct",
    "union_specifier": "union",
    "enum_specifier": "enum",
}
# 这些节点本身不是符号，但里面可能有符号，需要继续往下找
_TRANSPARENT = {
    "preproc_if",
    "preproc_ifdef",
    "preproc_else",
    "preproc_elif",
    "preproc_elifdef",
    "declaration_list",
    "field_declaration_list",
    "access_specifier",
}
# 函数声明符外面可能包着的指针/引用等声明符
_WRAPPERS = {
    "pointer_declarator",
    "reference_declarator",
    "attributed_declarator",
    "parenthesized_declarator",
}


def _text(node: Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="replace")


def _lines(node: Node) -> tuple[int, int]:
    end = node.end_point.row + 1
    if node.end_point.column == 0 and end > node.start_point.row + 1:
        end -= 1  # 结束于下一行行首（例如带换行的预处理块）
    return node.start_point.row + 1, end


def _function_declarator(node: Node | None) -> Node | None:
    """沿 declarator 字段向下找 function_declarator（跳过指针/引用包装）。"""
    while node is not None:
        if node.type == "function_declarator":
            return node
        if node.type not in _WRAPPERS:
            return None
        node = node.child_by_field_name("declarator")
    return None


def _join(parent: str, name: str) -> str:
    return f"{parent}::{name}" if parent else name


class _Walker:
    def __init__(self) -> None:
        self.has_errors = False

    def walk(
        self, node: Node, scope: str, in_class: bool, outer: Node | None = None
    ) -> list[Symbol]:
        """收集 node 的子节点里的符号。outer 是包住当前声明的 template_declaration。"""
        symbols: list[Symbol] = []
        for child in node.named_children:
            symbols.extend(self.visit(child, scope, in_class))
        return symbols

    def visit(
        self, node: Node, scope: str, in_class: bool, outer: Node | None = None
    ) -> list[Symbol]:
        kind = node.type
        span = outer or node  # 模板声明把 template<...> 那一行也算进范围
        if kind == "ERROR":
            self.has_errors = True
            return self.walk(node, scope, in_class)
        if kind in _TRANSPARENT:
            return self.walk(node, scope, in_class)
        if kind == "template_declaration":
            inner = [c for c in node.named_children if c.type != "template_parameter_list"]
            found: list[Symbol] = []
            for child in inner:
                found.extend(self.visit(child, scope, in_class, outer=outer or node))
            return found
        if kind == "linkage_specification":  # extern "C" { ... } 或 extern "C" int f();
            body = node.child_by_field_name("body")
            if body is not None:
                return (
                    self.visit(body, scope, in_class)
                    if body.type != "declaration_list"
                    else (self.walk(body, scope, in_class))
                )
            return []
        if kind == "namespace_definition":
            name = _text(node.child_by_field_name("name")) or "(anonymous)"
            start, end = _lines(span)
            symbol = Symbol(
                name=name, kind="namespace", start=start, end=end, qualname=_join(scope, name)
            )
            body = node.child_by_field_name("body")
            if body is not None:
                symbol.children = self.walk(body, symbol.qualname, in_class=False)
            return [symbol]
        if kind in _TYPE_KINDS:
            return self._type(node, span, scope)
        if kind == "function_definition":
            return self._function(node, span, scope, in_class, decl=False)
        if kind in ("declaration", "field_declaration"):
            found = []
            type_node = node.child_by_field_name("type")
            if type_node is not None and type_node.type in _TYPE_KINDS:
                found.extend(self._type(type_node, type_node if outer is None else span, scope))
            found.extend(self._function(node, span, scope, in_class, decl=True))
            return found
        if kind == "type_definition":
            return self._typedef(node, span, scope)
        return []

    def _type(self, node: Node, span: Node, scope: str) -> list[Symbol]:
        body = node.child_by_field_name("body")
        if body is None:  # 前置声明 class Foo; 不算
            return []
        name = _text(node.child_by_field_name("name")) or "(anonymous)"
        start, end = _lines(span)
        symbol = Symbol(
            name=name,
            kind=_TYPE_KINDS[node.type],
            start=start,
            end=end,
            qualname=_join(scope, name),
        )
        if node.type != "enum_specifier":
            symbol.children = self.walk(body, symbol.qualname, in_class=True)
        return [symbol]

    def _typedef(self, node: Node, span: Node, scope: str) -> list[Symbol]:
        """typedef struct { ... } Name; 用 typedef 出来的名字命名匿名结构体。"""
        type_node = node.child_by_field_name("type")
        if type_node is None or type_node.type not in _TYPE_KINDS:
            return []
        if type_node.child_by_field_name("body") is None:
            return []
        alias = _text(node.child_by_field_name("declarator"))
        name = _text(type_node.child_by_field_name("name")) or alias or "(anonymous)"
        start, end = _lines(span)
        symbol = Symbol(
            name=name,
            kind=_TYPE_KINDS[type_node.type],
            start=start,
            end=end,
            qualname=_join(scope, name),
            aliases=(alias,) if alias and alias != name else (),
        )
        body = type_node.child_by_field_name("body")
        if body is not None and type_node.type != "enum_specifier":
            symbol.children = self.walk(body, symbol.qualname, in_class=True)
        return [symbol]

    def _function(
        self, node: Node, span: Node, scope: str, in_class: bool, *, decl: bool
    ) -> list[Symbol]:
        declarator = _function_declarator(node.child_by_field_name("declarator"))
        if declarator is None:
            return []
        name_node = declarator.child_by_field_name("declarator")
        name = _text(name_node)
        if not name:
            return []
        full = collapse(_text(declarator), 10_000)
        flat_name = collapse(name, 10_000)
        signature = full[len(flat_name) :] if full.startswith(flat_name) else ""
        start, end = _lines(span)
        if decl:
            end = start if node.start_point.row == node.end_point.row else end
        return [
            Symbol(
                name=flat_name,
                kind="method" if in_class else "function",
                start=start,
                end=end,
                qualname=_join(scope, flat_name),
                signature=collapse(signature),
                decl=decl,
            )
        ]


def parse_tree(root: Node, language: str) -> ParseResult:
    walker = _Walker()
    symbols = walker.walk(root, "", in_class=False)
    return ParseResult(
        language=language, symbols=symbols, has_errors=walker.has_errors or root.has_error
    )
