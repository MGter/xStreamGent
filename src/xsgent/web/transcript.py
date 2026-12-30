"""对话区条目：把会话历史与实时回调统一成可序列化的条目，推给浏览器渲染。"""

from __future__ import annotations

import itertools
import json
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from xsgent.agent.ask_tool import (
    ASK_TOOL_NAME,
    parse_ask_selected_label,
    summarize_ask_result,
)
from xsgent.agent.session import Session, UsageSample, is_checkpoint_message
from xsgent.app.downloads import file_argument
from xsgent.app.view.display import clean_user_replay_text, read_file_lexer, usage_line
from xsgent.app.view.formatting import (
    call_brief,
    change_view,
    looks_like_diff,
    opens_by_default,
    prettify_arguments,
    split_numbered_lines,
)
from xsgent.attachments import extract_file_attachments, extract_message_parts
from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import (
    StatusActivity,
    StatusPhase,
    StatusSnapshot,
    StatusTracker,
    activity_for_phase,
    format_elapsed,
    format_tokens,
    status_label,
)

REPLAY_LIMIT = 200  # 打开会话时最多回放的消息条数


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


_ARGS_MAX_CHARS = 100_000  # 详情与审批里展示的参数上限：审批必须看得到完整命令


def _step_usage_text(usage: TokenUsage, elapsed: float) -> str:
    """模型调用结束后的本步小字：耗时、上下行 token，有缓存/思考时附注。"""
    text = (
        f"耗时 {format_elapsed(elapsed, precise=True)} · "
        f"↑ {format_tokens(usage.prompt_tokens)} ↓ {format_tokens(usage.completion_tokens)}"
    )
    extras: list[str] = []
    if usage.cached_tokens:
        extras.append(f"缓存命中 {format_tokens(usage.cached_tokens)}")
    if usage.reasoning_tokens:
        extras.append(f"思考 {format_tokens(usage.reasoning_tokens)}")
    if extras:
        text += f"（{'，'.join(extras)}）"
    return text


def _parse_ask_call(call: ToolCall | None) -> dict[str, Any] | None:
    """解析 ask_user 工具调用参数，供对话行折叠与展开展示（不直接暴露原始 JSON）。"""
    if call is None or call.name != ASK_TOOL_NAME:
        return None
    try:
        parsed = json.loads(call.arguments or "{}")
    except (json.JSONDecodeError, TypeError):
        return {"header": "", "question": "", "options": []}
    if not isinstance(parsed, dict):
        return {"header": "", "question": "", "options": []}
    raw_options = parsed.get("options")
    options: list[dict[str, Any]] = []
    if isinstance(raw_options, list):
        for item in raw_options:
            if not isinstance(item, dict):
                continue
            options.append(
                {
                    "label": str(item.get("label") or "").strip(),
                    "description": str(item.get("description") or "").strip(),
                    "recommended": item.get("recommended") is True,
                }
            )
    return {
        "header": str(parsed.get("header") or "").strip(),
        "question": str(parsed.get("question") or "").strip(),
        "options": options,
    }


@dataclass(eq=False)
class Item:
    """对话区的一条；``data`` 直接发给浏览器，其余字段只在服务端用。"""

    id: str
    kind: str  # user / assistant / tool / usage / system
    data: dict[str, Any] = field(default_factory=dict)
    call: ToolCall | None = None
    result: str | None = None
    message: Any = None  # 对应的会话消息对象（回放时填入），分支时用
    started: float = 0.0

    def payload(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, **self.data}

    def finish(self, result: str, *, elapsed: float | None = None) -> None:
        self.result = result
        is_ask = self.call is not None and self.call.name == ASK_TOOL_NAME
        first = result[:200].strip().splitlines()
        summary = summarize_ask_result(result) if is_ask else (first[0] if first else "（空输出）")
        self.data.update(
            status="error" if result.startswith("错误：") else "success",
            summary=summary,
            elapsed=format_elapsed(elapsed, precise=True) if elapsed and elapsed >= 0.05 else "",
            hiddenLines=0 if is_ask else max(0, len(result.splitlines()) - 1),
        )
        if elapsed is not None and elapsed > 0:
            self.data["elapsedSec"] = round(elapsed, 3)
        change = change_view(self.call, result)
        if change is not None:  # 改文件：增删随条目一起下发，浏览器默认展开
            change_data: dict[str, Any] = {
                "path": change.path,
                "newFile": change.new_file,
                "added": change.added,
                "removed": change.removed,
                "lines": list(change.lines),
                "truncated": change.truncated,
                "hiddenLines": change.hidden_lines,
            }
            if change.hidden_lines > 0:
                change_data["fullLines"] = list(change.full_lines)
            self.data["change"] = change_data

    def details(self) -> dict[str, Any]:
        """展开工具行时才取的完整内容：参数、结果以及怎么显示它。"""
        result = self.result or ""
        ask_meta = _parse_ask_call(self.call)
        if ask_meta is not None:
            return {
                "format": "ask",
                "header": ask_meta["header"],
                "question": ask_meta["question"],
                "options": ask_meta["options"],
                "selectedLabel": parse_ask_selected_label(result) or "",
                "summary": summarize_ask_result(result),
                "text": result,
                "isError": result.startswith("错误："),
            }
        view: dict[str, Any] = {"format": "text", "text": result}
        if not result.startswith("错误："):
            if looks_like_diff(result):
                view["format"] = "diff"
            elif read_file_lexer(self.call) is not None:
                numbered = split_numbered_lines(result)
                header, code, start = numbered if numbered is not None else ("", result, 0)
                path = json.loads(cast(ToolCall, self.call).arguments)["path"]
                view = {
                    "format": "code",
                    "text": code,
                    "start": start,
                    "header": header,
                    "path": path,
                }
        if self.call is not None:
            view["arguments"] = prettify_arguments(self.call, max_chars=_ARGS_MAX_CHARS)
        return view


def tool_item(item_id: str, call: ToolCall | None, *, status: str) -> Item:
    name = call.name if call is not None else "工具结果"
    data: dict[str, Any] = {"name": name, "args": "", "status": status}
    if call is not None:
        ask_meta = _parse_ask_call(call)
        if ask_meta is not None:
            data["args"] = ask_meta["header"] or ask_meta["question"] or "等待选择"
            data["ask"] = {
                "header": ask_meta["header"],
                "question": ask_meta["question"],
            }
        else:
            data["args"] = call_brief(call)
            file = file_argument(call.name, call.arguments)
            if file is not None:
                data["file"] = file
    return Item(item_id, "tool", data, call=call)


def replay_items(
    messages: list[Any],
    *,
    user_name: str,
    agent_name: str,
    start: int = 0,
    running: bool = False,
    feedback: dict[int, str] | None = None,
    raw_index_fn: Callable[[int], int | None] | None = None,
    usage_for_raw_fn: Callable[[int], UsageSample | None] | None = None,
    timestamp_for_raw_fn: Callable[[int], str | None] | None = None,
    tool_durations_ms: Mapping[str, int] | None = None,
    default_model: str = "",
    permission_label: str = "",
    session_id: str = "",
) -> list[Item]:
    """历史消息 → 条目；id 由消息序号决定，重复调用结果稳定。"""
    items: list[Item] = []
    pending: dict[str, Item] = {}
    last_assistant_in_turn: Item | None = None
    running_total = TokenUsage()
    turn_usage = TokenUsage()
    turn_elapsed_sec = 0.0
    last_turn_sample: UsageSample | None = None
    last_turn_msg_idx = -1

    def flush_turn_usage() -> None:
        nonlocal turn_usage, turn_elapsed_sec, last_turn_sample, last_turn_msg_idx
        if last_turn_sample is None:
            return
        usage_data: dict[str, Any] = {
            "final": True,
            "text": usage_line(
                turn_usage,
                running_total,
                model=last_turn_sample.model or default_model,
                permission=permission_label,
                elapsed=turn_elapsed_sec if turn_elapsed_sec >= 0.05 else None,
                tok_per_s=last_turn_sample.tok_per_s,
            ),
            "promptTokens": turn_usage.prompt_tokens,
            "completionTokens": turn_usage.completion_tokens,
            "totalTokens": turn_usage.total_tokens,
            "cachedTokens": turn_usage.cached_tokens,
        }
        if turn_elapsed_sec > 0:
            usage_data["elapsedSec"] = round(turn_elapsed_sec, 3)
        end_idx = last_turn_msg_idx if last_turn_msg_idx >= 0 else 0
        items.append(Item(f"m{end_idx}-usage", "usage", usage_data))
        turn_usage = TokenUsage()
        turn_elapsed_sec = 0.0
        last_turn_sample = None
        last_turn_msg_idx = -1

    for index, message in enumerate(messages[start:], start):
        data = cast(dict[str, Any], message)
        role, content = data.get("role"), data.get("content")
        if role == "user":
            text, images = extract_message_parts(content)
        else:
            text = content if isinstance(content, str) else ""
            images = []
        if role == "user" and is_checkpoint_message(message):
            note = {"level": "info", "text": "（更早的对话已压缩为检查点摘要）"}
            items.append(Item(f"m{index}", "system", note))
        elif role == "user" and (text or images):
            display_text, is_sys_note = clean_user_replay_text(text)
            if is_sys_note and not images:
                items.append(Item(f"m{index}", "system", {"level": "info", "text": display_text}))
                continue
            if last_assistant_in_turn is not None:
                last_assistant_in_turn.data["ratable"] = True
                last_assistant_in_turn = None
            flush_turn_usage()
            clean_text, parsed_files = extract_file_attachments(display_text, session_id=session_id)
            payload: dict[str, Any] = {"name": user_name, "text": clean_text}
            raw_idx = raw_index_fn(index) if raw_index_fn is not None else index
            if timestamp_for_raw_fn is not None and raw_idx is not None:
                msg_at = timestamp_for_raw_fn(raw_idx)
                if msg_at:
                    payload["at"] = msg_at
            if images:
                payload["images"] = images
            if parsed_files:
                payload["files"] = parsed_files
            items.append(Item(f"m{index}", "user", payload, message=message))
        elif role == "assistant" and text:
            item_data: dict[str, Any] = {"name": agent_name, "text": text}
            raw_idx = raw_index_fn(index) if raw_index_fn is not None else index
            if timestamp_for_raw_fn is not None and raw_idx is not None:
                msg_at = timestamp_for_raw_fn(raw_idx)
                if msg_at:
                    item_data["at"] = msg_at
            if feedback and raw_idx is not None and raw_idx in feedback:
                item_data["feedback"] = feedback[raw_idx]
                item_data["ratable"] = True
            item = Item(f"m{index}", "assistant", item_data, message=message)
            items.append(item)
            last_assistant_in_turn = item
        if role == "assistant":
            raw_idx = raw_index_fn(index) if raw_index_fn is not None else index
            tool_calls = data.get("tool_calls") or []
            sample = (
                usage_for_raw_fn(raw_idx)
                if usage_for_raw_fn is not None and raw_idx is not None
                else None
            )
            if sample is not None:
                sample_usage = TokenUsage(
                    prompt_tokens=sample.prompt_tokens,
                    completion_tokens=sample.completion_tokens,
                    total_tokens=sample.total_tokens,
                    cached_tokens=sample.cached_tokens,
                    reasoning_tokens=sample.reasoning_tokens,
                )
                step_sec = (sample.duration_ms or 0) / 1000.0
                running_total = running_total + sample_usage
                turn_usage = turn_usage + sample_usage
                turn_elapsed_sec += step_sec
                last_turn_sample = sample
                if tool_calls:
                    items.append(
                        Item(
                            f"m{index}-step",
                            "system",
                            {
                                "level": "info",
                                "text": _step_usage_text(sample_usage, step_sec),
                                "open": False,
                                "stepUsage": True,
                                "elapsedSec": round(max(0.0, step_sec), 3),
                                "promptTokens": sample.prompt_tokens,
                                "completionTokens": sample.completion_tokens,
                                "totalTokens": sample.total_tokens,
                                "cachedTokens": sample.cached_tokens,
                                "reasoningTokens": sample.reasoning_tokens,
                            },
                        )
                    )
            last_turn_msg_idx = index
            for number, raw in enumerate(tool_calls):
                function = raw.get("function") if isinstance(raw, dict) else None
                if not isinstance(function, dict):
                    continue
                call = ToolCall(
                    id=str(raw.get("id", "")),
                    name=str(function.get("name", "")),
                    arguments=str(function.get("arguments", "")),
                )
                item = tool_item(f"m{index}-{number}", call, status="running" if running else "")
                pending[call.id] = item
                items.append(item)
        elif role == "tool":
            call_id = str(data.get("tool_call_id", ""))
            item = pending.pop(call_id, None)
            if item is None:
                item = tool_item(f"m{index}", None, status="")
                items.append(item)
            dur_ms = tool_durations_ms.get(call_id) if tool_durations_ms is not None else None
            tool_elapsed = dur_ms / 1000.0 if dur_ms is not None and dur_ms > 0 else None
            item.finish(text, elapsed=tool_elapsed)
            if tool_elapsed is not None:
                turn_elapsed_sec += tool_elapsed
            last_turn_msg_idx = index
    if last_assistant_in_turn is not None and not running:
        last_assistant_in_turn.data["ratable"] = True
    if not running:
        flush_turn_usage()
    return items


class WebRenderer:
    """与 TuiRenderer 同名的方法集合：更新条目列表，并把变化发布给正在看的浏览器。"""

    def __init__(
        self,
        session: Session,
        publish: Callable[[dict[str, Any]], None],
        *,
        on_usage_updated: Callable[[], None] | None = None,
        on_transcript_changed: Callable[[], None] | None = None,
    ) -> None:
        self._session = session
        self.user_name = session.user_name
        self.agent_name = session.agent_name
        self.items: list[Item] = []
        self.last_call: ToolCall | None = None
        self._publish = publish
        self._on_usage_updated = on_usage_updated
        self._on_transcript_changed = on_transcript_changed
        self._ids = itertools.count(1)
        self._stream: Item | None = None
        self._pending: dict[str, Item] = {}
        self._usage: tuple[Item, TokenUsage, TokenUsage, float | None] | None = None
        self._tracker = StatusTracker()
        self._elapsed: float | None = None
        self._model = ""
        self._permission = ""
        self._last_rate_push = 0.0
        self._privacy_events: deque[dict[str, Any]] = deque(maxlen=1000)

    def privacy_event(self, event: dict[str, Any]) -> None:
        """Only safe counter events from the current authorized session renderer."""
        from xsgent.agent.privacy_context import safe_privacy_event

        projected = safe_privacy_event(event)
        if projected is None:
            return
        self._privacy_events.append(projected)
        self._publish(projected)

    def privacy_events(self) -> list[dict[str, Any]]:
        return list(self._privacy_events)

    def _mark_changed(self) -> None:
        if self._on_transcript_changed is not None:
            self._on_transcript_changed()

    @staticmethod
    def build_replay_items(session: Session) -> list[Item]:
        """纯计算构造历史回放条目列表（可在后台线程执行，不触碰事件循环）。"""
        messages = session.messages
        start = max(0, len(messages) - REPLAY_LIMIT)
        items = replay_items(
            messages,
            user_name=session.user_name,
            agent_name=session.agent_name,
            start=start,
            feedback=session.feedback,
            raw_index_fn=session.raw_index_for,
            usage_for_raw_fn=session.step_usage_for,
            timestamp_for_raw_fn=session.message_timestamp_for,
            tool_durations_ms=session.tool_durations_ms,
            default_model=session.model or "",
            permission_label=session.permission.preset_name or session.permission.sandbox.value,
            session_id=session.id,
        )
        if start:
            text = f"只显示最近 {len(messages) - start} 条消息（共 {len(messages)} 条历史）。"
            items.insert(0, Item("replay-limit", "system", {"level": "info", "text": text}))
        return items

    def replay(self, session: Session, *, prebuilt: list[Item] | None = None) -> None:
        """用会话历史重建条目（打开会话、/clear 之后）。"""
        self.items = prebuilt if prebuilt is not None else self.build_replay_items(session)
        self._stream = None
        self._pending.clear()
        self._usage = None
        self._mark_changed()

    def find(self, item_id: str) -> Item | None:
        return next((item for item in reversed(self.items) if item.id == item_id), None)

    def _add(self, kind: str, data: dict[str, Any], item: Item | None = None) -> Item:
        item = item or Item(f"r{next(self._ids)}", kind, data)
        self.items.append(item)
        self._mark_changed()
        self._publish({"type": "item", "item": item.payload()})
        return item

    def _update(self, item: Item) -> None:
        self._mark_changed()
        self._publish({"type": "item", "item": item.payload()})

    def update_item(self, item: Item) -> None:
        """推送条目最新状态（例如点赞/点踩更新）。"""
        self._update(item)

    def status_payload(self) -> dict[str, Any]:
        """当前回合的活动状态快照（Web 状态行用：活动种类、文案、本步耗时与上下行 token）。"""
        snapshot = self._tracker.snapshot()
        activity = snapshot.activity
        if snapshot.active and activity is StatusActivity.IDLE:
            activity = activity_for_phase(snapshot.phase)  # 兼容只发旧 phase 的回调
        detail = (
            snapshot.activity_detail
            if snapshot.activity is not StatusActivity.IDLE
            else snapshot.detail
        )
        return {
            "active": snapshot.active,
            "label": status_label(snapshot) if snapshot.active else "",
            "waiting": snapshot.paused
            or snapshot.phase in (StatusPhase.AWAITING_APPROVAL, StatusPhase.AWAITING_USER),
            "turn": snapshot.turn_elapsed,
            "phase": snapshot.phase_elapsed,
            "kind": activity.value if snapshot.active else StatusActivity.IDLE.value,
            "detail": detail if snapshot.active else "",
            "step": snapshot.step_elapsed,
            "up": snapshot.tokens_up,
            "down": snapshot.tokens_down,
            "estimated": snapshot.tokens_estimated,
            "paused": snapshot.paused,
            "rate": round(snapshot.live_tok_per_s, 1) if snapshot.live_tok_per_s > 0 else 0.0,
            "out": snapshot.live_output_tokens,
        }

    @staticmethod
    def _status_signature(snapshot: StatusSnapshot) -> tuple[Any, ...]:
        """判断两次快照之间是否值得推一次 status 事件。"""
        return (
            snapshot.phase,
            snapshot.detail,
            snapshot.activity,
            snapshot.activity_detail,
            snapshot.tokens_up,
            snapshot.tokens_down,
            snapshot.tokens_estimated,
            snapshot.paused,
        )

    def _publish_status(self) -> None:
        self._publish({"type": "status", "status": self.status_payload()})

    def cancel_message(self) -> str:
        if self._elapsed is not None and self._elapsed >= 0.05:
            return f"已取消本轮（耗时 {format_elapsed(self._elapsed, precise=True)}）。"
        return "已取消本轮。"

    # ---- ChatRenderer 接口 --------------------------------------------------------

    def set_names(self, *, user_name: str | None = None, agent_name: str | None = None) -> None:
        self.user_name = user_name if user_name is not None else self.user_name
        self.agent_name = agent_name if agent_name is not None else self.agent_name

    def set_context(self, *, model: str | None = None, permission: str | None = None) -> None:
        self._model = model if model is not None else self._model
        self._permission = permission if permission is not None else self._permission

    def user(
        self,
        message: str,
        *,
        images: Sequence[str] = (),
        files: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self._stream = None
        self._usage = None
        data: dict[str, Any] = {"name": self.user_name, "text": message, "at": _now_iso()}
        if images:
            data["images"] = list(images)
        if files:
            data["files"] = [dict(f) for f in files]
        self._add("user", data)

    def text(self, chunk: str) -> None:
        if not chunk:
            return
        if self._stream is None:
            self._stream = self._add(
                "assistant", {"name": self.agent_name, "text": chunk, "at": _now_iso()}
            )
            return
        self._stream.data["text"] += chunk
        self._mark_changed()
        self._publish({"type": "delta", "id": self._stream.id, "text": chunk})

    def tool_call(self, call: ToolCall) -> None:
        self.last_call = call
        self._stream = None
        item = tool_item(f"r{next(self._ids)}", call, status="running")
        item.started = time.monotonic()
        self._pending[call.id or f"_anon_{id(call)}"] = item
        self._add("tool", {}, item)

    def tool_result(self, call: ToolCall, result: str) -> None:
        self._stream = None
        item = self._pending.pop(call.id or f"_anon_{id(call)}", None)
        if item is None:
            item = tool_item(f"r{next(self._ids)}", call, status="")
            item.finish(result)
            self._add("tool", {}, item)
            return
        item.finish(result, elapsed=time.monotonic() - item.started)
        self._update(item)

    def _usage_text(
        self,
        turn: TokenUsage,
        total: TokenUsage,
        elapsed: float | None,
        tok_per_s: float | None = None,
    ) -> str:
        return usage_line(
            turn,
            total,
            model=self._model,
            permission=self._permission,
            elapsed=elapsed,
            tok_per_s=tok_per_s,
        )

    def usage(self, turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
        self._stream = None
        if self._usage is not None:
            prev_item = self._usage[0]
            prev_item.data.pop("final", None)
            prev_item.data["intermediate"] = True
            self._update(prev_item)
        tok_per_s = (
            self._session.usage_history[-1].tok_per_s if self._session.usage_history else None
        )
        text = self._usage_text(turn_usage, total_usage, None, tok_per_s)
        usage_data: dict[str, Any] = {
            "text": text,
            "promptTokens": turn_usage.prompt_tokens,
            "completionTokens": turn_usage.completion_tokens,
            "totalTokens": turn_usage.total_tokens,
            "cachedTokens": turn_usage.cached_tokens,
        }
        self._usage = (self._add("usage", usage_data), turn_usage, total_usage, tok_per_s)
        if self._on_usage_updated is not None:
            self._on_usage_updated()

    def _system(
        self,
        level: str,
        message: str,
        *,
        folded: bool = False,
        action: dict[str, Any] | None = None,
    ) -> None:
        self._stream = None
        payload: dict[str, Any] = {
            "level": level,
            "text": message,
            "open": opens_by_default(message, folded=folded),
        }
        if action is not None:
            payload["action"] = action
        self._add("system", payload)

    def notice(self, message: str) -> None:
        self._system("notice", message)

    def warning(self, message: str) -> None:
        self._system("warning", message)

    def error(self, message: str, *, action: dict[str, Any] | None = None) -> None:
        self._system("error", message, action=action)

    def info(self, message: str, *, style: str = "dim", folded: bool = False) -> None:
        del style
        self._system("info", message, folded=folded)

    def aside(self, message: str) -> None:
        """运行中插进来的提示（排队、插话）：不打断正在流式输出的回答，否则排版会从中间断开。"""
        self._add("system", {"level": "info", "text": message})

    def start_status(self) -> None:
        self._elapsed = None
        self._tracker.begin_turn()
        self._publish_status()

    def status(self, phase: StatusPhase, detail: str = "") -> None:
        before = self._tracker.snapshot()
        self._tracker.enter(phase, detail)
        after = self._tracker.snapshot()
        if self._status_signature(before) != self._status_signature(after):
            self._publish_status()

    def activity(self, activity: StatusActivity, detail: str = "") -> None:
        """切换细分活动（思考/生成/阅读/搜索/修改/执行/验证/委派/压缩/等待审批）。"""
        before = self._tracker.snapshot()
        self._tracker.enter_activity(activity, detail)
        after = self._tracker.snapshot()
        if self._status_signature(before) != self._status_signature(after):
            self._publish_status()

    def step_start(self, tokens_up: int = 0, *, estimated: bool = True) -> None:
        """新的模型调用开始：重置本步计时并写入估算上行 token。"""
        if not self._tracker.active:
            return
        self._last_rate_push = 0.0
        self._tracker.reset_step(tokens_up, estimated=estimated)
        self._publish_status()

    def step_update(self, tokens_down: int, *, estimated: bool = True) -> None:
        """流式输出期间更新本步已收到的下行 token 估算与实时速率。"""
        if not self._tracker.active:
            return
        before = self._tracker.snapshot()
        self._tracker.update_tokens_down(tokens_down, estimated=estimated)
        after = self._tracker.snapshot()
        if (before.tokens_down, before.tokens_estimated) != (
            after.tokens_down,
            after.tokens_estimated,
        ):
            self._publish_status()

    def reset_stream(self) -> None:
        self._tracker.reset_stream()
        self._last_rate_push = 0.0

    def record_stream_tokens(self, tokens_down: int) -> None:
        if not self._tracker.active:
            return
        self._tracker.record_stream_tokens(tokens_down)
        now = time.monotonic()
        if now - self._last_rate_push >= 0.25:
            self._last_rate_push = now
            self._publish_status()

    def step_usage(self, usage: TokenUsage, elapsed: float) -> None:
        """模型调用结束：token 换成真实值，并留一行耗时与用量的小字。"""
        if self._tracker.active:
            self._tracker.set_step_usage(usage.prompt_tokens, usage.completion_tokens)
            self._publish_status()
        self._stream = None
        message = _step_usage_text(usage, elapsed)
        self._add(
            "system",
            {
                "level": "info",
                "text": message,
                "open": opens_by_default(message),
                "stepUsage": True,
                "elapsedSec": round(max(0.0, elapsed), 3),
                "promptTokens": usage.prompt_tokens,
                "completionTokens": usage.completion_tokens,
                "totalTokens": usage.total_tokens,
                "cachedTokens": usage.cached_tokens,
                "reasoningTokens": usage.reasoning_tokens,
            },
        )

    def stop_status(self, *, completed: bool = True, show_elapsed: bool = True) -> None:
        del completed, show_elapsed
        if self._tracker.active:
            self._elapsed = self._tracker.finish()
            self._publish_status()

    def finish(self, *, completed: bool = True) -> None:
        self.stop_status()
        self._stream = None
        if completed:
            for item in reversed(self.items):
                if item.kind == "user":
                    break
                if item.kind == "assistant":
                    if not item.data.get("ratable"):
                        item.data["ratable"] = True
                        self._update(item)
                    break
        if completed and self._usage is not None:
            item, turn, total, tok_per_s = self._usage
            item.data["final"] = True
            item.data.pop("intermediate", None)
            if (self._elapsed or 0) >= 0.05:
                item.data["text"] = self._usage_text(turn, total, self._elapsed, tok_per_s)
                item.data["elapsedSec"] = round(self._elapsed or 0.0, 3)
            self._update(item)
        for item in self._pending.values():  # 被中断的调用不再显示执行中
            item.finish("（没有记录到结果）")
            self._update(item)
        self._pending.clear()


def relative_label(path: Path, root: Path) -> str:
    """工作区内的相对路径；根目录为空串。"""
    text = path.relative_to(root).as_posix()
    return "" if text == "." else text
