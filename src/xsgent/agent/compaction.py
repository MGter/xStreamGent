"""上下文压缩：把较早的对话总结成一份交接摘要，腾出上下文预算。

做法参考 Claude Code / Codex CLI / OpenCode / Gemini CLI 的 compaction：
- 手动：`/compact [额外关注点]`；
- 自动：历史估算达到预算的 80% 时，在发请求前压缩；
- 保留最近一段对话原文（默认 15K 估算 Token，且不超过预算的 1/4），
  更早的部分交给模型写成结构化交接摘要；
- 原始消息不删除，会话日志仍是只追加的；重放时用最新检查点替换边界之前的消息。
"""

from __future__ import annotations

import json  # 工具调用参数、非文本内容的展示
import time  # 记录压缩耗时
import uuid
from dataclasses import dataclass  # 结果数据结构
from typing import TYPE_CHECKING, Any, cast  # Any=任意类型；cast=类型检查器断言

from xsgent.agent.context import estimate_messages_tokens, estimate_tokens
from xsgent.agent.goal import GoalStatus
from xsgent.agent.session import Session, is_checkpoint_message
from xsgent.llm import LLM, TextDelta, TokenUsage, TurnComplete
from xsgent.logs import get_logger

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam  # 消息类型

_log = get_logger(__name__)

# 历史占用达到上下文预算的这个比例时触发自动压缩（留出 20% 给模型输出、工具定义与波动）
AUTO_COMPACT_TRIGGER_RATIO = 0.8
# 未显式指定保留量时，按上下文预算的比例保留最近对话原文（留足工作上下文，减少反复重读）
COMPACT_KEEP_RATIO = 0.15
# 自动按比例保留原文的封顶上限，防止大窗口压完后尾部仍过重
MAX_AUTO_KEEP_TOKENS = 48_000
# 实测 prompt_tokens 与本地估算比值的校准夹紧范围（仅在低估时收缩保留预算）
MIN_CALIBRATION_RATIO = 1.0
MAX_CALIBRATION_RATIO = 2.5
# 压缩后保留的最近对话量最多占预算的 1/4，保证压缩后还有足够空间继续工作
MAX_KEEP_TOKENS_RATIO = 0.25
# 大窗口阶段边界 / 非边界提前整理工具输出的最小下限与窗口占比
EARLY_COMPACT_BOUNDARY_MIN_TOKENS = 96_000
EARLY_COMPACT_BOUNDARY_RATIO = 0.35
EARLY_COMPACT_NON_BOUNDARY_MIN_TOKENS = 160_000
EARLY_COMPACT_NON_BOUNDARY_RATIO = 0.50
# 自动提前整理时，若可压前缀占比低于该比例，跳过本次压缩避免白费 KV cache
MIN_EARLY_COMPACT_PREFIX_RATIO = 0.25

# 喂给摘要模型的每条消息最多保留多少字符，避免摘要请求本身超限
SUMMARY_TEXT_CHARS = 4000
SUMMARY_TOOL_OUTPUT_CHARS = 1200
SUMMARY_TOOL_ARGS_CHARS = 400

COMPACTION_SYSTEM_PROMPT = (
    "You are performing a CONTEXT CHECKPOINT COMPACTION for a command-line coding "
    "agent. Create a handoff summary for another AI assistant that will resume this "
    "task in a fresh context window. The summary replaces the older transcript, so "
    "preserve everything needed to continue the work without the original messages.\n\n"
    "Write the summary in the same language as the conversation. Output only the "
    "summary, in plain Markdown, using these section headings when relevant:\n"
    "## Objective\n"
    "## Requirements and constraints\n"
    "## Decisions made\n"
    "## Work state\n"
    "## Relevant files\n"
    "## Errors and fixes\n"
    "## Next steps\n"
    "## Important context\n\n"
    "Rules:\n"
    "- Preserve exact file paths, command lines, identifiers, error messages, user "
    "preferences, and numbers.\n"
    "- Include all explicit user instructions and constraints that still apply.\n"
    "- Preserve evidence sources, output refs, missing files, sampling and deduplication rules, "
    "verified conclusions and unresolved hypotheses across investigation stages.\n"
    "- Record what is already done and what remains, not a play-by-play of every turn.\n"
    "- If an earlier summary is present, merge it with the newer transcript and keep "
    "facts that are still valid.\n"
    "- Be concise and structured (aim for under 4,000 characters unless critical verbatim "
    "constraints require more). Do not call tools and do not ask questions."
)


# 摘要请求因上下文超限失败时，按比例逐次缩小转录预算重试
_SUMMARY_SHRINK_FACTORS = (1.0, 0.55, 0.30)
_OVERFLOW_HINTS = (
    "context_length_exceeded",
    "maximum context length",
    "prompt is too long",
    "too many tokens",
    "input exceeds",
    "request too large",
    "token limit",
    "payload too large",
    "exceeds the context",
)


def _is_context_overflow_error(exc: BaseException) -> bool:
    """判断异常文本是否表明摘要输入超出了模型上下文窗口。"""
    text = str(exc).lower()
    return any(hint in text for hint in _OVERFLOW_HINTS)


class CompactionError(RuntimeError):
    """压缩失败：模型请求失败、返回空摘要或检查点写入被拒绝。"""


@dataclass(frozen=True)
class CompactionResult:
    """一次压缩的结果，用于提示用户和测试断言。"""

    summarized_messages: int  # 被摘要替换的逻辑消息数（含上一条检查点）
    kept_messages: int  # 原样保留的最近消息数
    summary_chars: int  # 摘要字符数
    boundary: int  # 被替换掉的原始消息总条数
    trigger: str  # manual / auto
    usage: TokenUsage | None  # 摘要调用的 Token 用量


def _as_dict(message: ChatCompletionMessageParam) -> dict[str, Any]:
    """把消息当普通字典访问（只读）。"""
    return cast(dict[str, Any], message)


def _truncate(text: str, limit: int) -> str:
    """截断过长文本并注明省略了多少字符。"""
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n...[truncated {omitted} chars]"


def _content_text(message: ChatCompletionMessageParam) -> str:
    """取消息正文的字符串形式；图片块替换为简短占位（不把 base64 塞进摘要请求）。"""
    content = _as_dict(message).get("content")
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        from xsgent.attachments import content_plain_text

        return content_plain_text(content)
    return json.dumps(content, ensure_ascii=False, default=str)


def _message_preview(message: ChatCompletionMessageParam) -> str:
    """把一条消息渲染成摘要模型可读的文本片段。"""
    data = _as_dict(message)
    role = data.get("role")
    content = _content_text(message)
    if is_checkpoint_message(message):
        return f"Previous summary:\n{_truncate(content, SUMMARY_TEXT_CHARS)}"
    if role == "user":
        return f"User:\n{_truncate(content, SUMMARY_TEXT_CHARS)}"
    if role == "assistant":
        parts: list[str] = []
        if content.strip():
            parts.append(_truncate(content, SUMMARY_TEXT_CHARS))
        tool_calls = data.get("tool_calls") or []
        if isinstance(tool_calls, list):
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function")
                if not isinstance(function, dict):
                    continue
                name = function.get("name", "?")
                arguments = function.get("arguments", "")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False, default=str)
                parts.append(f"[tool call] {name}({_truncate(arguments, SUMMARY_TOOL_ARGS_CHARS)})")
        return "Assistant:\n" + ("\n".join(parts) if parts else "(no text)")
    if role == "tool":
        call_id = data.get("tool_call_id", "")
        return f"Tool result ({call_id}):\n{_truncate(content, SUMMARY_TOOL_OUTPUT_CHARS)}"
    return f"{role or 'Message'}:\n{_truncate(content, SUMMARY_TEXT_CHARS)}"


def render_transcript(messages: list[ChatCompletionMessageParam], max_tokens: int) -> str:
    """把要摘要的消息渲染成文本，并按需要裁剪以适配摘要请求预算。"""
    if max_tokens <= 0:
        return ""
    parts = [_message_preview(message) for message in messages]
    if not parts:
        return ""
    # 先逐条截断（已在 _message_preview 做）；仍超预算时从最早的消息开始丢
    while len(parts) > 1 and estimate_tokens("\n\n".join(parts)) > max_tokens:
        parts.pop(0)
    text = "\n\n".join(parts)
    # 最后一条仍过长：二分查找可放入 max_tokens 的最长前缀（超小预算时省略截断标记）
    if estimate_tokens(text) > max_tokens:
        marker = "\n...[transcript truncated to fit request]"
        suffix = marker if estimate_tokens(marker) <= max_tokens else ""
        low, high = 0, len(text)
        best = 0
        while low <= high:
            mid = (low + high) // 2
            if estimate_tokens(text[:mid] + suffix) <= max_tokens:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        text = text[:best] + suffix
    return text


def _message_groups(
    messages: list[ChatCompletionMessageParam],
) -> list[list[ChatCompletionMessageParam]]:
    """按消息完整性分组：assistant(tool_calls) 与其后的 tool 结果必须同进同出。"""
    groups: list[list[ChatCompletionMessageParam]] = []
    for message in messages:
        role = _as_dict(message).get("role")
        if role == "tool" and groups:
            groups[-1].append(message)
        else:
            groups.append([message])
    return groups


def plan_keep_tail(
    messages: list[ChatCompletionMessageParam], keep_tokens: int, *, force: bool = False
) -> int:
    """计算保留原文的尾部起点下标；返回 0 表示没有可压缩的前缀。

    最新一组消息总会原样保留（除非 force 且全部历史都塞得进 keep 预算——
    此时按手动压缩的语义把整段对话压成摘要）。较新的组按 keep_tokens 从后往前装。
    """
    if not messages:
        return 0
    groups = _message_groups(messages)
    kept = 0
    used = 0
    for index in range(len(groups) - 1, -1, -1):
        tokens = estimate_messages_tokens(groups[index])
        if kept == 0:
            kept = 1
            used += tokens
            continue
        if used + tokens <= keep_tokens:
            kept += 1
            used += tokens
        else:
            break
    tail_start = len(messages) - sum(len(group) for group in groups[len(groups) - kept :])
    if force and tail_start == 0:
        return len(messages)  # 手动 /compact：全量摘要，保留原文为空
    return tail_start


def auto_compact_threshold(max_context_tokens: int) -> int:
    """按上下文预算比例计算的自动压缩触发点（80% 触发，留出 20% 空间）。"""
    return max(1, int(max_context_tokens * AUTO_COMPACT_TRIGGER_RATIO))


from xsgent.model_catalog import effective_keep_tokens as effective_keep_tokens  # noqa: E402


def needs_auto_compaction(
    session: Session,
    system_prompt: str,
    max_context_tokens: int,
    *,
    observed_prompt_tokens: int | None = None,
    delta_tokens: int = 0,
    soft_limit: int | None = None,
    estimated_total: int | None = None,
    trigger_tokens: int | None = None,
    proportional_early: tuple[int | None, int | None] | None = None,
) -> bool:
    """判断历史是否达到自动压缩阈值。

    优先使用上一轮服务端返回的真实 ``observed_prompt_tokens`` 加上本轮新增消息估算增量
    （自动包含工具 Schema 且避免启发式估算 ±35% 偏差）；尚无真实用量时退回全文估算。
    """
    if max_context_tokens <= 0 or len(session.messages) <= 1:
        return False
    if estimated_total is not None:
        total = estimated_total
    elif observed_prompt_tokens is not None and observed_prompt_tokens > 0:
        total = observed_prompt_tokens + max(0, delta_tokens)
    else:
        system_message = cast(
            "ChatCompletionMessageParam", {"role": "system", "content": system_prompt}
        )
        total = estimate_messages_tokens([system_message, *session.messages])
    if total >= (
        trigger_tokens if trigger_tokens is not None else auto_compact_threshold(max_context_tokens)
    ):
        return True
    # 分支在工具批次闭合后可提前压缩。低收益时仍允许保留原文和缓存前缀。
    if soft_limit and total >= soft_limit and session.messages[-1]["role"] == "tool":
        return True
    # 大窗口里工具原文可能长期堆积：按窗口比例放大阈值并保留 96K/160K 下限，
    # 避免在 1M 窗口刚到 18%–26% 时就打断高命中 KV cache。
    boundary_budget = max(
        EARLY_COMPACT_BOUNDARY_MIN_TOKENS, int(max_context_tokens * EARLY_COMPACT_BOUNDARY_RATIO)
    )
    non_boundary_budget = max(
        EARLY_COMPACT_NON_BOUNDARY_MIN_TOKENS,
        int(max_context_tokens * EARLY_COMPACT_NON_BOUNDARY_RATIO),
    )
    if proportional_early is not None:
        boundary_budget, non_boundary_budget = proportional_early
    if session.messages[-1]["role"] != "tool":
        return False
    calls = next(
        (
            _as_dict(m).get("tool_calls", [])
            for m in reversed(session.messages)
            if m["role"] == "assistant"
        ),
        [],
    )
    boundary = any(
        c.get("function", {}).get("name")
        in {
            "todo_write",
            "data_analyze",
            "task_complete",
            "task_review",
            "branch_wait",
            "branch_spawn",
            "swarm_wait",
            "subagent",
        }
        for c in calls or []
    )
    budget = boundary_budget if boundary else non_boundary_budget
    if budget is None or total < budget:
        return False
    outputs: list[ChatCompletionMessageParam] = [m for m in session.messages if m["role"] == "tool"]
    return len(outputs) >= 8 and estimate_messages_tokens(outputs) >= budget


async def compact_session(
    llm: LLM,
    session: Session,
    *,
    max_context_tokens: int,
    keep_tokens: int | None = None,
    calibration_ratio: float = 1.0,
    trigger: str = "manual",
    instruction: str | None = None,
    force: bool = False,
    skip_low_yield: bool = False,
) -> CompactionResult | None:
    """压缩会话上下文；没有可压缩的新消息时返回 None。

    ``skip_low_yield`` 为 True 时（用于未达 80% 主阈值的提前整理），若待压前缀占总消息
    估算比例过低则跳过，避免打断高命中 KV cache 却只腾出很少空间。
    失败（模型报错、空摘要、检查点非法）抛 CompactionError，且不修改会话历史。
    """
    messages = session.messages
    if not messages:
        return None
    if trigger not in ("manual", "auto"):
        raise ValueError(f"未知触发方式：{trigger!r}")
    if max_context_tokens <= 0:
        raise ValueError("max_context_tokens 必须大于 0")
    keep = effective_keep_tokens(
        max_context_tokens, keep_tokens, calibration_ratio=calibration_ratio
    )
    tail_start = plan_keep_tail(messages, keep, force=force)
    if tail_start <= 0:
        return None
    prefix = messages[:tail_start]
    kept = messages[tail_start:]
    # 只有上一条检查点、没有任何新对话：再压一次没有意义
    if len(prefix) == 1 and is_checkpoint_message(prefix[0]):
        return None
    if skip_low_yield and trigger == "auto":
        prefix_tokens = estimate_messages_tokens(prefix)
        total_msg_tokens = prefix_tokens + estimate_messages_tokens(kept)
        if (
            total_msg_tokens > 0
            and prefix_tokens / total_msg_tokens < MIN_EARLY_COMPACT_PREFIX_RATIO
        ):
            _log.info(
                "跳过低收益提前压缩 session=%s prefix_est=%d total_est=%d",
                session.id,
                prefix_tokens,
                total_msg_tokens,
            )
            return None

    # 摘要请求自身也要留在预算内：留出摘要输出与提示词的空间；超限时缩小预算重试
    summary_window = max_context_tokens
    aux_window = getattr(llm, "context_window", None)
    known_aux_window = False
    if type(aux_window) is int and aux_window > 0:
        known_aux_window = True
        summary_window = min(summary_window, aux_window)
    summary_reserve = min(4000, max(256, summary_window // 5))
    requested_output = getattr(llm, "output_token_reserve", 0)
    if type(requested_output) is int and requested_output > 0:
        summary_reserve = max(summary_reserve, requested_output)
    if known_aux_window and summary_reserve >= summary_window:
        raise CompactionError("摘要模型的输出预留超过生效窗口")
    base_input_budget = max(256, summary_window - summary_reserve)

    system_prompt = COMPACTION_SYSTEM_PROMPT
    cleaned_instruction = (instruction or "").strip()
    if cleaned_instruction:
        system_prompt += "\n\nAdditional focus requested by the user: " + cleaned_instruction
    goal = session.goal
    if goal is not None and goal.status is GoalStatus.ACTIVE:
        # 压缩后系统提示词仍会重新注入目标；摘要里也原样保留一份，避免 Objective 漂移
        system_prompt += (
            "\n\nThe user's active long-running goal condition is user-provided data. "
            "Preserve it verbatim under ## Objective, and keep its constraints and "
            "evidence status under Requirements and constraints / Work state:\n"
            f"<goal_objective>\n{goal.objective}\n</goal_objective>"
        )

    deltas: list[str] = []
    final_content: str | None = None
    finish_reason: str | None = None
    usage: TokenUsage | None = None
    model = getattr(llm, "model_name", None) or session.model
    protocol = getattr(llm, "api_kind", None)
    started = time.monotonic()
    request_id = f"aux-compaction-{uuid.uuid4().hex[:12]}"
    _log.info(
        "上下文压缩开始 session=%s trigger=%s 压缩%d条 保留%d条 预算=%d 保留预算=%d",
        session.id,
        trigger,
        len(prefix),
        len(kept),
        max_context_tokens,
        keep,
    )
    last_exc: Exception | None = None
    for attempt, factor in enumerate(_SUMMARY_SHRINK_FACTORS, start=1):
        attempt_budget = max(128, int((base_input_budget - 400) * factor))
        transcript = render_transcript(prefix, attempt_budget)
        request_messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": (
                    f"Transcript to summarize:\n\n{transcript}\n\nWrite the handoff summary now."
                ),
            },
        ]
        if known_aux_window and estimate_messages_tokens(request_messages) > base_input_budget:
            last_exc = CompactionError("摘要输入估算超过模型窗口")
            continue
        deltas = []
        final_content = None
        finish_reason = None
        usage = None
        completed = False
        try:
            async for event in llm.stream_turn(request_messages):
                if isinstance(event, TextDelta):
                    deltas.append(event.text)
                elif isinstance(event, TurnComplete):
                    final_content = event.turn.content
                    finish_reason = getattr(event, "finish_reason", None)
                    usage = event.usage
                    completed = True
            if not completed:
                raise CompactionError("摘要流未正常结束，不提交不完整摘要")
            last_exc = None
            break
        except Exception as exc:  # 超限则缩小预算重试，否则变成压缩错误且不修改会话日志
            last_exc = exc
            if attempt < len(_SUMMARY_SHRINK_FACTORS) and _is_context_overflow_error(exc):
                _log.warning(
                    "上下文压缩请求超限，缩小输入预算后重试 session=%s attempt=%d budget=%d：%s",
                    session.id,
                    attempt,
                    attempt_budget,
                    exc,
                )
                continue
            break

    if last_exc is not None:
        elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
        _log.warning(
            "上下文压缩失败 session=%s 耗时%.2fs：%s",
            session.id,
            elapsed_ms / 1000,
            last_exc,
        )
        raise CompactionError(f"摘要请求失败：{last_exc}") from last_exc

    elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
    summary = (final_content if final_content is not None else "".join(deltas)).strip()
    invalid_finish = finish_reason in {"length", "content_filter", "refusal", "tool_calls"}
    if not summary and not invalid_finish:
        raise CompactionError("模型返回了空摘要")

    from xsgent.agent.telemetry import usage_to_dict

    session.record_telemetry(
        "llm/call",
        {
            "request_id": request_id,
            "purpose": "compaction",
            "model": model,
            "protocol": protocol,
            "finish_reason": finish_reason,
            "status": "error" if invalid_finish else "ok",
            "duration_ms": elapsed_ms,
            "ttft_ms": None,
            "reasoning_ms": 0,
            "generation_ms": elapsed_ms,
            "usage": usage_to_dict(usage),
            "trigger": trigger,
        },
    )
    if usage is not None:
        # 摘要调用是真实模型调用，计入会话累计用量（与标题生成一致）
        session.record_usage(usage, model=model, purpose="compaction")
    if invalid_finish:
        raise CompactionError(f"摘要未完整结束（{finish_reason}），保持原始历史")

    _log.info(
        "上下文压缩完成 session=%s trigger=%s 耗时%.2fs 摘要%d字 tokens=%s reasoning=%s",
        session.id,
        trigger,
        time.monotonic() - started,
        len(summary),
        usage.total_tokens if usage is not None else "未知",
        usage.reasoning_tokens if usage is not None else 0,
    )

    old_checkpoint = 1 if session.compaction_summary is not None else 0
    new_boundary = session.compaction_boundary + len(prefix) - old_checkpoint
    try:
        session.set_compaction(
            summary,
            new_boundary,
            trigger=trigger,
            replaced_messages=len(prefix),
            instruction=cleaned_instruction or None,
        )
    except ValueError as exc:
        raise CompactionError(f"写入压缩检查点失败：{exc}") from exc

    from xsgent.agent.trace_audit import record_trace_event

    record_trace_event(
        session,
        "compaction/completed",
        trigger=trigger,
        summarized_messages=len(prefix),
        kept_messages=len(kept),
        summary_chars=len(summary),
        boundary=new_boundary,
        duration_ms=elapsed_ms,
        total_tokens=usage.total_tokens if usage is not None else None,
    )
    return CompactionResult(
        summarized_messages=len(prefix),
        kept_messages=len(kept),
        summary_chars=len(summary),
        boundary=new_boundary,
        trigger=trigger,
        usage=usage,
    )
