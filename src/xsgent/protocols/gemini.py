"""Gemini API（Google Generative Language API）适配：请求构造与流式响应解析。"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from xsgent.protocols._base import (
    THINKING_BUDGETS,
    Endpoint,
    ProtocolStreamError,
    reasoning_effort,
)
from xsgent.protocols._convert import (
    CONTINUE_TEXT,
    AssistantItem,
    ImagePart,
    NoteItem,
    TextPart,
    TurnCollector,
    UserItem,
    as_int,
    parse_data_uri,
    parse_object,
    reminder,
    split_conversation,
    tool_specs,
)

if TYPE_CHECKING:
    from xsgent.llm import StreamEvent, TurnComplete

# state 里保存思考签名的键：工具调用 id → thoughtSignature
STATE_SIGNATURES = "gemini.thought_signatures"

# Gemini 3 会校验“当前回合”里每一步的第一个 functionCall 是否带着思考签名，缺了直接 400。
# 签名丢失时（换过模型、恢复的旧会话）用官方给的这个占位值跳过校验。
SKIP_SIGNATURE = "skip_thought_signature_validator"

# 模型 id 里的代数：gemini-2.5-pro → 2，gemini-3-flash → 3
_GENERATION = re.compile(r"gemini-(\d+)")

# Gemini 2.5 的思考预算有上下限，超出范围的请求会被拒绝（数值来自官方文档，未经实测）：
# Pro 最多 32768 且关不掉思考（最少 128），Flash / Flash-Lite 最多 24576
_PRO_BUDGET_MAX = 32768
_PRO_BUDGET_MIN = 128
_FLASH_BUDGET_MAX = 24576

# 正常结束的 finishReason；其余取值（SAFETY、RECITATION、MALFORMED_FUNCTION_CALL ……）
# 表示这一轮被拦截或生成失败
_NORMAL_FINISH = ("", "STOP", "MAX_TOKENS", "FINISH_REASON_UNSPECIFIED")


def _signatures(state: dict[str, Any] | None) -> dict[str, str]:
    """取出（必要时创建）state 里的签名表；没有 state 时给一个用完即弃的空表。"""
    if state is None:
        return {}
    table = state.get(STATE_SIGNATURES)
    if not isinstance(table, dict):
        table = {}
        state[STATE_SIGNATURES] = table
    return table


def _is_gemini_3_or_later(model: str) -> bool:
    """按模型 id 判断是不是 Gemini 3 及之后的一代：思考签名的校验和思考档位都从这一代开始。"""
    match = _GENERATION.search(model.lower())
    return match is not None and int(match.group(1)) >= 3


def _thinking_config(
    model: str, effort: str | None, off_value: str | None = None
) -> dict[str, Any] | None:
    """思考强度 → generationConfig.thinkingConfig；没有配置强度时返回 None（什么都不发）。

    Gemini 3 起用档位（thinkingLevel），之前的模型用预算（thinkingBudget）；两者不能同时发。
    关不掉思考的模型（3 代、2.5 Pro）选“off”时取它们允许的最低强度，而不是发一个必然被拒的值。
    """
    if effort is None:
        return None
    if effort == "off" and off_value is not None:
        override = off_value.strip()
        if not override or override.lower() == "omit":
            return None
        if override.isdigit():
            return {"thinkingBudget": int(override)}
        return {"thinkingLevel": override}
    name = model.lower()
    if _is_gemini_3_or_later(name):
        if effort == "off":
            return {"thinkingLevel": "low"}
        level = "low" if effort in ("minimal", "low") else "high"
        return {"thinkingLevel": level, "includeThoughts": True}
    pro = "pro" in name
    if effort == "off":
        return {"thinkingBudget": _PRO_BUDGET_MIN if pro else 0}
    budget = min(THINKING_BUDGETS[effort], _PRO_BUDGET_MAX if pro else _FLASH_BUDGET_MAX)
    return {"thinkingBudget": budget, "includeThoughts": True}  # 带上思考摘要，界面才有内容可显示


def _user_part(part: TextPart | ImagePart) -> dict[str, Any]:
    """用户消息的一段 → part；这个接口不能按 URL 取图，URL 图片只留一行文字说明。"""
    if isinstance(part, TextPart):
        return {"text": part.text}
    data = parse_data_uri(part.url)
    if data is None:
        return {"text": f"[图片：{part.url}]"}
    media_type, payload = data
    return {"inlineData": {"mimeType": media_type, "data": payload}}


def build_contents(
    messages: Sequence[Mapping[str, Any]],
    *,
    signatures: Mapping[str, str],
    skip_missing_signatures: bool,
    keep_tools: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """会话 →（system 文本, contents 数组）。

    相邻同角色的内容合并、不发空的 parts；工具结果按调用顺序写成 functionResponse，
    靠位置和函数名对应，不发 id。保存过的思考签名放回对应的 functionCall 上。
    """
    system, items = split_conversation(messages, keep_tools=keep_tools)
    contents: list[dict[str, Any]] = []

    def push(role: str, parts: list[dict[str, Any]]) -> None:
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    for item in items:
        if isinstance(item, UserItem):
            push("user", [_user_part(part) for part in item.parts])
        elif isinstance(item, NoteItem):
            push("user", [{"text": reminder(item.text)}])
        elif isinstance(item, AssistantItem):
            parts: list[dict[str, Any]] = [{"text": item.text}] if item.text.strip() else []
            for call in item.calls:
                part: dict[str, Any] = {
                    "functionCall": {"name": call.name, "args": parse_object(call.arguments)}
                }
                signature = signatures.get(call.id)
                if signature:
                    part["thoughtSignature"] = signature
                parts.append(part)
            push("model", parts)
            push(
                "user",
                [
                    {"functionResponse": {"name": call.name, "response": {"result": text}}}
                    for call, text in zip(item.calls, item.results, strict=True)
                ],
            )

    if not contents or contents[0]["role"] != "user":
        contents.insert(0, {"role": "user", "parts": [{"text": CONTINUE_TEXT}]})
    if contents[-1]["role"] != "user":  # 多轮请求必须以用户内容或函数结果结尾
        contents.append({"role": "user", "parts": [{"text": CONTINUE_TEXT}]})
    if skip_missing_signatures:
        _fill_missing_signatures(contents)
    return system, contents


def _fill_missing_signatures(contents: list[dict[str, Any]]) -> None:
    """给当前回合里缺签名的步骤补上跳过校验的占位值。

    当前回合从最近一条“纯粹的”用户内容（不含函数结果）之后算起；每个 model 内容是一步，
    只有这一步的第一个 functionCall 需要签名——并行调用时模型也只给第一个签名。
    """
    start = 0
    for index, content in enumerate(contents):
        if content["role"] == "user" and not any(
            "functionResponse" in part for part in content["parts"]
        ):
            start = index + 1
    for content in contents[start:]:
        if content["role"] != "model":
            continue
        first = next((part for part in content["parts"] if "functionCall" in part), None)
        if first is not None and "thoughtSignature" not in first:
            first["thoughtSignature"] = SKIP_SIGNATURE


def build_body(
    endpoint: Endpoint,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
    response_format: Mapping[str, Any] | None,
    state: dict[str, Any] | None,
) -> dict[str, Any]:
    """组装 streamGenerateContent 的请求体。"""
    specs = tool_specs(tools)
    system, contents = build_contents(
        messages,
        signatures=_signatures(state),
        skip_missing_signatures=_is_gemini_3_or_later(endpoint.model),
        keep_tools=bool(specs),
    )
    body: dict[str, Any] = {}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    body["contents"] = contents
    if specs:
        declarations: list[dict[str, Any]] = []
        for spec in specs:
            declaration: dict[str, Any] = {"name": spec.name, "description": spec.description}
            if spec.parameters:
                declaration["parametersJsonSchema"] = spec.parameters
            declarations.append(declaration)
        body["tools"] = [{"functionDeclarations": declarations}]

    config: dict[str, Any] = {}
    if endpoint.max_output_tokens:
        config["maxOutputTokens"] = endpoint.max_output_tokens
    kind = response_format.get("type") if response_format else None
    if kind in ("json_object", "json_schema"):
        config["responseMimeType"] = "application/json"
    if kind == "json_schema" and response_format:
        spec = response_format.get("json_schema")
        schema = spec.get("schema") if isinstance(spec, Mapping) else None
        if isinstance(schema, Mapping):
            config["responseJsonSchema"] = dict(schema)
    thinking = _thinking_config(
        endpoint.model,
        reasoning_effort(endpoint),
        off_value=endpoint.reasoning_off_value,
    )
    if thinking is not None:
        config["thinkingConfig"] = thinking
    if config:
        body["generationConfig"] = config
    return body


class Parser:
    """streamGenerateContent（alt=sse）的解析器：每条 data 是一个 GenerateContentResponse。"""

    def __init__(self, endpoint: Endpoint, state: dict[str, Any] | None) -> None:
        self._turn = TurnCollector()
        self._signatures = _signatures(state)
        self._calls: list[tuple[str, str, str]] = []
        self._call_ids: set[str] = set()
        self._usage: dict[str, Any] | None = None
        self._finish_reason = ""
        self._finish_message = ""
        self.done = False  # 这个协议没有结束事件，一直读到流关闭

    def feed(self, event: str, data: Any) -> list[StreamEvent]:
        """处理一条 data，返回要交给上层的增量。"""
        events: list[StreamEvent] = []
        for chunk in data if isinstance(data, list) else [data]:
            if isinstance(chunk, dict):
                events.extend(self._chunk(chunk))
        return events

    def _chunk(self, chunk: dict[str, Any]) -> list[StreamEvent]:
        error = chunk.get("error")
        if error:
            raise self._error(error)
        self._turn.note_model(chunk.get("modelVersion"))
        feedback = chunk.get("promptFeedback")
        if isinstance(feedback, dict) and feedback.get("blockReason"):
            raise ProtocolStreamError(f"请求被拦截：{feedback['blockReason']}")
        if isinstance(chunk.get("usageMetadata"), dict):
            self._usage = chunk["usageMetadata"]  # 每块都可能带，以最后一次为准

        events: list[StreamEvent] = []
        candidates = chunk.get("candidates")
        candidate = candidates[0] if isinstance(candidates, list) and candidates else None
        if not isinstance(candidate, dict):
            return events
        if isinstance(candidate.get("finishReason"), str):
            self._finish_reason = candidate["finishReason"]
        if isinstance(candidate.get("finishMessage"), str):
            self._finish_message = candidate["finishMessage"]
        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            call = part.get("functionCall")
            if isinstance(call, dict):
                self._add_call(call, part.get("thoughtSignature"))
                marker = self._turn.tool_started(len(self._calls) - 1)
                if marker is not None:
                    events.append(marker)
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                if part.get("thought") is True:
                    events.append(self._turn.reasoning(text))
                else:
                    events.append(self._turn.text(text))
        return events

    def _add_call(self, call: dict[str, Any], signature: Any) -> None:
        """记下一个完整的函数调用；带思考签名时按调用 id 存进 state，下一轮请求要原样带回。"""
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id or call_id in self._call_ids:
            call_id = f"call_{uuid.uuid4().hex[:12]}"
        self._call_ids.add(call_id)
        args = call.get("args")
        arguments = json.dumps(
            args if isinstance(args, dict) else {}, ensure_ascii=False, separators=(",", ":")
        )
        self._calls.append((call_id, str(call.get("name") or ""), arguments))
        if isinstance(signature, str) and signature:
            self._signatures[call_id] = signature

    def _error(self, error: Any) -> ProtocolStreamError:
        """流里的 error 对象 → 异常；code 是 HTTP 状态码时带上。"""
        message = ""
        status: int | None = None
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("status") or "")
            code = error.get("code")
            if isinstance(code, int) and not isinstance(code, bool) and 400 <= code < 600:
                status = code
        elif isinstance(error, str):
            message = error
        return ProtocolStreamError(f"API 流式响应出错：{message or '未知错误'}", status_code=status)

    def finish(self) -> TurnComplete:
        """流结束：返回拼装好的回复；被拦截而什么都没生成时抛异常。"""
        if (
            not self._turn.has_text
            and not self._calls
            and self._finish_reason not in _NORMAL_FINISH
        ):
            detail = f"finishReason: {self._finish_reason}"
            if self._finish_message:
                detail += f"，{self._finish_message}"
            raise ProtocolStreamError(f"模型没有返回内容（{detail}）")
        if self._usage is not None:
            usage = self._usage
            prompt = as_int(usage.get("promptTokenCount"))
            thoughts = as_int(usage.get("thoughtsTokenCount"))
            completion = as_int(usage.get("candidatesTokenCount")) + thoughts
            self._turn.set_usage(
                prompt=prompt,
                completion=completion,
                total=as_int(usage.get("totalTokenCount")) or prompt + completion,
                cached=as_int(usage.get("cachedContentTokenCount")),
                reasoning=thoughts,
                cache_reported=usage.get("cachedContentTokenCount") is not None,
            )
        return self._turn.complete(self._calls, finish_reason=self._finish_reason or None)
