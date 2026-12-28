"""OpenAI Responses API 适配：请求构造与流式事件解析。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from xsgent.protocols._base import Endpoint, ProtocolStreamError, reasoning_effort
from xsgent.protocols._convert import (
    CONTINUE_TEXT,
    AssistantItem,
    ImagePart,
    NoteItem,
    TextPart,
    TurnCollector,
    UniqueIds,
    UserItem,
    as_int,
    split_conversation,
    tool_specs,
)

if TYPE_CHECKING:
    from xsgent.llm import StreamEvent, TurnComplete

_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

# 思考强度里和 reasoning.effort 写法不同的两档；其余各档原样使用。
# 每个模型接受的取值不一样，不认识的取值由服务端用 400 说明。
_EFFORT_NAMES = {"off": "none", "max": "xhigh"}

# 流里的错误只有错误码，没有 HTTP 状态码；能重试的几种补上对应的状态码
_ERROR_STATUS = {
    "rate_limit_exceeded": 429,
    "server_error": 500,
    "server_is_overloaded": 503,
    "slow_down": 503,
}


def _input_text(text: str) -> dict[str, Any]:
    return {"type": "input_text", "text": text}


def _user_part(part: TextPart | ImagePart) -> dict[str, Any]:
    """用户消息的一段 → input_text / input_image（data URI 和网址都直接放进 image_url）。"""
    if isinstance(part, TextPart):
        return _input_text(part.text)
    return {"type": "input_image", "image_url": part.url}


def build_input(
    messages: Sequence[Mapping[str, Any]], *, keep_tools: bool = True
) -> tuple[str, list[dict[str, Any]]]:
    """会话 →（instructions 文本, input 条目列表）。

    工具调用写成 function_call 条目，只带 call_id、不带 id：store 为 false 时带上 id，
    服务端会要求同时提供与之配对的 reasoning 条目。
    """
    instructions, items = split_conversation(messages, keep_tools=keep_tools)
    ids = UniqueIds()
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, UserItem):
            out.append({"role": "user", "content": [_user_part(part) for part in item.parts]})
        elif isinstance(item, NoteItem):
            out.append({"role": "system", "content": [_input_text(item.text)]})
        elif isinstance(item, AssistantItem):
            if item.text.strip():
                content = [{"type": "output_text", "text": item.text}]
                out.append({"role": "assistant", "content": content})
            call_ids = [ids.assign(call.id) for call in item.calls]
            for call_id, call in zip(call_ids, item.calls, strict=True):
                out.append(
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": call.name,
                        "arguments": call.arguments or "{}",
                    }
                )
            for call_id, text in zip(call_ids, item.results, strict=True):
                out.append({"type": "function_call_output", "call_id": call_id, "output": text})
    if not out:  # 只有 system 提示词的请求：input 不能为空
        out.append({"role": "user", "content": [_input_text(CONTINUE_TEXT)]})
    return instructions, out


def _text_format(response_format: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Chat Completions 的 response_format → Responses 的 text.format。"""
    kind = response_format.get("type") if response_format else None
    if kind == "json_object":
        return {"type": "json_object"}
    if kind != "json_schema" or not response_format:
        return None
    spec = response_format.get("json_schema")
    if not isinstance(spec, Mapping) or not isinstance(spec.get("schema"), Mapping):
        return None
    result: dict[str, Any] = {
        "type": "json_schema",
        "name": str(spec.get("name") or "response"),
        "schema": dict(spec["schema"]),
    }
    if isinstance(spec.get("strict"), bool):
        result["strict"] = spec["strict"]
    return result


def build_body(
    endpoint: Endpoint,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
    response_format: Mapping[str, Any] | None,
    state: dict[str, Any] | None,
) -> dict[str, Any]:
    """组装 Responses 接口的请求体（state 在这个协议里用不上）。"""
    specs = tool_specs(tools)
    instructions, items = build_input(messages, keep_tools=bool(specs))
    body: dict[str, Any] = {
        "model": endpoint.model,
        "input": items,
        "stream": True,
        "store": False,  # 会话由 xsgent 自己保存，每次都发完整历史
    }
    if instructions:
        body["instructions"] = instructions
    if specs:
        body["tools"] = [
            {
                "type": "function",
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters or _EMPTY_SCHEMA,
                "strict": False,
            }
            for spec in specs
        ]
    if endpoint.max_output_tokens:
        body["max_output_tokens"] = endpoint.max_output_tokens
    effort = reasoning_effort(endpoint)
    if effort is not None:
        if effort == "off" and endpoint.reasoning_off_value is not None:
            override = endpoint.reasoning_off_value.strip()
            if override and override.lower() != "omit":
                body["reasoning"] = {"effort": override}
        else:
            body["reasoning"] = {"effort": _EFFORT_NAMES.get(effort, effort)}
    text_format = _text_format(response_format)
    if text_format is not None:
        body["text"] = {"format": text_format}
    return body


@dataclass
class _Call:
    """流里一个拼装中的函数调用。"""

    call_id: str = ""
    name: str = ""
    fragments: list[str] = field(default_factory=list)  # 参数增量
    final: str | None = None  # output_item.done 给出的完整参数，优先于增量

    def arguments(self) -> str:
        return self.final if self.final is not None else "".join(self.fragments)


class Parser:
    """Responses 流式事件的解析器。"""

    def __init__(self, endpoint: Endpoint, state: dict[str, Any] | None) -> None:
        self._turn = TurnCollector()
        self._calls: dict[int, _Call] = {}  # output_index → 函数调用
        self._status = ""
        self._incomplete_reason = ""
        self.done = False  # 收到 response.completed 后为 True

    def feed(self, event: str, data: Any) -> list[StreamEvent]:
        """处理一条事件，返回要交给上层的增量；看不懂的事件直接忽略。"""
        if not isinstance(data, dict):
            return []
        kind = data.get("type") or event
        if isinstance(response := data.get("response"), dict):
            self._turn.note_model(response.get("model"))
        if kind == "error" or (not kind and "error" in data):
            raise self._error(data.get("error") if "error" in data else data)
        if kind in ("response.failed", "response.incomplete"):
            raise self._unfinished(kind, data.get("response"))
        delta = data.get("delta")
        if kind in ("response.output_text.delta", "response.refusal.delta"):
            # 拒绝回答的说明也是给用户看的回复，和正文一样处理
            if isinstance(delta, str) and delta:
                return [self._turn.text(delta)]
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            if isinstance(delta, str) and delta:
                return [self._turn.reasoning(delta)]
        elif kind == "response.reasoning_summary_part.added":
            if as_int(data.get("summary_index")) > 0:  # 摘要分成几段到达，段与段之间空一行
                return [self._turn.reasoning("\n\n")]
        elif kind == "response.output_item.added":
            self._item(data, final=False)
            item = data.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                marker = self._turn.tool_started(as_int(data.get("output_index")))
                if marker is not None:
                    return [marker]
        elif kind == "response.function_call_arguments.delta":
            if isinstance(delta, str):
                self._call(data).fragments.append(delta)
                marker = self._turn.tool_started(as_int(data.get("output_index")))
                if marker is not None:
                    return [marker]
        elif kind == "response.output_item.done":
            self._item(data, final=True)
        elif kind == "response.completed":
            self.done = True
            return self._completed(data.get("response"))
        return []

    def _call(self, data: dict[str, Any]) -> _Call:
        return self._calls.setdefault(as_int(data.get("output_index")), _Call())

    def _item(self, data: dict[str, Any], *, final: bool) -> None:
        """output_item.added / done：记下函数调用的 call_id 和名字，done 时还有完整参数。"""
        item = data.get("item")
        if not isinstance(item, dict) or item.get("type") != "function_call":
            return
        call = self._call(data)
        self._fill(call, item, final=final)

    @staticmethod
    def _fill(call: _Call, item: dict[str, Any], *, final: bool) -> None:
        if isinstance(item.get("call_id"), str) and item["call_id"]:
            call.call_id = item["call_id"]
        if isinstance(item.get("name"), str) and item["name"]:
            call.name = item["name"]
        if final and isinstance(item.get("arguments"), str):
            call.final = item["arguments"]

    def _completed(self, response: Any) -> list[StreamEvent]:
        """response.completed：取用量；流里没出现过的正文和函数调用从完整响应里补。"""
        if not isinstance(response, dict):
            self._status = self._status or "completed"
            return []
        status = response.get("status")
        if isinstance(status, str) and status:
            self._status = status
        elif not self._status:
            self._status = "completed"
        incomplete_reason = _nested(response, "incomplete_details", "reason")
        if isinstance(incomplete_reason, str) and incomplete_reason:
            self._incomplete_reason = incomplete_reason
        usage = response.get("usage")
        if isinstance(usage, dict):
            prompt = as_int(usage.get("input_tokens"))
            completion = as_int(usage.get("output_tokens"))
            raw_cached = _nested(usage, "input_tokens_details", "cached_tokens")
            self._turn.set_usage(
                prompt=prompt,
                completion=completion,
                total=as_int(usage.get("total_tokens")) or prompt + completion,
                cached=as_int(raw_cached),
                reasoning=as_int(_nested(usage, "output_tokens_details", "reasoning_tokens")),
                cache_reported=raw_cached is not None,
            )
        events: list[StreamEvent] = []
        output = response.get("output")
        texts: list[str] = []
        known = {call.call_id for call in self._calls.values() if call.call_id}
        for index, item in enumerate(output if isinstance(output, list) else []):
            if not isinstance(item, dict):
                continue
            if item.get("type") == "function_call":
                if index not in self._calls and item.get("call_id") not in known:
                    call = _Call()
                    self._fill(call, item, final=True)
                    self._calls[index] = call
            elif item.get("type") == "message":
                content = item.get("content")
                for part in content if isinstance(content, list) else []:
                    if isinstance(part, dict) and part.get("type") == "output_text":
                        text = part.get("text")
                        if isinstance(text, str):
                            texts.append(text)
        if not self._turn.has_text and "".join(texts):
            events.append(self._turn.text("".join(texts)))  # 上层靠增量事件显示正文
        return events

    def _error(self, error: Any) -> ProtocolStreamError:
        """error 事件 → 异常。"""
        code = ""
        message = ""
        if isinstance(error, dict):
            code = str(error.get("code") or error.get("type") or "")
            message = str(error.get("message") or "")
        elif isinstance(error, str):
            message = error
        return ProtocolStreamError(
            f"API 流式响应出错：{message or code or '未知错误'}",
            status_code=_ERROR_STATUS.get(code),
        )

    def _unfinished(self, kind: str, response: Any) -> ProtocolStreamError:
        """response.failed / response.incomplete → 异常。"""
        response = response if isinstance(response, dict) else {}
        if kind == "response.failed":
            return self._error(response.get("error"))
        reason = _nested(response, "incomplete_details", "reason")
        return ProtocolStreamError(f"回复没有完成：{reason or '原因未知'}")

    def finish(self) -> TurnComplete:
        """流结束：按 output_index 的顺序给出函数调用。"""
        calls = [self._calls[index] for index in sorted(self._calls)]
        if self._incomplete_reason:
            finish_reason: str | None = self._incomplete_reason
        elif self._status == "completed":
            finish_reason = "tool_calls" if calls else "stop"
        elif self._status:
            finish_reason = self._status
        else:
            finish_reason = None
        return self._turn.complete(
            [
                (call.call_id or f"call_{uuid.uuid4().hex[:12]}", call.name, call.arguments())
                for call in calls
            ],
            finish_reason=finish_reason,
        )


def _nested(data: Mapping[str, Any], outer: str, inner: str) -> Any:
    """取 data[outer][inner]；中间不是对象时返回 None。"""
    value = data.get(outer)
    return value.get(inner) if isinstance(value, dict) else None
