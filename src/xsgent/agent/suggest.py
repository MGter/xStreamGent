"""下一问建议：每次回答结束后再问一次模型，给出多视角、互不重复的下一步方向。"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING

from xsgent.agent.choices import (
    DIRECTION_ORDER,
    DIRECTIONS,
    SuggestionItem,
    direction_label,
    normalize_direction,
)
from xsgent.agent.session import Session, is_checkpoint_message
from xsgent.config import DEFAULT_SUGGEST_COUNT, SUGGEST_COUNT_MAX
from xsgent.llm import LLM, TextDelta, TurnComplete

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入较慢，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam

    from xsgent.config import Settings

MAX_SUGGESTIONS = SUGGEST_COUNT_MAX
MAX_SUGGESTION_CHARS = 80  # 单条建议最长字符数，太长的直接截断
_SOURCE_CHARS = 1500  # 每条消息最多取多少字符作为输入
_SOURCE_MESSAGES = 6  # 最多取最近几条用户/助手消息


def suggestions_enabled(settings: Settings, session: Session) -> bool:
    """Shared Web/TUI policy: session override takes precedence over global."""
    return settings.suggest_next if session.suggest_next is None else session.suggest_next


def _system_prompt(count: int) -> str:
    noun = "message" if count == 1 else "messages"
    perspectives = ", ".join(
        f"[{key}] ({DIRECTIONS[key].prompt_hint})" for key in DIRECTION_ORDER[: max(1, count)]
    )
    return (
        "You predict what the user of a command-line coding agent is most likely to ask next. "
        f"Given the latest exchange, propose exactly {count} short, concrete follow-up {noun} "
        "written from the user's point of view, as the user would type them. "
        "Each option MUST represent a genuinely different direction—"
        "never rephrase or repeat the same idea. "
        f"Use distinct perspective tags from: {perspectives}. "
        "Use the same language as the user's messages. "
        "Return one suggestion per line in the format `[tag] suggestion text`, "
        "with no numbering, no bullets, no quotes, and no extra text."
    )


SUGGEST_SYSTEM_PROMPT = _system_prompt(DEFAULT_SUGGEST_COUNT)

_BULLET = re.compile(r"^\s*(?:[-*•·]|\d+[.)、:：]|[(（]\d+[)）])\s*")
_TAG_PREFIX = re.compile(
    r"^\s*(?:\[\s*([A-Za-z\u4e00-\u9fff]+)\s*\]|【\s*([A-Za-z\u4e00-\u9fff]+)\s*】"
    r"|([A-Za-z\u4e00-\u9fff]+)\s*[:：])\s*(.+)$"
)


def _message_text(message: ChatCompletionMessageParam) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return " ".join(content.split())
    if isinstance(content, list):
        from xsgent.attachments import content_plain_text

        return " ".join(content_plain_text(content).split())
    return ""


def _excerpt(session: Session) -> str:
    """取最近几条用户/助手的文本消息（跳过工具调用与压缩检查点）。"""
    picked: list[str] = []
    for message in reversed(session.messages):
        role = message.get("role")
        if role not in ("user", "assistant") or is_checkpoint_message(message):
            continue
        text = _message_text(message)
        if not text:
            continue
        if len(text) > _SOURCE_CHARS:
            # 助手回复保留结尾（结论通常在最后），用户消息保留开头
            text = "…" + text[-_SOURCE_CHARS:] if role == "assistant" else text[:_SOURCE_CHARS]
        picked.append(f"{'User' if role == 'user' else 'Assistant'}: {text}")
        if len(picked) >= _SOURCE_MESSAGES:
            break
    if not any(line.startswith("User:") for line in picked):
        return ""
    return "\n\n".join(reversed(picked))


def parse_structured_suggestions(
    raw: str, limit: int = MAX_SUGGESTIONS, *, restore_text: Callable[[str], str] | None = None
) -> list[SuggestionItem]:
    """把模型输出拆成带正交视角标签的建议列表：去编号/引号、去重，确保视角互不重复。"""
    limit = max(1, min(limit, MAX_SUGGESTIONS))
    result: list[SuggestionItem] = []
    seen_texts: set[str] = set()
    used_directions: set[str] = set()

    for line in raw.splitlines():
        cleaned = _BULLET.sub("", line).strip()
        if not cleaned or cleaned.endswith((":", "：")):
            continue
        parsed_dir: str | None = None
        match = _TAG_PREFIX.match(cleaned)
        if match:
            raw_tag = match.group(1) or match.group(2) or match.group(3)
            candidate_dir = normalize_direction(raw_tag, default="")
            if candidate_dir in DIRECTION_ORDER:
                parsed_dir = candidate_dir
                cleaned = match.group(4).strip()

        text = cleaned.strip("\"'`“”‘’*_ ").strip()
        if not text or text.endswith((":", "：")):
            continue
        # Direction tags and line boundaries are model-authored controls. Restore
        # only the already selected suggestion body, and retain one-line behavior.
        if restore_text is not None:
            text = " ".join(restore_text(text).split())
        text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
        if len(text) > MAX_SUGGESTION_CHARS:
            text = text[: MAX_SUGGESTION_CHARS - 1].rstrip() + "…"
        if text in seen_texts:
            continue

        if parsed_dir and parsed_dir not in used_directions:
            direction = parsed_dir
        else:
            direction = next(
                (d for d in DIRECTION_ORDER if d not in used_directions),
                DIRECTION_ORDER[len(result) % len(DIRECTION_ORDER)],
            )
        seen_texts.add(text)
        used_directions.add(direction)
        result.append(
            SuggestionItem(
                text=text,
                direction=direction,
                label=direction_label(direction),
            )
        )
        if len(result) >= limit:
            break
    return result


def parse_suggestions(raw: str, limit: int = MAX_SUGGESTIONS) -> list[str]:
    """把模型输出拆成纯文本建议列表：去编号/视角标签/引号、去重，最多 limit 条。"""
    return [item.text for item in parse_structured_suggestions(raw, limit)]


async def generate_structured_suggestions(
    llm: LLM, session: Session, count: int = DEFAULT_SUGGEST_COUNT
) -> list[SuggestionItem]:
    """请求模型给出带正交视角标签的下一问建议；任何失败都返回空列表（不影响正常对话）。"""
    excerpt = _excerpt(session)
    if not excerpt:
        return []
    limit = max(1, min(count, MAX_SUGGESTIONS))
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": _system_prompt(limit)},
        {
            "role": "user",
            "content": f"Conversation:\n{excerpt}\n\nReturn only the follow-up messages.",
        },
    ]
    final_content: str | None = None
    restore_text: Callable[[str], str] | None = None
    finish_reason: str | None = None
    deltas: list[str] = []
    usage = None
    model = getattr(llm, "model_name", None) or session.model
    protocol = getattr(llm, "api_kind", None)
    started = time.monotonic()
    request_id = f"aux-suggest-{uuid.uuid4().hex[:12]}"
    try:
        async for event in llm.stream_turn(messages):
            if isinstance(event, TextDelta):
                deltas.append(event.text)
            elif isinstance(event, TurnComplete):
                final_content = event.turn.parser_content
                restore_text = event.turn.restore_text_value
                finish_reason = getattr(event, "finish_reason", None)
                usage = event.usage
    except Exception:
        session.record_telemetry(
            "llm/call",
            {
                "request_id": request_id,
                "purpose": "suggest",
                "model": model,
                "protocol": protocol,
                "finish_reason": None,
                "status": "error",
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return []
    elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
    from xsgent.agent.telemetry import usage_to_dict

    session.record_telemetry(
        "llm/call",
        {
            "request_id": request_id,
            "purpose": "suggest",
            "model": model,
            "protocol": protocol,
            "finish_reason": finish_reason,
            "status": "ok",
            "duration_ms": elapsed_ms,
            "ttft_ms": None,
            "reasoning_ms": 0,
            "generation_ms": elapsed_ms,
            "usage": usage_to_dict(usage),
        },
    )
    if usage is not None:
        session.record_usage(
            usage, model=model, purpose="suggest"
        )  # 建议调用也是真实模型调用，计入会话累计用量
    return parse_structured_suggestions(
        final_content if final_content else "".join(deltas), limit, restore_text=restore_text
    )


async def generate_suggestions(
    llm: LLM, session: Session, count: int = DEFAULT_SUGGEST_COUNT
) -> list[str]:
    """请求模型给出纯文本下一问建议（兼容既有调用方）。"""
    items = await generate_structured_suggestions(llm, session, count)
    return [item.text for item in items]


async def suggest_followup_items(settings: Settings, session: Session) -> list[SuggestionItem]:
    """用辅助模型（或会话当前生效的模型）生成带视角标签的下一问建议。"""
    from xsgent.config import resolve_aux_model

    fallback = session.model or settings.model
    model = resolve_aux_model(settings, "suggest", fallback=fallback)
    # 下一问建议属于轻量辅助调用：默认关闭思考，避免像主对话一样消耗推理 token 与延迟
    updates: dict[str, object] = {}
    if model != settings.model:
        updates["model"] = model
    if settings.reasoning_effort != "off":
        updates["reasoning_effort"] = "off"
    aux_settings = settings.model_copy(update=updates) if updates else settings
    llm = LLM(aux_settings)
    try:
        return await generate_structured_suggestions(llm, session, settings.suggest_count)
    finally:
        await llm.aclose()


async def suggest_followups(settings: Settings, session: Session) -> list[str]:
    """用辅助模型（或会话当前生效的模型）生成下一问建议（TUI/Web 回合结束后调用；测试可替换）。"""
    items = await suggest_followup_items(settings, session)
    return [item.text for item in items]


_DEFAULT_SUGGEST_FOLLOWUPS = suggest_followups
