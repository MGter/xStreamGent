"""通用 tree-sitter 符号解析：按“节点类型 → 规则”表驱动。

覆盖 TypeScript/TSX、JavaScript、Rust、Go、Java。

可选依赖 ``xsgent[langs]``（各语言独立的 tree-sitter 语法 wheel，离线可用）；
也可以只装 ``tree-sitter-language-pack``（首次使用某语言时联网下载语法）。

每种语言一张表（:class:`LangSpec`）：

- ``rules``：哪些节点是符号、种类、名字从哪取、子符号在哪个子节点里、是否只是声明；
- ``transparent``：本身不是符号、但里面可能有符号的节点（``export`` 语句、``const`` 声明……）；
- ``wrappers``：符号范围向外扩到这些父节点（``export default function`` 把 export 那一行算进去）；
- ``leading``：符号前面紧挨着的这些兄弟节点也算进范围（Rust 的 ``#[derive]``、TS 的装饰器）。

函数体内部不再往下找（局部函数没有导航价值），类 / 模块 / 命名空间 / impl / trait 会。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from xsgent.agent.symbols.model import ParseResult, Symbol, collapse

if TYPE_CHECKING:
    from tree_sitter import Node

NodeFn = Callable[["Node"], "Node | None"]


def _text(node: Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="replace")


def _field(name: str) -> NodeFn:
    return lambda node: node.child_by_field_name(name)


def _no_body(node: Node) -> Node | None:
    return None


def _name_node(node: Node) -> Node | None:
    return node.child_by_field_name("name")


@dataclass(frozen=True)
class Rule:
    """一种节点类型怎样变成符号。"""

    kind: str | Callable[[Node], str]
    name: Callable[[Node], str] = lambda node: _text(node.child_by_field_name("name"))
    # 签名从哪个节点之后开始（默认名字节点之后），到 body 之前结束
    sig_start: NodeFn = _name_node
    body: NodeFn = _no_body  # 子符号所在的容器节点；默认不往下找
    decl: Callable[[Node], bool] = lambda node: False
    accept: Callable[[Node], bool] = lambda node: True
    # 子符号的作用域名（Rust impl 块：子符号挂在目标类型下，而不是挂在 "impl X" 下）
    child_scope: Callable[[Node, str, str], str] | None = None
    # 符号自身全名（默认 作用域 + 分隔符 + 名字）
    qualname: Callable[[Node, str, str], str] | None = None
    signature: Callable[[Node], str] | None = None  # 自定义签名
    secondary: bool = False  # 附属块（Rust impl）：同名时让位于正式定义


@dataclass(frozen=True)
class LangSpec:
    label: str
    separator: str
    rules: dict[str, Rule]
    transparent: frozenset[str] = frozenset()
    wrappers: frozenset[str] = frozenset()
    leading: frozenset[str] = frozenset()


def _lines(start: Node, end: Node) -> tuple[int, int]:
    last = end.end_point.row + 1
    if end.end_point.column == 0 and last > start.start_point.row + 1:
        last -= 1
    return start.start_point.row + 1, last


class _Walker:
    def __init__(self, spec: LangSpec, source: bytes) -> None:
        self.spec = spec
        self.source = source
        self.has_errors = False

    def join(self, scope: str, name: str) -> str:
        return f"{scope}{self.spec.separator}{name}" if scope else name

    def collect(self, container: Node, scope: str) -> list[Symbol]:
        symbols: list[Symbol] = []
        for child in container.named_children:
            if child.type == "ERROR":
                self.has_errors = True
                symbols.extend(self.collect(child, scope))
                continue
            rule = self.spec.rules.get(child.type)
            if rule is not None and rule.accept(child):
                symbol = self.symbol(child, rule, scope)
                if symbol is not None:
                    symbols.append(symbol)
            elif child.type in self.spec.transparent:
                symbols.extend(self.collect(child, scope))
        return symbols

    def _span(self, node: Node) -> tuple[Node, Node]:
        """符号的起止节点：向外扩到包装节点（export / const 声明），再向前吞掉装饰器、属性。"""
        outer = node
        while outer.parent is not None and outer.parent.type in self.spec.wrappers:
            outer = outer.parent
        first = outer
        prev = first.prev_named_sibling
        while prev is not None and prev.type in self.spec.leading:
            first = prev
            prev = prev.prev_named_sibling
        return first, outer

    def _signature(self, node: Node, rule: Rule, body: Node | None) -> str:
        if rule.signature is not None:
            return collapse(rule.signature(node))
        anchor = rule.sig_start(node)
        if anchor is None:
            return ""
        body = node.child_by_field_name("body") or body
        end = body.start_byte if body is not None else node.end_byte
        if end <= anchor.end_byte:
            return ""
        text = self.source[anchor.end_byte : end].decode("utf-8", errors="replace")
        text = text.rstrip().removesuffix("{").rstrip().removesuffix(";")
        return collapse(text)

    def symbol(self, node: Node, rule: Rule, scope: str) -> Symbol | None:
        name = rule.name(node).strip()
        if not name:
            return None
        kind = rule.kind(node) if callable(rule.kind) else rule.kind
        if rule.qualname is not None:
            qualname = rule.qualname(node, scope, name)
        else:
            qualname = self.join(scope, name)
        body = rule.body(node)
        first, last = self._span(node)
        start, end = _lines(first, last)
        symbol = Symbol(
            name=name,
            kind=kind,
            start=start,
            end=end,
            qualname=qualname,
            signature=self._signature(node, rule, body),
            decl=rule.decl(node),
            secondary=rule.secondary,
            # 名字本身带限定（Go 的 Stack.Push）时，短名也算 tier 1 匹配
            aliases=(name.rsplit(self.spec.separator, 1)[-1],)
            if self.spec.separator in name
            else (),
        )
        if body is not None:
            inner = rule.child_scope(node, scope, qualname) if rule.child_scope else qualname
            symbol.children = self.collect(body, inner)
        return symbol


def parse_generic_tree(root: Node, spec: LangSpec, source: bytes) -> ParseResult:
    walker = _Walker(spec, source)
    symbols = walker.collect(root, "")
    return ParseResult(
        language=spec.label, symbols=symbols, has_errors=walker.has_errors or root.has_error
    )


# ---------------- TypeScript / TSX / JavaScript ----------------

_JS_FUNCTION_VALUES = frozenset(
    {"arrow_function", "function_expression", "function", "generator_function"}
)
_JS_CLASS_VALUES = frozenset({"class"})


def _value_type(node: Node) -> str:
    value = node.child_by_field_name("value")
    return value.type if value is not None else ""


def _js_var_kind(node: Node) -> str:
    return "class" if _value_type(node) in _JS_CLASS_VALUES else "function"


def _js_var_body(node: Node) -> Node | None:
    value = node.child_by_field_name("value")
    if value is not None and value.type in _JS_CLASS_VALUES:
        return value.child_by_field_name("body")
    return None


def _js_var_signature(node: Node) -> str:
    """const f = async (a) => ... 的签名：= 之后到函数体之前。"""
    value = node.child_by_field_name("value")
    if value is None:
        return ""
    body = value.child_by_field_name("body")
    end = body.start_byte if body is not None else value.end_byte
    text = _text(value)[: end - value.start_byte].rstrip()
    text = text.removesuffix("{").rstrip().removesuffix("=>").rstrip()
    return " = " + text


def _string_name(node: Node) -> str:
    return _text(node.child_by_field_name("name")).strip("'\"`")


def _js_field_name(node: Node) -> str:
    target = node.child_by_field_name("name") or node.child_by_field_name("property")
    return _text(target)


def _js_rules(typescript: bool) -> dict[str, Rule]:
    has_body = _field("body")
    func_var = Rule(
        kind=_js_var_kind,
        accept=lambda n: _value_type(n) in _JS_FUNCTION_VALUES | _JS_CLASS_VALUES,
        body=_js_var_body,
        signature=_js_var_signature,
    )
    field_rule = Rule(
        kind="method",
        name=_js_field_name,
        accept=lambda n: _value_type(n) in _JS_FUNCTION_VALUES,
        signature=_js_var_signature,
    )
    rules: dict[str, Rule] = {
        "function_declaration": Rule("function"),
        "generator_function_declaration": Rule("function"),
        "class_declaration": Rule("class", body=has_body),
        "method_definition": Rule("method"),
        "variable_declarator": func_var,
        "field_definition": field_rule,
        "public_field_definition": field_rule,
    }
    if typescript:
        rules.update(
            {
                "abstract_class_declaration": Rule("class", body=has_body),
                "interface_declaration": Rule("interface", body=has_body),
                "type_alias_declaration": Rule("type"),
                "enum_declaration": Rule("enum"),
                "internal_module": Rule("namespace", body=has_body, name=_string_name),
                "module": Rule("namespace", body=has_body, name=_string_name),
                "function_signature": Rule("function", decl=lambda n: True),
                "method_signature": Rule("method", decl=lambda n: True),
                "abstract_method_signature": Rule("method", decl=lambda n: True),
            }
        )
    return rules


_JS_TRANSPARENT = frozenset(
    {
        "export_statement",
        "lexical_declaration",
        "variable_declaration",
        "expression_statement",
        "ambient_declaration",
    }
)
_JS_WRAPPERS = frozenset({"export_statement", "lexical_declaration", "variable_declaration"})


def _js_spec(label: str, typescript: bool) -> LangSpec:
    return LangSpec(
        label=label,
        separator=".",
        rules=_js_rules(typescript),
        transparent=_JS_TRANSPARENT,
        wrappers=_JS_WRAPPERS | ({"ambient_declaration"} if typescript else set()),
        leading=frozenset({"decorator"}),
    )


TYPESCRIPT = _js_spec("TypeScript", typescript=True)
TSX = _js_spec("TSX", typescript=True)
JAVASCRIPT = _js_spec("JavaScript", typescript=False)


# ---------------- Rust ----------------

_GENERIC_TAIL = re.compile(r"\s*[<\[].*$", re.DOTALL)


def _base_type(text: str) -> str:
    """去掉泛型参数与指针 / 引用：S<T> → S，*S → S，Stack[T] → Stack。"""
    text = text.strip().lstrip("*&").strip()
    text = text.removeprefix("mut ").strip()
    return _GENERIC_TAIL.sub("", text)


def _rust_in_container(node: Node) -> bool:
    parent = node.parent
    owner = parent.parent if parent is not None else None
    return owner is not None and owner.type in ("impl_item", "trait_item")


def _rust_fn_kind(node: Node) -> str:
    return "method" if _rust_in_container(node) else "function"


def _rust_impl_target(node: Node) -> str:
    return _base_type(_text(node.child_by_field_name("type")))


def _rust_impl_name(node: Node) -> str:
    target = _rust_impl_target(node)
    trait = node.child_by_field_name("trait")
    return f"{_base_type(_text(trait))} for {target}" if trait is not None else target


def _rust_impl_signature(node: Node) -> str:
    body = node.child_by_field_name("body")
    end = body.start_byte - node.start_byte if body is not None else None
    header = _text(node)[:end].strip()
    return f"  ({header})"


RUST = LangSpec(
    label="Rust",
    separator="::",
    rules={
        "function_item": Rule(_rust_fn_kind),
        "function_signature_item": Rule(_rust_fn_kind, decl=lambda n: True),
        "struct_item": Rule("struct"),
        "enum_item": Rule("enum"),
        "union_item": Rule("union"),
        "type_item": Rule("type"),
        "trait_item": Rule("trait", body=_field("body")),
        "mod_item": Rule("mod", body=_field("body")),
        "macro_definition": Rule("macro", signature=lambda n: ""),
        "impl_item": Rule(
            "impl",
            name=_rust_impl_name,
            body=_field("body"),
            # 全名带 impl 前缀，避免与同名 struct 抢 tier 0 匹配；方法挂在目标类型下：S::new
            qualname=lambda n, scope, name: (f"{scope}::" if scope else "") + f"impl {name}",
            child_scope=lambda n, scope, qual: (
                (f"{scope}::" if scope else "") + _rust_impl_target(n)
            ),
            signature=_rust_impl_signature,
            secondary=True,
        ),
    },
    leading=frozenset({"attribute_item"}),
)


# ---------------- Go ----------------


def _go_receiver(node: Node) -> str:
    receiver = node.child_by_field_name("receiver")
    if receiver is None:
        return ""
    for param in receiver.named_children:
        if param.type == "parameter_declaration":
            return _base_type(_text(param.child_by_field_name("type")))
    return ""


def _go_method_name(node: Node) -> str:
    """Go 方法名带上接收者类型：(s *Stack) Push → Stack.Push。"""
    name = _text(node.child_by_field_name("name"))
    receiver = _go_receiver(node)
    return f"{receiver}.{name}" if receiver and name else name


def _go_type_kind(node: Node) -> str:
    inner = node.child_by_field_name("type")
    kind = inner.type if inner is not None else ""
    return {"struct_type": "struct", "interface_type": "interface"}.get(kind, "type")


def _go_type_signature(node: Node) -> str:
    """struct / interface 不显示成员；其他类型定义显示底层类型：type Num int → " int"。"""
    params = _text(node.child_by_field_name("type_parameters"))
    inner = node.child_by_field_name("type")
    if inner is None or inner.type in ("struct_type", "interface_type"):
        return params
    return f"{params} {_text(inner)}" if params else f" {_text(inner)}"


def _go_type_body(node: Node) -> Node | None:
    inner = node.child_by_field_name("type")
    return inner if inner is not None and inner.type == "interface_type" else None


GO = LangSpec(
    label="Go",
    separator=".",
    rules={
        "function_declaration": Rule("function"),
        "method_declaration": Rule("method", name=_go_method_name),
        "type_spec": Rule(_go_type_kind, body=_go_type_body, signature=_go_type_signature),
        "type_alias": Rule("type"),
        "method_elem": Rule("method", decl=lambda n: True),
    },
    transparent=frozenset({"type_declaration"}),
)


# ---------------- Java ----------------

JAVA = LangSpec(
    label="Java",
    separator=".",
    rules={
        "class_declaration": Rule("class", body=_field("body")),
        "interface_declaration": Rule("interface", body=_field("body")),
        "enum_declaration": Rule("enum", body=_field("body")),
        "record_declaration": Rule("record", body=_field("body")),
        "annotation_type_declaration": Rule("annotation", body=_field("body")),
        "method_declaration": Rule("method", decl=lambda n: n.child_by_field_name("body") is None),
        "constructor_declaration": Rule("constructor"),
        "compact_constructor_declaration": Rule("constructor"),
    },
    transparent=frozenset({"enum_body_declarations"}),
)
