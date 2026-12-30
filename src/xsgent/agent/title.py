"""会话标题生成：用首次对话总结一个短标题，失败时退回本地截断。"""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING

from xsgent.agent.session import (
    MAX_SESSION_TITLE_CHARS,
    Session,
    is_checkpoint_message,
    normalize_session_title,
)
from xsgent.llm import LLM, TextDelta, TurnComplete

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam

TITLE_SYSTEM_PROMPT = (
    "You create a concise session title for a command-line coding agent conversation. "
    "Summarize the user's request or the main topic of the conversation; "
    "do not describe the assistant or its capabilities. "
    f"Return only the title, at most {MAX_SESSION_TITLE_CHARS} characters, "
    "in the same language as the user's message. "
    "If the user only greets or makes small talk, use a short natural label for that. "
    "No quotes, no markdown, no leading label, and no trailing punctuation."
)
_SOURCE_CHARS = 800  # 摘要输入最多取每个角色多少字符，避免标题调用太长


def _message_text(message: ChatCompletionMessageParam) -> str:
    """从消息里取文本内容；含图片的多模态消息只取文本并附占位。"""
    content = message.get("content")
    if isinstance(content, str):
        return " ".join(content.split())
    if isinstance(content, list):
        from xsgent.attachments import content_plain_text

        return " ".join(content_plain_text(content).split())
    return ""


def _conversation_excerpt(session: Session) -> str:
    """取首条用户消息作为标题生成的输入（不用助手自我介绍污染主题）。"""
    for message in session.messages:
        if message.get("role") != "user" or is_checkpoint_message(message):
            continue
        text = _message_text(message)
        if text:
            return f"User request: {text[:_SOURCE_CHARS]}"
    return ""


_TITLE_STRIP_CHARS = "\"'`“”‘’*_ "
_TITLE_PREFIXES = (
    "Title:",
    "title:",
    "Session title:",
    "session title:",
    "标题：",
    "标题:",
)


def clean_title(raw: str) -> str:
    """清理模型返回的标题文本，并限制到会话标题长度；空串表示无效。"""
    text = " ".join(raw.strip().split())
    while True:
        prev = text
        text = text.strip(_TITLE_STRIP_CHARS)
        for prefix in _TITLE_PREFIXES:
            if text.startswith(prefix):
                text = text[len(prefix) :].strip()
                break
        if text == prev:
            break
    if not text:
        return ""
    try:
        return normalize_session_title(text)
    except ValueError:
        return ""


def fallback_title(session: Session) -> str:
    """模型标题不可用时，用首个用户问题截断出一个可读名称。"""
    for message in session.messages:
        if message.get("role") != "user" or is_checkpoint_message(message):
            continue
        text = _message_text(message)
        if text:
            cleaned = clean_title(text)
            if cleaned:
                return cleaned
    return ""


async def generate_session_title(llm: LLM, session: Session) -> str | None:
    """请求模型为首次对话生成一个短标题；任何失败都返回 None。"""
    excerpt = _conversation_excerpt(session)
    if not excerpt:
        return None
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": TITLE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Conversation:\n{excerpt}\n\nReturn only the title.",
        },
    ]
    final_content: str | None = None
    finish_reason: str | None = None
    deltas: list[str] = []
    usage = None
    model = getattr(llm, "model_name", None) or session.model
    protocol = getattr(llm, "api_kind", None)
    started = time.monotonic()
    request_id = f"aux-title-{uuid.uuid4().hex[:12]}"
    try:
        async for event in llm.stream_turn(messages):
            if isinstance(event, TextDelta):
                deltas.append(event.text)
            elif isinstance(event, TurnComplete):
                final_content = event.turn.content
                finish_reason = getattr(event, "finish_reason", None)
                usage = event.usage
    except Exception:
        session.record_telemetry(
            "llm/call",
            {
                "request_id": request_id,
                "purpose": "title",
                "model": model,
                "protocol": protocol,
                "finish_reason": None,
                "status": "error",
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return None
    elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
    from xsgent.agent.telemetry import usage_to_dict

    session.record_telemetry(
        "llm/call",
        {
            "request_id": request_id,
            "purpose": "title",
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
        # 标题调用也是真实模型调用，计入会话累计用量
        session.record_usage(usage, model=model, purpose="title")
    raw = final_content if final_content else "".join(deltas)
    title = clean_title(raw)
    return title or None


async def ensure_session_title(llm: LLM, session: Session) -> str | None:
    """如果会话还没有标题，生成（失败则本地截断）并写入会话。"""
    if session.title:
        return session.title
    title = await generate_session_title(llm, session)
    if not title:
        title = fallback_title(session)
    if not title:
        return None
    session.set_title(title)
    return session.title
