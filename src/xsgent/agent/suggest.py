"""下一问建议：每次回答结束后再问一次模型，猜用户接下来可能想问的几个问题（默认 3 个）。"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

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


def _system_prompt(count: int) -> str:
    noun = "message" if count == 1 else "messages"
    return (
        "You predict what the user of a command-line coding agent is most likely to ask next. "
        f"Given the latest exchange, propose exactly {count} short, concrete follow-up {noun} "
        "written from the user's point of view, as the user would type them. "
        "Make them diverse (e.g. go deeper, verify, fix, extend, move on) and directly actionable. "
        "Use the same language as the user's messages. "
        "Return one suggestion per line, no numbering, no bullets, no quotes, no extra text."
    )


SUGGEST_SYSTEM_PROMPT = _system_prompt(DEFAULT_SUGGEST_COUNT)

_BULLET = re.compile(r"^\s*(?:[-*•·]|\d+[.)、:：]|[(（]\d+[)）])\s*")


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


def parse_suggestions(raw: str, limit: int = MAX_SUGGESTIONS) -> list[str]:
    """把模型输出拆成建议列表：去编号/引号、去重，最多 limit 条。"""
    limit = max(1, min(limit, MAX_SUGGESTIONS))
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
        if len(result) >= limit:
            break
    return result


async def generate_suggestions(
    llm: LLM, session: Session, count: int = DEFAULT_SUGGEST_COUNT
) -> list[str]:
    """请求模型给出下一问建议；任何失败都返回空列表（不影响正常对话）。"""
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
    finish_reason: str | None = None
    deltas: list[str] = []
    usage = None
    model = getattr(llm, "model_name", None) or session.model
    protocol = getattr(llm, "api_kind", None)
    started = time.monotonic()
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
    return parse_suggestions(final_content if final_content else "".join(deltas), limit)


async def suggest_followups(settings: Settings, session: Session) -> list[str]:
    """用辅助模型（或会话当前生效的模型）生成下一问建议（TUI/Web 回合结束后调用；测试可替换）。"""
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
        return await generate_suggestions(llm, session, settings.suggest_count)
    finally:
        await llm.aclose()
