"""下一问建议：每次回答结束后再问一次模型，猜用户接下来可能想问的 3-5 个问题。"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

from xsgent.agent.session import Session, is_checkpoint_message
from xsgent.llm import LLM, TextDelta, TurnComplete

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入较慢，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam

    from xsgent.config import Settings

MIN_SUGGESTIONS = 3
MAX_SUGGESTIONS = 5
MAX_SUGGESTION_CHARS = 80  # 单条建议最长字符数，太长的直接截断
_SOURCE_CHARS = 1500  # 每条消息最多取多少字符作为输入
_SOURCE_MESSAGES = 6  # 最多取最近几条用户/助手消息

SUGGEST_SYSTEM_PROMPT = (
    "You predict what the user of a command-line coding agent is most likely to ask next. "
    f"Given the latest exchange, propose {MIN_SUGGESTIONS} to {MAX_SUGGESTIONS} short, concrete "
    "follow-up messages written from the user's point of view, as the user would type them. "
    "Make them diverse (e.g. go deeper, verify, fix, extend, move on) and directly actionable. "
    "Use the same language as the user's messages. "
    "Return one suggestion per line, no numbering, no bullets, no quotes, no extra text."
)

_BULLET = re.compile(r"^\s*(?:[-*•·]|\d+[.)、:：]|[(（]\d+[)）])\s*")


def _message_text(message: ChatCompletionMessageParam) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return " ".join(content.split())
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


def parse_suggestions(raw: str) -> list[str]:
    """把模型输出拆成建议列表：去编号/引号、去重，最多 MAX_SUGGESTIONS 条。"""
    result: list[str] = []
    for line in raw.splitlines():
        text = _BULLET.sub("", line).strip()
        text = text.strip("\"'`“”‘’*_ ").strip()
        if not text or text.endswith((":", "：")):
            continue
        text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
        if len(text) > MAX_SUGGESTION_CHARS:
            text = text[: MAX_SUGGESTION_CHARS - 1].rstrip() + "…"
        if text not in result:
            result.append(text)
        if len(result) >= MAX_SUGGESTIONS:
            break
    return result


async def generate_suggestions(llm: LLM, session: Session) -> list[str]:
    """请求模型给出下一问建议；任何失败都返回空列表（不影响正常对话）。"""
    excerpt = _excerpt(session)
    if not excerpt:
        return []
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": SUGGEST_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Conversation:\n{excerpt}\n\nReturn only the follow-up messages.",
        },
    ]
    final_content: str | None = None
    deltas: list[str] = []
    usage = None
    model = getattr(llm, "model_name", None) or session.model
    started = time.monotonic()
    try:
        async for event in llm.stream_turn(messages):
            if isinstance(event, TextDelta):
                deltas.append(event.text)
            elif isinstance(event, TurnComplete):
                final_content = event.turn.content
                usage = event.usage
    except Exception:
        session.record_telemetry(
            "llm/call",
            {
                "purpose": "suggest",
                "model": model,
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
            "purpose": "suggest",
            "model": model,
            "status": "ok",
            "duration_ms": elapsed_ms,
            "ttft_ms": None,
            "reasoning_ms": 0,
            "generation_ms": elapsed_ms,
            "usage": usage_to_dict(usage),
        },
    )
    if usage is not None:
        session.record_usage(usage, model=model, purpose="suggest")  # 建议调用也是真实模型调用，计入会话累计用量
    return parse_suggestions(final_content if final_content else "".join(deltas))


async def suggest_followups(settings: Settings, session: Session) -> list[str]:
    """用会话当前生效的模型生成下一问建议（TUI 回合结束后调用；测试可替换此函数）。"""
    model = session.model or settings.model
    llm = LLM(settings.model_copy(update={"model": model}) if model != settings.model else settings)
    try:
        return await generate_suggestions(llm, session)
    finally:
        await llm.aclose()
