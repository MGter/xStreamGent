"""Anthropic Messages API 适配：把会话写成 Messages 请求，解析它的流式事件。"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from xsgent.protocols._base import (
    THINKING_BUDGETS,
    Endpoint,
    ProtocolError,
    ProtocolStreamError,
    reasoning_effort,
)
from xsgent.protocols._convert import (
    CONTINUE_TEXT,
    ERROR_PREFIX,
    AssistantItem,
    ImagePart,
    NoteItem,
    TextPart,
    TurnCollector,
    UniqueIds,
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

_log = logging.getLogger(__name__)

# 没有配置输出上限时的 max_tokens（这个字段必填）。取一个各家兼容网关和旧模型都接受的值；
# 新模型的上限高得多，需要长输出时由调用方通过 Endpoint.max_output_tokens 指定。
DEFAULT_MAX_TOKENS = 8192

# 开启思考时 max_tokens 至少要比思考预算多出这么多，留给正文和工具调用
_ANSWER_HEADROOM = 8192

# state 里保存思考块的键：一轮回复的第一个工具调用 id → 这一轮的思考块列表（原样回传用）
STATE_THINKING = "anthropic.thinking_blocks"

_THINKING_TYPES = ("thinking", "redacted_thinking")
_CACHE_CONTROL = {"type": "ephemeral"}
_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

# 模型 id 里的系列与版本：claude-opus-4-7 → (opus, 4, 7)，claude-sonnet-5 → (sonnet, 5, 0)。
# 末尾的日期（claude-sonnet-4-20250514）不算小版本。
_CLAUDE_MODEL = re.compile(r"claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:[-.](\d{1,2})(?!\d))?")

# 自适应思考用 output_config.effort 表达强度；它没有 minimal 这一档
_ADAPTIVE_EFFORT = {
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "ultra": "max",
    "persistent": "max",
}

# 流里的 error 事件没有 HTTP 状态码，按错误类型补上对应的状态码，方便上层判断能否重试
_ERROR_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "billing_error": 402,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}


def _claude_version(model: str) -> tuple[str, tuple[int, int]] | None:
    """从模型 id 里认出 Claude 的系列和版本；认不出（别家模型、旧式命名）返回 None。"""
    match = _CLAUDE_MODEL.search(model.lower())
    if match is None:
        return None
    return match.group(1), (int(match.group(2)), int(match.group(3) or 0))


def uses_adaptive_thinking(model: str) -> bool:
    """这个模型是否只接受自适应思考。

    Opus 4.7、Sonnet 5、Haiku 5 起以及 Fable / Mythos 不再接受带 budget_tokens 的写法
    （直接 400），思考强度改用 ``thinking: {"type": "adaptive"}`` 加 ``output_config.effort``
    表达。更早的 Claude 和各家 Anthropic 兼容网关仍然用预算的写法。
    """
    parsed = _claude_version(model)
    if parsed is None:
        return False
    family, version = parsed
    if family == "opus":
        return version >= (4, 7)
    if family in ("sonnet", "haiku"):
        return version >= (5, 0)
    return True  # fable、mythos


def _can_disable_thinking(model: str) -> bool:
    """自适应思考的模型里，Fable / Mythos 以及 5.5 起的 Opus、Sonnet 不接受关闭思考。"""
    parsed = _claude_version(model)
    if parsed is None:
        return True
    family, version = parsed
    if family in ("fable", "mythos"):
        return False
    return not (family in ("opus", "sonnet") and version >= (5, 5))


def _thinking_store(state: dict[str, Any] | None) -> dict[str, Any]:
    """取出（必要时创建）state 里保存思考块的表；没有 state 时给一个用完即弃的空表。"""
    if state is None:
        return {}
    store = state.get(STATE_THINKING)
    if not isinstance(store, dict):
        store = {}
        state[STATE_THINKING] = store
    return store


def _text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _user_block(part: TextPart | ImagePart) -> dict[str, Any]:
    """用户消息的一段 → 内容块；图片按 base64 或 URL 两种来源发送。"""
    if isinstance(part, TextPart):
        return _text_block(part.text)
    data = parse_data_uri(part.url)
    if data is not None:
        media_type, payload = data
        source: dict[str, Any] = {"type": "base64", "media_type": media_type, "data": payload}
        return {"type": "image", "source": source}
    if part.url.lower().startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": part.url}}
    return _text_block(f"[图片：{part.url}]")


def _result_block(tool_use_id: str, text: str) -> dict[str, Any]:
    """一条工具结果；xsgent 的工具用“错误：”开头表示失败，对应 is_error。"""
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id}
    if text.strip():  # 没有输出时按文档省略 content，而不是发一个空文本
        block["content"] = text
    if text.startswith(ERROR_PREFIX):
        block["is_error"] = True
    return block


def _stored_thinking(store: Mapping[str, Any], item: AssistantItem) -> list[dict[str, Any]]:
    """这条助手消息当初带的思考块（按它第一个工具调用的 id 保存）；没有则为空。"""
    if not item.calls:
        return []
    stored = store.get(item.calls[0].id)
    if not isinstance(stored, list):
        return []
    return [dict(block) for block in stored if isinstance(block, dict)]



def should_attach_cache_breakpoint(
    system: str,
    converted_messages: Sequence[Mapping[str, Any]],
    *,
    gate: str = "always",
    min_chars: int = 4096,
) -> bool:
    """Decide whether to attach explicit Anthropic cache_control breakpoints.

    Default gate="always" preserves legacy behavior verbatim.
    min_chars_gated tests omitting cache-control on short requests, not measured ROI.
    """
    if gate != "min_chars_gated":
        return True
    total_chars = len(system)
    for msg in converted_messages:
        blocks = msg.get("content")
        if isinstance(blocks, str):
            total_chars += len(blocks)
        elif isinstance(blocks, list):
            for block in blocks:
                if not isinstance(block, Mapping):
                    continue
                for field_name in ("text", "content"):
                    val = block.get(field_name)
                    if isinstance(val, str):
                        total_chars += len(val)
    return total_chars >= max(0, min_chars)


def build_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    keep_tools: bool = True,
    thinking: Mapping[str, Any] | None = None,
    attach_cache_control: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """会话 →（system 文本, Messages 接口的 messages 数组）。

    Messages 接口的要求都在这里满足：以用户消息开头和结尾、相邻同角色消息合并、
    每个 tool_use 在下一条用户消息里都有 tool_result（且排在该消息最前面）、
    没有空的文本块或空消息、工具调用 id 只含字母数字下划线和连字符且不重复。
    thinking 是保存下来的思考块（见 STATE_THINKING），原样放回对应助手消息的最前面。
    """
    system, items = split_conversation(messages, keep_tools=keep_tools)
    store = thinking or {}
    ids = UniqueIds(pattern=r"[^a-zA-Z0-9_-]")
    out: list[dict[str, Any]] = []

    def push(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})

    for item in items:
        if isinstance(item, UserItem):
            push("user", [_user_block(part) for part in item.parts])
        elif isinstance(item, NoteItem):
            push("user", [_text_block(reminder(item.text))])
        elif isinstance(item, AssistantItem):
            blocks = _stored_thinking(store, item)
            if blocks and out and out[-1]["role"] == "assistant":
                # 思考块必须排在它那条助手消息的最前面：上一条也是助手消息时不能合并，
                # 补上当初请求里就有的那句用户消息把两者隔开
                out.append({"role": "user", "content": [_text_block(CONTINUE_TEXT)]})
            if item.text.strip():
                blocks.append(_text_block(item.text))
            wire_ids = [ids.assign(call.id) for call in item.calls]
            for wire_id, call in zip(wire_ids, item.calls, strict=True):
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": wire_id,
                        "name": call.name,
                        "input": parse_object(call.arguments),
                    }
                )
            push("assistant", blocks)
            # 结果紧跟在调用后面；之后如果还有用户消息，会合并进同一条消息、排在结果后面
            push(
                "user",
                [
                    _result_block(wire_id, text)
                    for wire_id, text in zip(wire_ids, item.results, strict=True)
                ],
            )

    if not out or out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [_text_block(CONTINUE_TEXT)]})
    if out[-1]["role"] != "user":  # 现在的模型不接受以助手消息结尾（预填）
        out.append({"role": "user", "content": [_text_block(CONTINUE_TEXT)]})
    # 缓存断点打在最后一块上：下一轮请求的前缀与这次完全相同，可以整段命中
    if attach_cache_control:
        out[-1]["content"][-1]["cache_control"] = dict(_CACHE_CONTROL)
    return system, out


def _has_thinking(messages: Sequence[Mapping[str, Any]]) -> bool:
    """请求里有没有回放的思考块。"""
    return any(
        block.get("type") in _THINKING_TYPES for message in messages for block in message["content"]
    )


def _open_loop_lacks_thinking(messages: Sequence[Mapping[str, Any]]) -> bool:
    """还没结束的工具循环里，最后一条带工具调用的助手消息是否缺少思考块。

    工具循环从最近一条纯粹的用户消息（不含工具结果）之后算起。开着思考时，接口要求这一段
    里发起工具调用的助手消息带着当初的思考块；思考块丢了（state 不在了、换过模型）就只能
    这一次不开思考。
    """
    last_tool_turn: Mapping[str, Any] | None = None
    for message in messages:
        blocks = message["content"]
        if message["role"] == "user":
            if not any(block.get("type") == "tool_result" for block in blocks):
                last_tool_turn = None
        elif any(block.get("type") == "tool_use" for block in blocks):
            last_tool_turn = message
    if last_tool_turn is None:
        return False
    return last_tool_turn["content"][0].get("type") not in _THINKING_TYPES


def _reasoning_fields(
    model: str,
    effort: str | None,
    messages: Sequence[Mapping[str, Any]],
    off_value: str | None = None,
) -> tuple[dict[str, Any], int]:
    """思考强度 →（要并入请求体的字段, max_tokens 的下限）；没有配置强度时什么都不加。"""
    if effort is None:
        return {}, 0
    adaptive = uses_adaptive_thinking(model)
    if effort == "off":
        if off_value is not None:
            override = off_value.strip()
            if not override or override.lower() == "omit":
                return {}, 0
            if override.lower() in _ADAPTIVE_EFFORT:
                return {"output_config": {"effort": override.lower()}}, 0
            return {"thinking": {"type": override}}, 0
        if adaptive and not _can_disable_thinking(model):
            return {"output_config": {"effort": "low"}}, 0  # 关不掉思考：退到最低强度
        return {"thinking": {"type": "disabled"}}, 0
    budget = THINKING_BUDGETS[effort]
    fields: dict[str, Any] = {}
    if adaptive:
        fields["output_config"] = {"effort": _ADAPTIVE_EFFORT[effort]}
    if _open_loop_lacks_thinking(messages):
        return fields, 0
    if adaptive:
        # 这一代默认不返回思考内容，要求返回摘要，界面上才有思考过程可看
        fields["thinking"] = {"type": "adaptive", "display": "summarized"}
    else:
        fields["thinking"] = {"type": "enabled", "budget_tokens": budget}
    return fields, budget + _ANSWER_HEADROOM


def output_token_reserve(configured: int | None, effort: str | None) -> int:
    """Conservative floor matching build_body even before tool history conversion."""
    floor = THINKING_BUDGETS.get(effort or "", 0)
    return max(configured or DEFAULT_MAX_TOKENS, floor + _ANSWER_HEADROOM if floor else 0)


def build_body(
    endpoint: Endpoint,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
    response_format: Mapping[str, Any] | None,
    state: dict[str, Any] | None,
) -> dict[str, Any]:
    """组装 Messages 接口的请求体（response_format 在这个协议里用不上）。"""
    specs = tool_specs(tools)
    system, converted = build_messages(
        messages,
        keep_tools=bool(specs),
        thinking=_thinking_store(state),
        attach_cache_control=False,
    )
    attach_cache = should_attach_cache_breakpoint(
        system,
        converted,
        gate=endpoint.cache_write_gate,
        min_chars=endpoint.cache_write_min_chars,
    )
    if attach_cache and converted and converted[-1].get("content"):
        converted[-1]["content"][-1]["cache_control"] = dict(_CACHE_CONTROL)
    fields, floor = _reasoning_fields(
        endpoint.model,
        reasoning_effort(endpoint),
        converted,
        off_value=endpoint.reasoning_off_value,
    )
    body: dict[str, Any] = {
        "model": endpoint.model,
        "max_tokens": max(endpoint.max_output_tokens or DEFAULT_MAX_TOKENS, floor),
        "stream": True,
    }
    if system:
        # 工具定义排在 system 之前渲染，这个断点把两者一起缓存
        sys_block: dict[str, Any] = {"type": "text", "text": system}
        if attach_cache:
            sys_block["cache_control"] = dict(_CACHE_CONTROL)
        body["system"] = [sys_block]
    body["messages"] = converted
    if specs:
        body["tools"] = [
            {
                "name": spec.name,
                "description": spec.description,
                "input_schema": spec.parameters or _EMPTY_SCHEMA,
            }
            for spec in specs
        ]
    body.update(fields)
    return body


def recover(state: dict[str, Any] | None, body: Mapping[str, Any], error: ProtocolError) -> bool:
    """请求被 400 拒绝、而请求里回放过思考块时：丢掉保存的思考块，返回 True 让上层重发一次。

    新一代模型的思考块签名绑定了它之前的全部历史，历史一旦被压缩或裁剪，旧的思考块就会
    被拒收（重发同样的请求只会再失败一次）。去掉思考块后请求是合法的，只是模型少了之前的
    思考过程。400 的原因与思考块无关时，重发仍会失败，照常报错。
    """
    if error.status_code != 400 or state is None:
        return False
    store = state.get(STATE_THINKING)
    if not isinstance(store, dict) or not store or not _has_thinking(body.get("messages", ())):
        return False
    store.clear()
    return True


@dataclass
class _ToolUse:
    """流里一个拼装中的 tool_use 块。"""

    id: str
    name: str
    initial: Any = None  # content_block_start 里带的 input（正常为空对象）
    fragments: list[str] = field(default_factory=list)  # input_json_delta 的各个片段

    def arguments(self) -> str:
        if self.fragments:
            return "".join(self.fragments)
        if isinstance(self.initial, dict) and self.initial:  # 有的网关不发增量，一次给全
            return json.dumps(self.initial, ensure_ascii=False)
        return "{}"


@dataclass
class _Thinking:
    """流里一个拼装中的思考块；下一轮请求要原样带回，所以连签名一起留着。"""

    text: list[str] = field(default_factory=list)
    signature: list[str] = field(default_factory=list)
    redacted: Any = None  # redacted_thinking 块的 data；普通思考块为 None

    def block(self) -> dict[str, Any] | None:
        """还原成请求里的内容块；既没有内容也没有签名的空块返回 None。"""
        if self.redacted is not None:
            return {"type": "redacted_thinking", "data": self.redacted}
        text, signature = "".join(self.text), "".join(self.signature)
        if not text and not signature:
            return None
        return {"type": "thinking", "thinking": text, "signature": signature}


class Parser:
    """Messages 流式事件的解析器：逐条喂入事件，结束时取完整回复。"""

    def __init__(self, endpoint: Endpoint, state: dict[str, Any] | None) -> None:
        self._turn = TurnCollector()
        self._store = _thinking_store(state)
        self._tools: dict[int, _ToolUse] = {}  # 内容块下标 → 工具调用
        self._thinking: dict[int, _Thinking] = {}  # 内容块下标 → 思考块
        self._usage: dict[str, int] = {}
        self._cache_creation_5m: int | None = None
        self._cache_creation_1h: int | None = None
        self._stop_reason = ""
        self._stop_details: Any = None
        self.done = False  # 收到 message_stop 后为 True，不必再读流

    def feed(self, event: str, data: Any) -> list[StreamEvent]:
        """处理一条事件，返回要交给上层的增量；看不懂的事件直接忽略。"""
        if not isinstance(data, dict):
            return []
        kind = data.get("type") or event
        if kind == "error" or (not kind and "error" in data):
            raise self._error(data.get("error"))
        if kind == "message_start":
            message = data.get("message")
            if isinstance(message, dict):
                self._turn.note_model(message.get("model"))
                self._add_usage(message.get("usage"))
        elif kind == "content_block_start":
            return self._block_start(data)
        elif kind == "content_block_delta":
            return self._block_delta(data)
        elif kind == "message_delta":
            self._add_usage(data.get("usage"))
            delta = data.get("delta")
            if isinstance(delta, dict):
                if isinstance(delta.get("stop_reason"), str):
                    self._stop_reason = delta["stop_reason"]
                details = delta.get("stop_details") or data.get("stop_details")
                if details is not None:
                    self._stop_details = details
        elif kind == "message_stop":
            self.done = True
        return []  # ping、content_block_stop 和以后新增的事件都不需要处理

    def _block_start(self, data: dict[str, Any]) -> list[StreamEvent]:
        block = data.get("content_block")
        if not isinstance(block, dict):
            return []
        kind = block.get("type")
        index = as_int(data.get("index"))
        if kind == "tool_use":
            self._tools[index] = _ToolUse(
                id=str(block.get("id") or f"call_{index}"),
                name=str(block.get("name") or ""),
                initial=block.get("input"),
            )
            marker = self._turn.tool_started(index)
            if marker is not None:
                return [marker]
        elif kind == "text" and isinstance(block.get("text"), str) and block["text"]:
            return [self._turn.text(block["text"])]
        elif kind == "thinking":
            thinking = self._thinking[index] = _Thinking()
            if isinstance(block.get("signature"), str) and block["signature"]:
                thinking.signature.append(block["signature"])
            if isinstance(block.get("thinking"), str) and block["thinking"]:
                thinking.text.append(block["thinking"])
                return [self._turn.reasoning(block["thinking"])]
        elif kind == "redacted_thinking":
            self._thinking[index] = _Thinking(redacted=block.get("data") or "")
        return []

    def _block_delta(self, data: dict[str, Any]) -> list[StreamEvent]:
        delta = data.get("delta")
        if not isinstance(delta, dict):
            return []
        kind = delta.get("type")
        index = as_int(data.get("index"))
        if kind == "text_delta":
            text = delta.get("text")
            if isinstance(text, str) and text:
                return [self._turn.text(text)]
        elif kind == "thinking_delta":
            # 不返回思考内容时服务端会发空的 thinking_delta 保活，不产生事件
            text = delta.get("thinking")
            if isinstance(text, str) and text:
                self._thinking.setdefault(index, _Thinking()).text.append(text)
                return [self._turn.reasoning(text)]
        elif kind == "signature_delta":
            signature = delta.get("signature")
            if isinstance(signature, str):
                self._thinking.setdefault(index, _Thinking()).signature.append(signature)
        elif kind == "input_json_delta":
            tool = self._tools.get(index)
            partial = delta.get("partial_json")
            if tool is not None and isinstance(partial, str):
                tool.fragments.append(partial)
                marker = self._turn.tool_started(index)
                if marker is not None:
                    return [marker]
        return []

    def _add_usage(self, usage: Any) -> None:
        """合并用量：message_start 给输入侧，message_delta 给（累计的）输出侧。"""
        if not isinstance(usage, dict):
            return
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                self._usage[key] = value
        creation = usage.get("cache_creation")
        if isinstance(creation, dict):
            v5m = creation.get("ephemeral_5m_input_tokens")
            if isinstance(v5m, int) and not isinstance(v5m, bool):
                self._cache_creation_5m = v5m
            v1h = creation.get("ephemeral_1h_input_tokens")
            if isinstance(v1h, int) and not isinstance(v1h, bool):
                self._cache_creation_1h = v1h

    def _error(self, error: Any) -> ProtocolStreamError:
        """流里的 error 事件 → 异常；按错误类型补上状态码。"""
        kind = ""
        message = ""
        if isinstance(error, dict):
            kind = str(error.get("type") or "")
            message = str(error.get("message") or "")
        elif isinstance(error, str):
            message = error
        detail = "：".join(part for part in (kind, message) if part) or "未知错误"
        return ProtocolStreamError(
            f"API 流式响应出错：{detail}", status_code=_ERROR_STATUS.get(kind)
        )

    def finish(self) -> TurnComplete:
        """流结束：返回拼装好的回复；模型拒绝回答时抛异常。"""
        if self._stop_reason == "refusal":
            # 拒绝时已经流出的内容不完整，工具调用也可能被截断，不能当作正常回复使用
            detail = ""
            if isinstance(self._stop_details, dict):
                detail = str(
                    self._stop_details.get("explanation")
                    or self._stop_details.get("category")
                    or ""
                )
            message = "模型拒绝了这次请求（stop_reason: refusal）"
            raise ProtocolStreamError(f"{message}：{detail}" if detail else message)
        if self._stop_reason == "max_tokens":
            _log.warning("回复达到 max_tokens 上限被截断；工具调用的参数可能不完整")
        if self._usage:
            has_cache_field = "cache_read_input_tokens" in self._usage
            cache_read = self._usage.get("cache_read_input_tokens", 0)
            has_cache_write = "cache_creation_input_tokens" in self._usage
            cache_write = (
                self._usage.get("cache_creation_input_tokens") if has_cache_write else None
            )
            if (
                cache_write is None
                and (self._cache_creation_5m is not None or self._cache_creation_1h is not None)
            ):
                cache_write = (self._cache_creation_5m or 0) + (self._cache_creation_1h or 0)
            self._turn.set_usage(
                prompt=self._usage.get("input_tokens", 0)
                + cache_read
                + (cache_write or 0),
                completion=self._usage.get("output_tokens", 0),
                cached=cache_read,
                cache_reported=has_cache_field,
                cache_write=cache_write,
                cache_write_5m=self._cache_creation_5m,
                cache_write_1h=self._cache_creation_1h,
            )
        tools = [self._tools[index] for index in sorted(self._tools)]  # 按内容块的先后
        self._remember_thinking(tools)
        return self._turn.complete(
            [(tool.id, tool.name, tool.arguments()) for tool in tools],
            finish_reason=self._stop_reason or None,
        )

    def _remember_thinking(self, tools: list[_ToolUse]) -> None:
        """这一轮发起了工具调用时，把它的思考块按第一个调用的 id 存进 state。

        工具结果回来之后的下一个请求必须把这些思考块原样带回；没有工具调用的回复用不着。
        """
        if not tools:
            return
        blocks = [
            block
            for index in sorted(self._thinking)
            if (block := self._thinking[index].block()) is not None
        ]
        if blocks:
            self._store[tools[0].id] = blocks
