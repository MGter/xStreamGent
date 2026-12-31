"""上下文预算管理：估算 Token、裁剪过长的历史，保证请求不超出预算。

这里的估算只是粗略启发式（不依赖具体模型的分词器）：英文约 3 个字符一个 token，
非 ASCII 字符（中文等）按 1 个字符一个 token 算，宁可高估一些。
真正的上下文窗口由用户通过 `max_context_tokens` 配置，默认 128000。
"""

from __future__ import annotations

import json  # 把工具调用参数序列化后参与 Token 估算
from dataclasses import dataclass  # 裁剪结果的数据类
from typing import TYPE_CHECKING, Any, Literal, cast  # Any=任意类型；cast=类型检查器断言

from xsgent.agent.recovery import ensure_messages_paired

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam


# 单条工具输出在这个长度以内不截断；超过时在请求里只保留前这么多字符
TOOL_KEEP_CHARS = 2000
# 仍然超预算时，较早的工具输出直接换成这个占位符
TOOL_PLACEHOLDER = "[较早的工具输出已省略，以节省上下文]"
# 滚动压缩较早大工具输出时插入的标记与阈值
ROLLING_COMPACT_MARKER = "[已滚动压缩较早工具输出"
ROLLING_COMPACT_MIN_CHARS = 1200
ROLLING_COMPACT_HEAD_CHARS = 360
ROLLING_COMPACT_TAIL_CHARS = 200


@dataclass(frozen=True, slots=True)
class TrimResult:
    """裁剪后的请求消息，以及裁剪动作的统计。"""

    messages: list[ChatCompletionMessageParam]  # 实际发给模型的消息（system 在最前）
    dropped_turns: int = 0  # 整轮被丢弃的较早的用户轮次数
    shortened_tool_messages: int = 0  # 内容被截断、滚动压缩或替换成占位符的工具消息数
    dropped_messages: int = 0  # 因预算仍不够而被整段丢弃的消息数（当前轮内）
    rolling_compacted_tools: int = 0  # 未超硬预算时按窗口滚动压缩的较早大工具输出数
    compacted_tool_call_ids: tuple[str, ...] = ()  # 被滚动压缩的工具调用 ID 列表


def estimate_tokens(text: str) -> int:
    """粗略估算一段文本的 Token 数。"""
    if not text:
        return 0
    # 只数 ASCII 字符（英文/代码大约 3 字符一个 token）
    ascii_chars = len(text.encode("ascii", "ignore"))
    other_chars = len(text) - ascii_chars  # 中文等非 ASCII 字符按 1 字符 1 token
    return ascii_chars // 3 + other_chars + 1


def _as_dict(message: ChatCompletionMessageParam) -> dict[str, Any]:
    """把消息当作普通字典访问（只读），方便估算和复制。"""
    return cast(dict[str, Any], message)


def _message_text_and_image_tokens(message: ChatCompletionMessageParam) -> tuple[str, int]:
    """取出消息里参与估算的文字和图片占位 Token（不展开 base64）。"""
    data = _as_dict(message)
    parts: list[str] = []
    image_tokens = 0
    content = data.get("content")
    if isinstance(content, str):
        parts.append(content)  # 普通文本正文
    elif isinstance(content, list):
        from xsgent.attachments import IMAGE_ESTIMATED_TOKENS

        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "image_url":
                image_tokens += IMAGE_ESTIMATED_TOKENS
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                parts.append(json.dumps(item, ensure_ascii=False, default=str))
    elif content is not None:
        # 其他复杂结构：直接序列化后估算
        parts.append(json.dumps(content, ensure_ascii=False, default=str))
    tool_calls = data.get("tool_calls")
    if tool_calls:
        # 模型请求的工具调用（名字 + JSON 参数）也占 Token
        parts.append(json.dumps(tool_calls, ensure_ascii=False))
    return "\n".join(parts), image_tokens


def _message_text(message: ChatCompletionMessageParam) -> str:
    """取出消息里参与估算的文字：正文 + 工具调用的名字/参数。"""
    text, _ = _message_text_and_image_tokens(message)
    return text


def estimate_message_tokens(message: ChatCompletionMessageParam) -> int:
    """估算一条消息的 Token 数（正文 + 图片占位 + 每条消息固定的结构开销）。"""
    text, image_tokens = _message_text_and_image_tokens(message)
    return estimate_tokens(text) + image_tokens + 4


def estimate_messages_tokens(messages: list[ChatCompletionMessageParam]) -> int:
    """估算一组消息的总 Token 数。"""
    return sum(estimate_message_tokens(message) for message in messages)


def _is_durable_notice(message: ChatCompletionMessageParam) -> bool:
    """保留冻结前缀的规则增量与会话压缩检查点，避免不可恢复的信息丢失。"""
    if _as_dict(message).get("role") != "user":
        return False
    content = _content_of(message)
    if not content:
        return False
    # session.context_snapshots 依赖估算器，使用延迟导入避免循环依赖。
    from xsgent.agent.session import is_checkpoint_message

    return content.startswith("[系统通知]") or is_checkpoint_message(message)


def _is_continuation_user(message: ChatCompletionMessageParam) -> bool:
    content = _content_of(message)
    return bool(content and content.startswith((
        "[系统通知]", "[文件状态提示]", "[用户在你工作时补充]",
    )))


def _split_turns(
    messages: list[ChatCompletionMessageParam],
) -> list[list[ChatCompletionMessageParam]]:
    """按 user 消息把历史切成“轮”：每轮从一条 user 消息开始，到下一轮之前结束。"""
    turns: list[list[ChatCompletionMessageParam]] = []
    for message in messages:
        if not turns or (
            _as_dict(message).get("role") == "user" and not _is_continuation_user(message)
        ):
            # 真实用户输入开始新轮；运行期通知/当前任务补充不能挤掉原问题。
            turns.append([message])
        else:
            turns[-1].append(message)
    return turns


def _copy_with_content(
    message: ChatCompletionMessageParam, content: str
) -> ChatCompletionMessageParam:
    """复制一条消息并替换 content；不修改会话里的原始消息。"""
    data = dict(_as_dict(message))
    data["content"] = content
    return cast("ChatCompletionMessageParam", data)


def _content_of(message: ChatCompletionMessageParam) -> str | None:
    """取消息的 content（只处理字符串；其他情况返回 None）。"""
    content = _as_dict(message).get("content")
    return content if isinstance(content, str) else None


def _shorten_tool_messages(
    turn: list[ChatCompletionMessageParam], budget: int
) -> tuple[list[ChatCompletionMessageParam], int]:
    """在单轮内逐步缩短/省略工具输出，直到估算不超过 budget（增量 O(n)）。"""
    messages = list(turn)  # 浅拷贝列表，里面的消息按需替换成副本
    shortened: set[int] = set()  # 记录被短化过的工具消息下标（同一条只算一次）
    msg_tokens = [estimate_message_tokens(message) for message in messages]
    total = sum(msg_tokens)

    if total <= budget:
        return messages, 0

    # 第一步：把过长的工具输出截到 TOOL_KEEP_CHARS
    for index, message in enumerate(messages):
        if _as_dict(message).get("role") != "tool":
            continue
        content = _content_of(message) or ""
        if len(content) > TOOL_KEEP_CHARS:
            replacement = _copy_with_content(
                message,
                content[:TOOL_KEEP_CHARS] + "\n...[工具输出过长，已截断]",
            )
            new_tokens = estimate_message_tokens(replacement)
            messages[index] = replacement
            total += new_tokens - msg_tokens[index]
            msg_tokens[index] = new_tokens
            shortened.add(index)
    if total <= budget:
        return messages, len(shortened)

    # 第二步：从最早的开始，把工具输出直接换成占位符
    placeholder_tokens: int | None = None
    for index, message in enumerate(messages):
        if _as_dict(message).get("role") != "tool":
            continue
        if _content_of(message) == TOOL_PLACEHOLDER:
            continue
        replacement = _copy_with_content(message, TOOL_PLACEHOLDER)
        if placeholder_tokens is None:
            placeholder_tokens = estimate_message_tokens(replacement)
        messages[index] = replacement
        total += placeholder_tokens - msg_tokens[index]
        msg_tokens[index] = placeholder_tokens
        shortened.add(index)
        if total <= budget:
            return messages, len(shortened)
    return messages, len(shortened)


def _drop_old_messages(
    turn: list[ChatCompletionMessageParam], budget: int
) -> tuple[list[ChatCompletionMessageParam], int]:
    """单轮仍超预算时，从最早的部分开始整组丢弃 assistant/tool 消息（增量 O(n)）。

    一组是“assistant 工具调用 + 随后的全部 tool 结果”，必须一起丢，
    否则会出现 tool_calls 没有对应 tool 结果的非法消息序列。
    """
    if not turn:
        return turn, 0
    # 仅当首条是 user 消息时才硬保留；历史不以 user 开头（如以 assistant(tool_calls)+tool 开头）
    # 时，把整段 turn 纳入配对分组，避免拆散工具调用与结果
    leading_user = _as_dict(turn[0]).get("role") == "user"
    kept_head: list[ChatCompletionMessageParam] = [turn[0]] if leading_user else []
    rest = turn[1:] if leading_user else turn
    # 分组：assistant（带 tool_calls）与其后的 tool 消息算一组；其他消息单独一组
    groups: list[list[ChatCompletionMessageParam]] = []
    for message in rest:
        if _as_dict(message).get("role") == "tool" and groups:
            groups[-1].append(message)  # tool 结果归到前一组
        else:
            groups.append([message])  # 新的 assistant 消息或普通消息
    group_tokens = [sum(estimate_message_tokens(message) for message in group) for group in groups]
    total = sum(estimate_message_tokens(message) for message in kept_head) + sum(group_tokens)
    dropped = 0
    remaining = list(kept_head)
    for group, tokens in zip(groups, group_tokens, strict=True):
        # 当前任务的用户补充和权限/指令增量原文必须保留；状态提示可按需重新投影。
        protected = any(
            _as_dict(message).get("role") == "user"
            and not (_content_of(message) or "").startswith("[文件状态提示]")
            for message in group
        )
        if total > budget and not protected:
            total -= tokens
            dropped += len(group)
        else:
            remaining.extend(group)
    return remaining, dropped



def _rolling_compact_old_tool_messages(
    turns: list[list[ChatCompletionMessageParam]],
    *,
    keep_recent_tools: int,
    min_chars: int = ROLLING_COMPACT_MIN_CHARS,
    head_chars: int = ROLLING_COMPACT_HEAD_CHARS,
    tail_chars: int = ROLLING_COMPACT_TAIL_CHARS,
) -> tuple[list[list[ChatCompletionMessageParam]], int, tuple[str, ...]]:
    """对保留窗口之外的较早大体积工具输出做首尾保留滚动压缩（不改原消息对象）。"""
    keep = max(0, int(keep_recent_tools))
    tool_positions: list[tuple[int, int]] = []
    for t_idx, turn in enumerate(turns):
        for m_idx, message in enumerate(turn):
            if _as_dict(message).get("role") == "tool":
                tool_positions.append((t_idx, m_idx))
    if len(tool_positions) <= keep:
        return turns, 0, ()

    cutoff = len(tool_positions) - keep
    candidates = tool_positions[:cutoff]
    out_turns = [list(turn) for turn in turns]
    compacted_ids: list[str] = []
    compacted_count = 0
    for t_idx, m_idx in candidates:
        msg = out_turns[t_idx][m_idx]
        content = _content_of(msg)
        if not content or len(content) <= min_chars:
            continue
        if ROLLING_COMPACT_MARKER in content or content == TOOL_PLACEHOLDER:
            continue
        total_chars = len(content)
        total_lines = content.count("\n") + 1
        head = content[:head_chars].rstrip()
        tail = content[-tail_chars:].lstrip() if tail_chars > 0 else ""
        omitted = max(0, total_chars - len(head) - len(tail))
        notice = (
            f"{ROLLING_COMPACT_MARKER}：原 {total_chars} 字符 / {total_lines} 行，"
            f"省略中间 {omitted} 字符；如需完整内容可重新调用对应工具]"
        )
        new_content = f"{head}\n...\n{notice}\n...\n{tail}" if tail else f"{head}\n...\n{notice}"
        replacement = _copy_with_content(msg, new_content)
        if estimate_message_tokens(replacement) >= estimate_message_tokens(msg):
            continue  # 首尾与说明重叠、短内容或估算不降反升时不压缩。
        out_turns[t_idx][m_idx] = replacement
        compacted_count += 1
        call_id = _as_dict(msg).get("tool_call_id")
        if isinstance(call_id, str) and call_id:
            compacted_ids.append(call_id)
    return out_turns, compacted_count, tuple(compacted_ids)


RollingToolFoldMode = Literal["legacy", "no_rolling_fold"]


def build_request_messages(
    system_prompt: str,
    history: list[ChatCompletionMessageParam],
    max_tokens: int,
    *,
    rolling_keep_recent_tools: int | None = None,
    rolling_min_chars: int = ROLLING_COMPACT_MIN_CHARS,
    rolling_tool_fold_mode: RollingToolFoldMode = "legacy",
) -> TrimResult:
    """构造发给模型的消息：system + 预算内的历史（必要时裁剪，O(n)）。"""
    system_message = cast(
        "ChatCompletionMessageParam", {"role": "system", "content": system_prompt}
    )
    paired_history, _ = ensure_messages_paired(history)
    turns = _split_turns(paired_history)
    if not turns:
        return TrimResult(messages=[system_message])
    if max_tokens <= 0:
        raise ValueError("max_tokens 必须大于 0")

    # 先减少旧工具正文，再取连续的最近轮次；否则可压缩的旧轮会提前被丢弃。
    compacted_ids: tuple[str, ...] = ()
    if rolling_keep_recent_tools is not None and rolling_tool_fold_mode == "legacy":
        turns, _, compacted_ids = _rolling_compact_old_tool_messages(
            turns, keep_recent_tools=rolling_keep_recent_tools, min_chars=rolling_min_chars
        )

    system_tokens = estimate_message_tokens(system_message)
    # 规则/权限通知是冻结 system prompt 的变更链，检查点是已压缩历史的唯一原文视图。
    notices = [[m for m in turn if _is_durable_notice(m)] for turn in turns[:-1]]
    notice_tokens = [estimate_messages_tokens(group) for group in notices]
    used = system_tokens + estimate_messages_tokens(turns[-1]) + sum(notice_tokens)
    kept_rev: list[list[ChatCompletionMessageParam]] = [turns[-1]]
    dropped_turns = 0
    for index in range(len(turns) - 2, -1, -1):
        additional = estimate_messages_tokens(turns[index]) - notice_tokens[index]
        if used + additional > max_tokens:
            dropped_turns = index + 1
            break
        kept_rev.append(turns[index])
        used += additional
    kept = list(reversed(kept_rev))
    preserved_notices = [message for group in notices[:dropped_turns] for message in group]

    # 遥测只统计请求中实际保留的滚动压缩结果；丢弃的轮次由 hard trim 失效缓存。
    visible_ids = {
        _as_dict(message).get("tool_call_id")
        for turn in kept for message in turn if _as_dict(message).get("role") == "tool"
    }
    compacted_ids = tuple(call_id for call_id in compacted_ids if call_id in visible_ids)
    rolling_compacted = len(compacted_ids)

    shortened = 0
    dropped_messages = 0
    if used > max_tokens:
        # 只剩最新一轮但还超预算：先缩短工具输出，再整组丢消息
        budget_for_turn = max(
            0, max_tokens - system_tokens - estimate_messages_tokens(preserved_notices)
            - sum(estimate_messages_tokens(turn) for turn in kept[:-1])
        )
        compacted, shortened = _shorten_tool_messages(kept[-1], budget_for_turn)
        kept[-1] = compacted
        compacted_tokens = sum(estimate_message_tokens(message) for message in compacted)
        if compacted_tokens > budget_for_turn:
            compacted, dropped_messages = _drop_old_messages(compacted, budget_for_turn)
            kept[-1] = compacted

    flat: list[ChatCompletionMessageParam] = [system_message, *preserved_notices]
    for turn in kept:
        flat.extend(turn)
    return TrimResult(
        messages=flat,
        dropped_turns=dropped_turns,
        shortened_tool_messages=shortened + rolling_compacted,
        dropped_messages=dropped_messages,
        rolling_compacted_tools=rolling_compacted,
        compacted_tool_call_ids=compacted_ids,
    )
