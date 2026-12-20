"""会话标题生成：用首次对话总结一个短标题，失败时退回本地截断。"""

from __future__ import annotations

from openai.types.chat import ChatCompletionMessageParam

from xsgent.agent.session import (
    MAX_SESSION_TITLE_CHARS,
    Session,
    normalize_session_title,
)
from xsgent.llm import LLM, TextDelta, TurnComplete

TITLE_SYSTEM_PROMPT = (
    "You create a concise session title for a command-line coding agent conversation. "
    "Summarize what the user asked for or the main topic of the conversation, "
    "not the assistant's self-introduction or capability list. "
    f"Return only the title, at most {MAX_SESSION_TITLE_CHARS} characters, "
    "in the same language as the user's message. "
    "If the user only greets or makes small talk, use a short natural label for that. "
    "No quotes, no markdown, no leading label, and no trailing punctuation."
)
_SOURCE_CHARS = 800  # 摘要输入最多取每个角色多少字符，避免标题调用太长


def _message_text(message: ChatCompletionMessageParam) -> str:
    """从消息里取文本内容；非文本（例如多模态）内容忽略。"""
    content = message.get("content")
    if isinstance(content, str):
        return " ".join(content.split())
    return ""


def _conversation_excerpt(session: Session) -> str:
    """拼出首次对话的用户问题 + 首个非空助手回复，作为标题生成的输入。"""
    user_text = ""
    assistant_text = ""
    for message in session.messages:
        role = message.get("role")
        text = _message_text(message)
        if not text:
            continue
        if role == "user" and not user_text:
            user_text = text
        elif role == "assistant" and user_text and not assistant_text:
            assistant_text = text
        if user_text and assistant_text:
            break
    if not user_text:
        return ""
    parts = [f"User request: {user_text[:_SOURCE_CHARS]}"]
    if assistant_text:
        parts.append(
            f"Assistant reply (context only, do not title from its self-description): "
            f"{assistant_text[:_SOURCE_CHARS]}"
        )
    return "\n".join(parts)


def clean_title(raw: str) -> str:
    """清理模型返回的标题文本，并限制到会话标题长度；空串表示无效。"""
    text = " ".join(raw.strip().split())
    text = text.strip("\"'`“”‘’*_ ")
    for prefix in ("Title:", "title:", "Session title:", "session title:", "标题：", "标题:"):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    text = text.strip("\"'`“”‘’*_ ")
    if not text:
        return ""
    try:
        return normalize_session_title(text)
    except ValueError:
        return ""


def fallback_title(session: Session) -> str:
    """模型标题不可用时，用首个用户问题截断出一个可读名称。"""
    for message in session.messages:
        if message.get("role") != "user":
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
    deltas: list[str] = []
    usage = None
    try:
        async for event in llm.stream_turn(messages):
            if isinstance(event, TextDelta):
                deltas.append(event.text)
            elif isinstance(event, TurnComplete):
                final_content = event.turn.content
                usage = event.usage
    except Exception:
        return None
    if usage is not None:
        # 标题调用也是真实模型调用，计入会话累计用量
        session.record_usage(usage)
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
