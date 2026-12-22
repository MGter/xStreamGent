"""对话区条目：把会话历史与实时回调统一成可序列化的条目，推给浏览器渲染。"""

from __future__ import annotations

import itertools
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from xsgent.agent.session import Session, is_checkpoint_message
from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import StatusPhase, StatusTracker, format_elapsed, phase_label
from xsgent.tui.formatting import (
    call_brief,
    change_view,
    looks_like_diff,
    opens_by_default,
    prettify_arguments,
    split_numbered_lines,
)
from xsgent.tui.widgets import read_file_lexer, usage_line

REPLAY_LIMIT = 200  # 打开会话时最多回放的消息条数
_ARGS_MAX_CHARS = 100_000  # 详情与审批里展示的参数上限：审批必须看得到完整命令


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
        first = result[:200].strip().splitlines()
        self.data.update(
            status="error" if result.startswith("错误：") else "success",
            summary=first[0] if first else "（空输出）",
            elapsed=format_elapsed(elapsed, precise=True) if elapsed and elapsed >= 0.05 else "",
            hiddenLines=max(0, len(result.splitlines()) - 1),
        )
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
    args = ""
    if call is not None:
        args = call_brief(call)
    return Item(item_id, "tool", {"name": name, "args": args, "status": status}, call=call)


def replay_items(
    messages: list[Any],
    *,
    user_name: str,
    agent_name: str,
    start: int = 0,
    running: bool = False,
) -> list[Item]:
    """历史消息 → 条目；id 由消息序号决定，重复调用结果稳定。"""
    items: list[Item] = []
    pending: dict[str, Item] = {}
    for index, message in enumerate(messages[start:], start):
        data = cast(dict[str, Any], message)
        role, content = data.get("role"), data.get("content")
        text = content if isinstance(content, str) else ""
        if role == "user" and is_checkpoint_message(message):
            note = {"level": "info", "text": "（更早的对话已压缩为检查点摘要）"}
            items.append(Item(f"m{index}", "system", note))
        elif role in ("user", "assistant") and text:
            name = user_name if role == "user" else agent_name
            items.append(Item(f"m{index}", role, {"name": name, "text": text}, message=message))
        if role == "assistant":
            for number, raw in enumerate(data.get("tool_calls") or []):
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
            item = pending.pop(str(data.get("tool_call_id", "")), None)
            if item is None:
                item = tool_item(f"m{index}", None, status="")
                items.append(item)
            item.finish(text)
    return items


class WebRenderer:
    """与 TuiRenderer 同名的方法集合：更新条目列表，并把变化发布给正在看的浏览器。"""

    def __init__(self, session: Session, publish: Callable[[dict[str, Any]], None]) -> None:
        self.user_name = session.user_name
        self.agent_name = session.agent_name
        self.items: list[Item] = []
        self.last_call: ToolCall | None = None
        self._publish = publish
        self._ids = itertools.count(1)
        self._stream: Item | None = None
        self._pending: dict[str, Item] = {}
        self._usage: tuple[Item, TokenUsage, TokenUsage] | None = None
        self._tracker = StatusTracker()
        self._elapsed: float | None = None
        self._model = ""
        self._permission = ""

    def replay(self, session: Session) -> None:
        """用会话历史重建条目（打开会话、/clear 之后）。"""
        messages = session.messages
        start = max(0, len(messages) - REPLAY_LIMIT)
        self.items = replay_items(
            messages, user_name=session.user_name, agent_name=session.agent_name, start=start
        )
        if start:
            text = f"只显示最近 {len(messages) - start} 条消息（共 {len(messages)} 条历史）。"
            self.items.insert(0, Item("replay-limit", "system", {"level": "info", "text": text}))
        self._stream = None
        self._pending.clear()
        self._usage = None

    def find(self, item_id: str) -> Item | None:
        return next((item for item in reversed(self.items) if item.id == item_id), None)

    def _add(self, kind: str, data: dict[str, Any], item: Item | None = None) -> Item:
        item = item or Item(f"r{next(self._ids)}", kind, data)
        self.items.append(item)
        self._publish({"type": "item", "item": item.payload()})
        return item

    def _update(self, item: Item) -> None:
        self._publish({"type": "item", "item": item.payload()})

    def status_payload(self) -> dict[str, Any]:
        snapshot = self._tracker.snapshot()
        return {
            "active": snapshot.active,
            "label": phase_label(snapshot.phase, snapshot.detail) if snapshot.active else "",
            "waiting": snapshot.phase is StatusPhase.AWAITING_APPROVAL,
            "turn": snapshot.turn_elapsed,
            "phase": snapshot.phase_elapsed,
        }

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

    def user(self, message: str) -> None:
        self._stream = None
        self._usage = None
        self._add("user", {"name": self.user_name, "text": message})

    def text(self, chunk: str) -> None:
        if not chunk:
            return
        if self._stream is None:
            self._stream = self._add("assistant", {"name": self.agent_name, "text": chunk})
            return
        self._stream.data["text"] += chunk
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

    def _usage_text(self, turn: TokenUsage, total: TokenUsage, elapsed: float | None) -> str:
        return usage_line(
            turn, total, model=self._model, permission=self._permission, elapsed=elapsed
        )

    def usage(self, turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
        self._stream = None
        text = self._usage_text(turn_usage, total_usage, None)
        self._usage = (self._add("usage", {"text": text}), turn_usage, total_usage)

    def _system(self, level: str, message: str) -> None:
        self._stream = None
        self._add("system", {"level": level, "text": message, "open": opens_by_default(message)})

    def notice(self, message: str) -> None:
        self._system("notice", message)

    def warning(self, message: str) -> None:
        self._system("warning", message)

    def error(self, message: str) -> None:
        self._system("error", message)

    def info(self, message: str, *, style: str = "dim") -> None:
        del style
        self._system("info", message)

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
        if (before.phase, before.detail) != (after.phase, after.detail):
            self._publish_status()

    def stop_status(self, *, completed: bool = True, show_elapsed: bool = True) -> None:
        del completed, show_elapsed
        if self._tracker.active:
            self._elapsed = self._tracker.finish()
            self._publish_status()

    def finish(self, *, completed: bool = True) -> None:
        self.stop_status()
        self._stream = None
        if completed and self._usage is not None and (self._elapsed or 0) >= 0.05:
            item, turn, total = self._usage
            item.data["text"] = self._usage_text(turn, total, self._elapsed)
            self._update(item)
        for item in self._pending.values():  # 被中断的调用不再显示执行中
            item.finish("（没有记录到结果）")
            self._update(item)
        self._pending.clear()


def relative_label(path: Path, root: Path) -> str:
    """工作区内的相对路径；根目录为空串。"""
    text = path.relative_to(root).as_posix()
    return "" if text == "." else text
