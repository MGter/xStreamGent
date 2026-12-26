"""从 ``xsgent.web.protocol`` 单一契约源生成零构建前端的 ``protocol.d.ts``。

用法：
    uv run python scripts/gen_web_protocol_dts.py
    uv run python scripts/gen_web_protocol_dts.py --check
"""

from __future__ import annotations

import argparse
import json
import sys
import types
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pydantic import BaseModel, RootModel  # noqa: E402

from xsgent.web.ops import build_router  # noqa: E402
from xsgent.web.protocol import EVENT_MODELS  # noqa: E402

DEFAULT_OUTPUT = ROOT / "src" / "xsgent" / "web" / "static" / "js" / "protocol.d.ts"

_TS_IDENT = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")


def _literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _prop_name(name: str) -> str:
    if name and (name[0].isalpha() or name[0] in "_$") and all(ch in _TS_IDENT for ch in name):
        return name
    return json.dumps(name, ensure_ascii=False)


def _inline_model_fields(model: type[BaseModel]) -> str:
    parts: list[str] = []
    for field_name, field in model.model_fields.items():
        alias = field.alias or field_name
        optional = "?" if not field.is_required() else ""
        parts.append(f"{_prop_name(alias)}{optional}: {_ts_type(field.annotation)}")
    return "{ " + "; ".join(parts) + " }" if parts else "Record<string, never>"


def _ts_type(annotation: Any) -> str:
    if annotation is Any or annotation is object:
        return "unknown"
    if annotation is None or annotation is type(None):
        return "null"
    if isinstance(annotation, str):
        return annotation
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Annotated:
        return _ts_type(args[0])
    if origin is Literal:
        return " | ".join(_literal(arg) for arg in args)
    if origin in (Union, types.UnionType):
        union_parts: list[str] = []
        nullable = False
        for arg in args:
            if arg is type(None):
                nullable = True
                continue
            rendered = _ts_type(arg)
            if rendered not in union_parts:
                union_parts.append(rendered)
        if nullable:
            union_parts.append("null")
        return " | ".join(union_parts) or "unknown"
    if origin in (list, Sequence, set, frozenset, tuple):
        if origin is tuple:
            if len(args) == 2 and args[1] is Ellipsis:
                return f"{_ts_type(args[0])}[]"
            if args:
                return "[" + ", ".join(_ts_type(arg) for arg in args) + "]"
            return "unknown[]"
        item_type = _ts_type(args[0]) if args else "unknown"
        return f"{item_type}[]"
    if origin in (dict, Mapping):
        value_type = _ts_type(args[1]) if len(args) > 1 else "unknown"
        return f"Record<string, {value_type}>"
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _inline_model_fields(annotation)
    if annotation is str:
        return "string"
    if annotation is bool:
        return "boolean"
    if annotation is int or annotation is float:
        return "number"
    return "unknown"


def _model_interface(
    name: str,
    model: type[BaseModel],
    *,
    force_required: frozenset[str] = frozenset(),
    extra_index: bool = False,
) -> str:
    lines = [f"export interface {name} {{"]
    for field_name, field in model.model_fields.items():
        alias = field.alias or field_name
        required = field.is_required() or field_name in force_required
        optional = "" if required else "?"
        lines.append(f"  {_prop_name(alias)}{optional}: {_ts_type(field.annotation)};")
    if extra_index:
        lines.append("  [key: string]: unknown;")
    lines.append("}")
    return "\n".join(lines)


def _response_type(model: type[BaseModel] | None) -> str:
    if model is None:
        return "unknown"
    if issubclass(model, RootModel):
        return _ts_type(model.model_fields["root"].annotation)
    return model.__name__


def render_protocol_dts() -> str:
    """渲染完整的 ``protocol.d.ts`` 文本（纯函数，供生成与契约测试复用）。"""
    router = build_router()
    op_names = sorted(router.ops)

    request_models: dict[str, type[BaseModel]] = {}
    response_models: dict[str, type[BaseModel]] = {}
    for name in op_names:
        registration = router.ops[name]
        request_models[registration.req_model.__name__] = registration.req_model
        response_model = registration.resp_model
        if response_model is not None and not issubclass(response_model, RootModel):
            response_models[response_model.__name__] = response_model

    blocks: list[str] = [
        "// 自动生成，请勿手动编辑；请运行 scripts/gen_web_protocol_dts.py 重新生成。",
        "// 契约单一源：src/xsgent/web/protocol.py",
        "",
    ]

    for model_name in sorted(request_models):
        blocks.append(_model_interface(model_name, request_models[model_name]))
        blocks.append("")

    for model_name in sorted(response_models):
        blocks.append(_model_interface(model_name, response_models[model_name]))
        blocks.append("")

    for event_model in EVENT_MODELS:
        blocks.append(
            _model_interface(
                event_model.__name__,
                event_model,
                force_required=frozenset({"type"}),
                extra_index=True,
            )
        )
        blocks.append("")

    request_lines = ["export interface OpRequestMap {"]
    for name in op_names:
        registration = router.ops[name]
        request_lines.append(f"  {json.dumps(name)}: {registration.req_model.__name__};")
    request_lines.append("}")
    blocks.append("\n".join(request_lines))
    blocks.append("")

    response_lines = ["export interface OpResponseMap {"]
    for name in op_names:
        response_lines.append(
            f"  {json.dumps(name)}: {_response_type(router.ops[name].resp_model)};"
        )
    response_lines.append("}")
    blocks.append("\n".join(response_lines))
    blocks.append("")

    union_names = [event_model.__name__ for event_model in EVENT_MODELS]
    event_union = "\n  | ".join(union_names)
    blocks.append(f"export type ServerEvent =\n  | {event_union};")
    blocks.append("")

    return "\n".join(blocks).rstrip() + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 Web 协议 TypeScript 声明文件")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="输出路径")
    parser.add_argument("--check", action="store_true", help="只校验文件是否最新，不写入")
    args = parser.parse_args(argv)
    rendered = render_protocol_dts()
    output: Path = args.output
    if args.check:
        if not output.exists() or output.read_text(encoding="utf-8") != rendered:
            print(
                "protocol.d.ts 与契约源不一致，请运行 scripts/gen_web_protocol_dts.py 重新生成",
                file=sys.stderr,
            )
            return 1
        return 0
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(rendered, encoding="utf-8")
    print(f"已生成 {output.relative_to(ROOT) if output.is_relative_to(ROOT) else output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
