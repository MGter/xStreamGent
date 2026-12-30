"""OpenAI Chat Completions 形状的会话 → 与协议无关的中间表示，以及一轮回复的收集器。

会话在 xsgent 里一律按 Chat Completions 的形状保存。三个适配器共用这里的整理逻辑：
拆出开头的 system、把工具调用和工具结果配对（缺的补占位、对不上号的降级成普通用户
文本），各适配器只负责把中间表示写成自己协议的字段。
"""

from __future__ import annotations

import base64
import io
import json
import re
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from xsgent.llm import ReasoningDelta, TextDelta, TokenUsage, ToolCallDelta, TurnComplete

CONTINUE_TEXT = "（继续）"  # 会话必须以用户消息开头（结尾）而实际不是时，补上的一句
MISSING_RESULT = "（没有记录到结果）"  # 工具调用没有对应结果时补的占位
ERROR_PREFIX = "错误："  # xsgent 的工具用这个前缀表示执行失败

_SYSTEM_ROLES = ("system", "developer")
_DATA_URI = re.compile(r"^data:([^;,]*)((?:;[^;,]*)*),(.*)$", re.DOTALL)

# 发送给模型的图片预处理默认上限（防止长截图/超大原图被自定义模型服务拒绝）
DEFAULT_IMAGE_MAX_DIM = 2048
DEFAULT_IMAGE_MAX_ASPECT = 8.0
DEFAULT_IMAGE_MAX_BYTES = 4 * 1024 * 1024


def probe_image_size(data: bytes) -> tuple[int, int] | None:
    """用标准库快速读取 PNG / JPEG / GIF / WebP 的 (width, height)，不依赖 Pillow。"""
    if len(data) < 24:
        return None
    # PNG: 8 字节签名 + length + "IHDR" + width(4) + height(4)
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return (width, height) if width > 0 and height > 0 else None
    # GIF: "GIF87a"/"GIF89a" + width(2 LE) + height(2 LE)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        width, height = struct.unpack("<HH", data[6:10])
        return (width, height) if width > 0 and height > 0 else None
    # JPEG: 扫描 SOF 段
    if data[:2] == b"\xff\xd8":
        index = 2
        length = len(data)
        while index + 9 <= length:
            if data[index] != 0xFF:
                break
            marker = data[index + 1]
            index += 2
            if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
                continue
            if index + 2 > length:
                break
            seg_len = struct.unpack(">H", data[index : index + 2])[0]
            if marker in (
                0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
            ):
                if index + 7 > length:
                    break
                height, width = struct.unpack(">HH", data[index + 3 : index + 7])
                return (width, height) if width > 0 and height > 0 else None
            if seg_len < 2:
                break
            index += seg_len
        return None
    # WebP: "RIFF" + size + "WEBP"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
            return (width, height)
        if chunk == b"VP8L" and len(data) >= 25:
            bits = struct.unpack("<I", data[21:25])[0]
            return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    return None


def needs_image_preprocessing(
    data: bytes,
    *,
    max_dim: int = DEFAULT_IMAGE_MAX_DIM,
    max_aspect_ratio: float = DEFAULT_IMAGE_MAX_ASPECT,
    max_bytes: int = DEFAULT_IMAGE_MAX_BYTES,
) -> bool:
    """判断图片是否过大、过长或长宽比极端（易被自定义多模态接口拒收）。"""
    if len(data) > max_bytes:
        return True
    size = probe_image_size(data)
    if size is None:
        return False
    width, height = size
    long_side = max(width, height)
    short_side = max(1, min(width, height))
    return long_side > max_dim or (long_side / short_side) > max_aspect_ratio


def normalize_image_data_uri(
    url: str,
    *,
    max_dim: int = DEFAULT_IMAGE_MAX_DIM,
    max_aspect_ratio: float = DEFAULT_IMAGE_MAX_ASPECT,
    max_bytes: int = DEFAULT_IMAGE_MAX_BYTES,
) -> str:
    """对超出尺寸/体积/长宽比的 data URI 图片做等比缩放与压缩；未装 Pillow 时原样透传。"""
    parsed = parse_data_uri(url)
    if parsed is None:
        return url
    _media_type, b64_payload = parsed
    try:
        raw = base64.b64decode(b64_payload, validate=False)
    except Exception:
        return url
    if not needs_image_preprocessing(
        raw, max_dim=max_dim, max_aspect_ratio=max_aspect_ratio, max_bytes=max_bytes
    ):
        return url
    try:
        from PIL import Image  # pyright: ignore[reportMissingImports]  # 可选依赖
    except ImportError:
        return url
    try:
        with Image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            if width <= 0 or height <= 0:
                return url
            # 极端长截图：若长宽比仍超过上限，先按安全上限裁掉超出部分或等比缩小
            long_side = max(width, height)
            scale = min(1.0, max_dim / long_side)
            if scale < 1.0:
                new_size = (max(1, int(width * scale)), max(1, int(height * scale)))
                img = img.resize(new_size, Image.Resampling.LANCZOS)
            # 统一转 RGB 以便 JPEG 高效压缩；保留小 PNG 的透明通道需求则优先 JPEG 兜底
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            for quality in (85, 72, 58, 45):
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality, optimize=True)
                encoded = buf.getvalue()
                if len(encoded) <= max_bytes:
                    new_b64 = base64.b64encode(encoded).decode("ascii")
                    return f"data:image/jpeg;base64,{new_b64}"
            # 仍超出体积时再做一轮尺寸减半
            half = (max(1, img.width // 2), max(1, img.height // 2))
            img = img.resize(half, Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=60, optimize=True)
            new_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:image/jpeg;base64,{new_b64}"
    except Exception:
        return url


@dataclass(frozen=True)
class TextPart:
    """用户消息里的一段文本。"""

    text: str


@dataclass(frozen=True)
class ImagePart:
    """用户消息里的一张图片；url 是 data URI 或 http(s) 地址。"""

    url: str


@dataclass(frozen=True)
class CallIn:
    """历史里的一次工具调用。"""

    id: str
    name: str
    arguments: str  # 原始 JSON 字符串


@dataclass(frozen=True)
class UserItem:
    """一条用户消息。"""

    parts: tuple[TextPart | ImagePart, ...]


@dataclass(frozen=True)
class NoteItem:
    """出现在对话中途的 system 消息。"""

    text: str


@dataclass(frozen=True)
class AssistantItem:
    """一条助手消息，连同它发起的工具调用各自的结果。

    results 与 calls 一一对应、顺序一致；历史里缺的结果已经用占位文本补上。
    """

    text: str
    calls: tuple[CallIn, ...] = ()
    results: tuple[str, ...] = ()


Item = UserItem | NoteItem | AssistantItem


@dataclass(frozen=True)
class ToolSpec:
    """一个工具的定义。"""

    name: str
    description: str
    parameters: dict[str, Any] | None  # JSON Schema；没有给时为 None


def content_text(content: Any) -> str:
    """消息的 content（字符串、分段列表或 None）里的全部文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, Sequence):
        return ""
    texts: list[str] = []
    for part in content:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, Mapping) and isinstance(part.get("text"), str):
            texts.append(part["text"])
    return "\n".join(texts)


def _user_parts(content: Any) -> tuple[TextPart | ImagePart, ...]:
    """用户消息的 content → 文本与图片分段；空白文本直接丢掉（有的接口拒收空文本）。"""
    if isinstance(content, str):
        return (TextPart(content),) if content.strip() else ()
    if not isinstance(content, Sequence):
        return ()
    parts: list[TextPart | ImagePart] = []
    for part in content:
        if isinstance(part, str):
            if part.strip():
                parts.append(TextPart(part))
            continue
        if not isinstance(part, Mapping):
            continue
        if part.get("type") == "image_url":
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, Mapping) else image
            if isinstance(url, str) and url.strip():
                parts.append(ImagePart(normalize_image_data_uri(url.strip())))
        elif isinstance(part.get("text"), str) and part["text"].strip():
            parts.append(TextPart(part["text"]))
    return tuple(parts)


def _calls(message: Mapping[str, Any]) -> tuple[CallIn, ...]:
    """助手消息里的 tool_calls；没有名字的调用无法回放，直接跳过。"""
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, str):
        return ()
    calls: list[CallIn] = []
    for raw in raw_calls:
        function = raw.get("function") if isinstance(raw, Mapping) else None
        if not isinstance(function, Mapping):
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        arguments = function.get("arguments")
        if not isinstance(arguments, str):  # 个别服务商直接给对象
            arguments = "" if arguments is None else json.dumps(arguments, ensure_ascii=False)
        calls.append(CallIn(id=str(raw.get("id") or ""), name=name, arguments=arguments))
    return tuple(calls)


def split_conversation(
    messages: Sequence[Mapping[str, Any]], *, keep_tools: bool = True
) -> tuple[str, list[Item]]:
    """把会话拆成（开头的 system 文本, 其余条目）。

    - 开头连续的 system 消息用空行连接成一段；之后再出现的 system 消息变成 NoteItem。
    - 助手消息后面紧跟的连续 tool 消息按 id 配给它的工具调用；没有结果的调用补占位，
      id 对不上的 tool 消息（包括出现在别处的）降级成普通的用户文本。
    - 不认识的角色直接跳过。
    - keep_tools 为 False（这次请求没有带工具定义）时，历史里的工具调用和结果改写成
      普通文本：Anthropic 会拒绝“消息里有工具块、请求里却没有 tools”的请求。
    """
    count = len(messages)
    index = 0
    system: list[str] = []
    while index < count and _role(messages[index]) in _SYSTEM_ROLES:
        text = content_text(messages[index].get("content"))
        if text.strip():
            system.append(text)
        index += 1

    items: list[Item] = []
    while index < count:
        message = messages[index]
        role = _role(message)
        index += 1
        if role in _SYSTEM_ROLES:
            text = content_text(message.get("content"))
            if text.strip():
                items.append(NoteItem(text))
        elif role == "user":
            parts = _user_parts(message.get("content"))
            if parts:
                items.append(UserItem(parts))
        elif role == "tool":  # 前面没有等它的工具调用
            _append_orphan(items, message)
        elif role == "assistant":
            text = content_text(message.get("content"))
            calls = _calls(message)
            answers: dict[int, str] = {}
            orphans: list[Mapping[str, Any]] = []
            while calls and index < count and _role(messages[index]) == "tool":
                result = messages[index]
                index += 1
                call_id = str(result.get("tool_call_id") or "")
                slot = next(
                    (
                        position
                        for position, call in enumerate(calls)
                        if call.id == call_id and position not in answers
                    ),
                    None,
                )
                if slot is None:
                    orphans.append(result)
                else:
                    answers[slot] = content_text(result.get("content"))
            results = tuple(answers.get(position, MISSING_RESULT) for position in range(len(calls)))
            if calls and not keep_tools:
                items.extend(_tools_as_text(text, calls, results))
            elif text.strip() or calls:
                items.append(AssistantItem(text=text, calls=calls, results=results))
            for orphan in orphans:
                _append_orphan(items, orphan)
    return "\n\n".join(system), items


def _tools_as_text(
    text: str, calls: tuple[CallIn, ...], results: tuple[str, ...]
) -> tuple[AssistantItem, UserItem]:
    """把一条助手消息的工具调用和结果写成普通文本（助手一条、用户一条）。"""
    lines = [text] if text.strip() else []
    lines.extend(f"[调用工具 {call.name}] {call.arguments}" for call in calls)
    outputs = "\n\n".join(
        f"[工具 {call.name} 的结果]\n{result}" for call, result in zip(calls, results, strict=True)
    )
    return AssistantItem(text="\n".join(lines)), UserItem((TextPart(outputs),))


def _role(message: Any) -> str:
    """消息的角色；不是字典形状的条目当作未知角色。"""
    role = message.get("role") if isinstance(message, Mapping) else None
    return role if isinstance(role, str) else ""


def _append_orphan(items: list[Item], message: Mapping[str, Any]) -> None:
    """找不到对应调用的 tool 消息：当作普通用户文本保留内容。"""
    text = content_text(message.get("content"))
    if text.strip():
        items.append(UserItem((TextPart(text),)))


def reminder(text: str) -> str:
    """对话中途的 system 消息在没有“中途 system”概念的协议里，包成用户文本发送。"""
    return f"<system-reminder>\n{text}\n</system-reminder>"


def parse_data_uri(url: str) -> tuple[str, str] | None:
    """``data:<类型>;base64,<数据>`` → (类型, base64 数据)；别的形式返回 None。"""
    match = _DATA_URI.match(url.strip())
    if match is None or ";base64" not in match.group(2).lower():
        return None
    media_type = match.group(1).strip() or "application/octet-stream"
    return media_type, "".join(match.group(3).split())  # base64 里不能有换行


def parse_object(arguments: str) -> dict[str, Any]:
    """工具调用的参数字符串 → 对象；不是合法的 JSON 对象时返回空对象。"""
    try:
        value = json.loads(arguments)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def tool_specs(tools: Sequence[Mapping[str, Any]] | None) -> list[ToolSpec]:
    """Chat Completions 形状的 tools → 工具定义列表。"""
    specs: list[ToolSpec] = []
    for tool in tools or ():
        function = tool.get("function") if isinstance(tool, Mapping) else None
        if not isinstance(function, Mapping):
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        description = function.get("description")
        parameters = function.get("parameters")
        specs.append(
            ToolSpec(
                name=name,
                description=description if isinstance(description, str) else "",
                parameters=dict(parameters) if isinstance(parameters, Mapping) else None,
            )
        )
    return specs


class UniqueIds:
    """给历史里的工具调用分配发到线上的 id，保证在一个请求里不重复。

    会话可能来自别的服务商：id 里也许有目标接口不接受的字符，也可能跨轮重复
    （例如给不带 id 的调用补的 call_0）。同样的历史总是得到同样的结果，不影响前缀缓存。
    """

    def __init__(self, *, pattern: str | None = None) -> None:
        self._invalid = re.compile(pattern) if pattern else None  # 要替换成 _ 的字符
        self._used: set[str] = set()

    def assign(self, raw: str) -> str:
        base = self._invalid.sub("_", raw) if self._invalid else raw
        base = base or "call"
        candidate = base
        suffix = 2
        while candidate in self._used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        self._used.add(candidate)
        return candidate


class TurnCollector:
    """收集一轮回复的文本、思考过程和用量，并负责构造 xsgent.llm 里的事件。

    xsgent.llm 在这里才导入：llm.py 要反过来引用本包，模块加载时互相导入会成环。
    """

    def __init__(self) -> None:
        import xsgent.llm as llm

        self._llm = llm
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._tool_started = False
        self.usage: TokenUsage | None = None
        self.response_model = ""

    def note_model(self, name: Any) -> None:
        if isinstance(name, str) and name.strip():
            self.response_model = name.strip()

    @property
    def has_text(self) -> bool:
        """这一轮是否已经产出过可见文本。"""
        return bool(self._text)

    def text(self, text: str) -> TextDelta:
        """记下一段文本并返回对应的增量事件。"""
        self._text.append(text)
        return self._llm.TextDelta(text)

    def reasoning(self, text: str) -> ReasoningDelta:
        """记下一段思考过程并返回对应的增量事件。"""
        self._reasoning.append(text)
        return self._llm.ReasoningDelta(text)

    def tool_started(self, index: int = 0) -> ToolCallDelta | None:
        """首个工具调用开始时返回一次时机标记，避免后续分片重复产生事件。"""
        if self._tool_started:
            return None
        self._tool_started = True
        return self._llm.ToolCallDelta(index)

    def set_usage(
        self,
        *,
        prompt: int,
        completion: int,
        total: int | None = None,
        cached: int = 0,
        reasoning: int = 0,
        cache_reported: bool | None = None,
        cache_write: int | None = None,
        cache_write_5m: int | None = None,
        cache_write_1h: int | None = None,
    ) -> None:
        """记录用量；prompt 按 OpenAI 的口径，包含命中缓存与缓存写入的部分。"""
        self.usage = self._llm.TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion if total is None else total,
            cached_tokens=cached,
            reasoning_tokens=reasoning,
            cache_reported=(cached > 0 if cache_reported is None else cache_reported),
            cache_write_tokens=cache_write,
            cache_write_5m_tokens=cache_write_5m,
            cache_write_1h_tokens=cache_write_1h,
        )

    def complete(
        self,
        calls: Sequence[tuple[str, str, str]],
        *,
        finish_reason: str | None = None,
    ) -> TurnComplete:
        """拼出最终事件；calls 是 (id, 工具名, 参数 JSON 字符串) 的列表。"""
        llm = self._llm
        turn = llm.AssistantTurn(
            content="".join(self._text),
            tool_calls=[
                llm.ToolCall(id=call_id, name=name, arguments=arguments)
                for call_id, name, arguments in calls
            ],
            reasoning="".join(self._reasoning),
            response_model=self.response_model,
        )
        return llm.TurnComplete(
            turn,
            usage=self.usage,
            finish_reason=llm.normalize_finish_reason(finish_reason),
        )


def as_int(value: Any) -> int:
    """数值字段取整数；缺失、为 None 或类型不对时当 0。"""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return int(value)
