"""结构化输出：JSON Schema 校验 + 有限次数纠错重试。

L1 判据：“能算一次多轮对话的账；模型给错参数时知道怎么校验、重试上限在哪”。

这里提供一个轻量 JSON Schema 子集校验器（不引入额外依赖），覆盖常用关键字：
type（含数组类型）、properties、required、additionalProperties、items、enum、
minimum / maximum、minLength / maxLength、minItems / maxItems。

重试策略是明确的：最多尝试 ``max_attempts`` 次（含第一次），每次把校验错误反馈给
模型要求修正；用完仍不合法就抛 ``StructuredOutputError``，不无限重试。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from xsgent.config import DEFAULT_STRUCTURED_MAX_ATTEMPTS
from xsgent.llm import LLM, TextDelta, TokenUsage, TurnComplete

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

_FENCE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)
_JSON_TYPES: dict[str, type[Any] | tuple[type[Any], ...]] = {
    "object": dict,
    "array": list,
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "null": type(None),
}


def strip_code_fence(text: str) -> str:
    """去掉模型常见的 ```json 围栏。"""
    match = _FENCE.match(text)
    return match.group(1).strip() if match else text.strip()


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    expected_type = _JSON_TYPES.get(expected)
    if expected_type is None:
        return True
    return isinstance(value, expected_type)


def validate_json_schema(value: Any, schema: Mapping[str, Any], path: str = "$") -> list[str]:
    """校验 JSON 值是否符合 schema 子集；返回错误说明列表（空列表表示通过）。"""
    errors: list[str] = []
    expected = schema.get("type")
    if isinstance(expected, str) and not _type_matches(value, expected):
        return [f"{path}: 期望类型 {expected}，实际是 {type(value).__name__}"]
    if isinstance(expected, list) and not any(
        isinstance(item, str) and _type_matches(value, item) for item in expected
    ):
        return [f"{path}: 期望类型之一 {expected}，实际是 {type(value).__name__}"]

    if "enum" in schema:
        options = schema.get("enum")
        if isinstance(options, list) and value not in options:
            errors.append(f"{path}: 必须是 {options} 之一，实际是 {value!r}")

    if isinstance(value, str):
        min_length = schema.get("minLength")
        max_length = schema.get("maxLength")
        if isinstance(min_length, int) and len(value) < min_length:
            errors.append(f"{path}: 字符串长度不能小于 {min_length}")
        if isinstance(max_length, int) and len(value) > max_length:
            errors.append(f"{path}: 字符串长度不能大于 {max_length}")

    if isinstance(value, int | float) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, int | float) and value < minimum:
            errors.append(f"{path}: 不能小于 {minimum}")
        if isinstance(maximum, int | float) and value > maximum:
            errors.append(f"{path}: 不能大于 {maximum}")

    if isinstance(value, dict):
        properties = schema.get("properties")
        props = properties if isinstance(properties, Mapping) else {}
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if isinstance(key, str) and key not in value:
                    errors.append(f"{path}: 缺少必填字段 {key!r}")
        for key, item in value.items():
            child_path = f"{path}.{key}"
            if key in props and isinstance(props[key], Mapping):
                errors.extend(validate_json_schema(item, props[key], child_path))
            else:
                additional = schema.get("additionalProperties", True)
                if additional is False:
                    errors.append(f"{path}: 不允许额外字段 {key!r}")
                elif isinstance(additional, Mapping):
                    errors.extend(validate_json_schema(item, additional, child_path))

    if isinstance(value, list):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and len(value) < min_items:
            errors.append(f"{path}: 数组长度不能小于 {min_items}")
        if isinstance(max_items, int) and len(value) > max_items:
            errors.append(f"{path}: 数组长度不能大于 {max_items}")
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for index, item in enumerate(value):
                errors.extend(validate_json_schema(item, item_schema, f"{path}[{index}]"))

    return errors


def schema_response_format(schema: Mapping[str, Any], name: str = "response") -> dict[str, Any]:
    """构造 OpenAI 兼容接口的 response_format 参数。"""
    return {
        "type": "json_schema",
        "json_schema": {"name": name, "strict": True, "schema": dict(schema)},
    }


@dataclass(frozen=True)
class StructuredResult:
    """一次成功的结构化输出：解析后的值、尝试次数、累计用量与用途标签。"""

    value: Any
    attempts: int
    text: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    purpose: str | None = None
    response_model: str = ""


class StructuredOutputError(RuntimeError):
    """在最大尝试次数内仍未得到符合 schema 的 JSON。"""

    def __init__(
        self,
        message: str,
        *,
        attempts: int,
        errors: Sequence[str] = (),
        usage: TokenUsage | None = None,
    ) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.errors = tuple(errors)
        self.usage = usage if usage is not None else TokenUsage()


def repair_message(errors: Sequence[str]) -> str:
    """把校验错误整理成下一轮给模型的修正要求。"""
    joined = "\n".join(f"- {item}" for item in errors[:10])
    return (
        "上面的输出不是合法的结构化结果，校验错误：\n"
        f"{joined}\n只返回修正后的 JSON，不要额外解释或代码围栏。"
    )


def parse_structured_text(text: str, schema: Mapping[str, Any]) -> tuple[Any, list[str]]:
    """解析模型文本并校验；返回 (值, 错误列表)。解析失败时值为 None。"""
    try:
        value = json.loads(strip_code_fence(text))
    except json.JSONDecodeError as exc:
        return None, [f"不是合法 JSON：{exc.msg}"]
    return value, validate_json_schema(value, schema)


async def generate_structured(
    llm: LLM,
    messages: list[ChatCompletionMessageParam],
    schema: Mapping[str, Any],
    *,
    max_attempts: int = DEFAULT_STRUCTURED_MAX_ATTEMPTS,
    purpose: str | None = None,
) -> StructuredResult:
    """请求模型输出符合 schema 的 JSON；不合法时把错误反馈给模型重试。

    重试上限是 ``max_attempts``（含第一次），超过后抛 StructuredOutputError。
    """
    if max_attempts < 1:
        raise ValueError("max_attempts 必须是正整数")
    working: list[ChatCompletionMessageParam] = list(messages)
    total_usage = TokenUsage()
    last_errors: list[str] = []
    for attempt in range(1, max_attempts + 1):
        parts: list[str] = []
        final_text: str | None = None
        response_model = ""
        async for event in llm.stream_turn(
            working, response_format=schema_response_format(schema)
        ):
            if isinstance(event, TextDelta):
                parts.append(event.text)
            elif isinstance(event, TurnComplete):
                if event.usage is not None:
                    total_usage = total_usage + event.usage
                final_text = event.turn.content or "".join(parts)
                response_model = event.turn.response_model
        text = final_text if final_text is not None else "".join(parts)
        value, errors = parse_structured_text(text, schema)
        if not errors:
            return StructuredResult(
                value=value,
                attempts=attempt,
                text=text,
                usage=total_usage,
                purpose=purpose,
                response_model=response_model,
            )
        last_errors = errors
        if attempt < max_attempts:
            working.append({"role": "assistant", "content": text})
            working.append({"role": "user", "content": repair_message(errors)})
    raise StructuredOutputError(
        f"结构化输出在 {max_attempts} 次尝试后仍不合法：{'；'.join(last_errors[:3])}",
        attempts=max_attempts,
        errors=last_errors,
        usage=total_usage,
    )
