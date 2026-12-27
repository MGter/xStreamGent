"""会话中断恢复与消息配对修复：自动补齐悬空 tool_calls，避免非法消息序列。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from xsgent.agent.settlement import tool_call_may_have_side_effects

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

    from xsgent.agent.session import Session, TurnClaim

RECOVERED_UNKNOWN_MESSAGE = (
    "中断恢复：该操作可能已产生实际效果、结果未知；请先检查目标状态，避免重复执行。"
)
RECOVERED_READ_ONLY_MESSAGE = "中断恢复：未记录到工具结果（只读操作未产生副作用）。"


@dataclass(frozen=True)
class RecoveryReport:
    """一次中断恢复检查/修复的结果摘要。"""

    repaired_call_ids: tuple[str, ...]
    unknown_call_ids: tuple[str, ...]
    had_dangling: bool
    persisted: bool
    interrupted_claim: TurnClaim | None = None


def _extract_tool_calls(message: ChatCompletionMessageParam) -> list[tuple[str, str, str]]:
    """从 assistant 消息中提取 ``(id, name, arguments)`` 列表；无有效调用返回空列表。"""
    data = cast(dict[str, Any], message)
    if data.get("role") != "assistant":
        return []
    raw_calls = data.get("tool_calls")
    if not isinstance(raw_calls, list) or not raw_calls:
        return []
    extracted: list[tuple[str, str, str]] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id:
            continue
        fn = item.get("function")
        name = fn.get("name") if isinstance(fn, dict) else ""
        args = fn.get("arguments") if isinstance(fn, dict) else ""
        extracted.append(
            (
                call_id,
                name if isinstance(name, str) else "",
                args if isinstance(args, str) else "",
            )
        )
    return extracted


def _synthetic_tool_message(
    call_id: str, name: str, arguments: str
) -> tuple[ChatCompletionMessageParam, bool]:
    """为缺失结果的 tool_call 构造合成 tool 消息，返回 ``(message, is_unknown)``。"""
    unknown = tool_call_may_have_side_effects(name, arguments)
    content = RECOVERED_UNKNOWN_MESSAGE if unknown else RECOVERED_READ_ONLY_MESSAGE
    message = cast(
        "ChatCompletionMessageParam",
        {"role": "tool", "tool_call_id": call_id, "content": content},
    )
    return message, unknown


def ensure_messages_paired(
    messages: Sequence[ChatCompletionMessageParam],
) -> tuple[list[ChatCompletionMessageParam], list[str]]:
    """检查并修复所有缺失紧邻 ``role=tool`` 结果的 ``assistant(tool_calls)``。

    若全部消息已完整配对，当输入为 ``list`` 时直接原样返回（零拷贝）及空列表。
    """
    n = len(messages)
    idx = 0
    repaired_ids: list[str] = []
    out: list[ChatCompletionMessageParam] | None = None

    while idx < n:
        msg = messages[idx]
        calls = _extract_tool_calls(msg)
        if not calls:
            if out is not None:
                out.append(msg)
            idx += 1
            continue

        # 扫描紧随该 assistant 之后的连续 tool 消息
        end = idx + 1
        seen_ids: set[str] = set()
        while end < n and cast(dict[str, Any], messages[end]).get("role") == "tool":
            tid = cast(dict[str, Any], messages[end]).get("tool_call_id")
            if isinstance(tid, str) and tid:
                seen_ids.add(tid)
            end += 1

        missing = [item for item in calls if item[0] not in seen_ids]
        if missing:
            if out is None:
                out = list(messages[:idx])
            out.extend(messages[idx:end])
            for call_id, name, args in missing:
                synth, _ = _synthetic_tool_message(call_id, name, args)
                out.append(synth)
                repaired_ids.append(call_id)
        elif out is not None:
            out.extend(messages[idx:end])

        idx = end

    if out is None:
        return (messages if isinstance(messages, list) else list(messages)), []
    return out, repaired_ids


def _trailing_dangling_calls(
    messages: Sequence[ChatCompletionMessageParam],
) -> list[tuple[str, str, str]]:
    """返回会话末尾悬空（无对应 tool 结果且其后无 user/assistant）的调用列表。"""
    end = len(messages)
    if end == 0:
        return []
    pos = end - 1
    seen_ids: set[str] = set()
    while pos >= 0 and cast(dict[str, Any], messages[pos]).get("role") == "tool":
        tid = cast(dict[str, Any], messages[pos]).get("tool_call_id")
        if isinstance(tid, str) and tid:
            seen_ids.add(tid)
        pos -= 1
    if pos < 0:
        return []
    calls = _extract_tool_calls(messages[pos])
    if not calls:
        return []
    return [item for item in calls if item[0] not in seen_ids]


def recover_interrupted_session(
    session: Session,
    *,
    persist: bool = True,
    check_lease: bool = True,
) -> RecoveryReport:
    """检查并自动补齐会话末尾因崩溃/中断遗留的悬空 ``tool_calls`` 与 ``turn/claim``（幂等）。

    当 ``check_lease=True`` 且租约正被其他进程持有时，绝不修改内存会话或落盘，
    仅返回 ``had_dangling=True, persisted=False``（即使 ``persist=False`` 也不动只读视图）。
    无活跃租约时，悬空的 ``turn/claim`` 会被闭合为 ``turn/finish(interrupted)``。
    """
    missing = _trailing_dangling_calls(session.messages)
    claim = session.active_turn_claim
    if not missing and claim is None:
        return RecoveryReport(
            repaired_call_ids=(),
            unknown_call_ids=(),
            had_dangling=False,
            persisted=False,
            interrupted_claim=None,
        )

    if check_lease and session.store is not None and session.store.is_lease_held(session.id):
        return RecoveryReport(
            repaired_call_ids=(),
            unknown_call_ids=(),
            had_dangling=True,
            persisted=False,
            interrupted_claim=None,
        )

    repaired_ids: list[str] = []
    unknown_ids: list[str] = []
    for call_id, name, args in missing:
        synth, is_unknown = _synthetic_tool_message(call_id, name, args)
        if persist:
            session.append_message(synth)
        else:
            session.messages.append(synth)
        repaired_ids.append(call_id)
        if is_unknown:
            unknown_ids.append(call_id)

    interrupted: TurnClaim | None = claim
    if claim is not None:
        if persist:
            session.finish_turn(claim.turn_id, outcome="interrupted")
        else:
            session.active_turn_claim = None

    if persist:
        payload: dict[str, Any] = {
            "repaired_call_ids": repaired_ids,
            "unknown_call_ids": unknown_ids,
            "reason": "interrupted",
        }
        if interrupted is not None:
            payload["interrupted_turn_id"] = interrupted.turn_id
            payload["interrupted_request_id"] = interrupted.request_id
        session.record_telemetry("session/recovered", payload)
        from xsgent.agent.trace_audit import record_trace_event

        record_trace_event(
            session,
            "recovery/attempted",
            reason="interrupted",
            repaired_call_ids=repaired_ids,
            unknown_call_ids=unknown_ids,
            repaired_count=len(repaired_ids),
            unknown_count=len(unknown_ids),
        )

    return RecoveryReport(
        repaired_call_ids=tuple(repaired_ids),
        unknown_call_ids=tuple(unknown_ids),
        had_dangling=True,
        persisted=persist,
        interrupted_claim=interrupted,
    )
