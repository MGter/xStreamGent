"""按根会话的追加顺序投影分支树。只保留展示字段，不缓存消息或工具参数。"""

from __future__ import annotations

import json
from threading import Lock
from typing import Any

from xsgent.agent.session import SessionStore
from xsgent.agent.storage import FileFingerprint
from xsgent.app.view.branch_names import BranchNames, model_label

_DECISIONS = {
    "auto_review": "自动评审",
    "branch_router": "判断信号去向",
    "goal_eval": "验收本轮目标",
}
_SIGNALS = {
    "branch_steer": "收到指令",
    "branch_signal": "收到信号",
    "branch_escalation": "收到升级信号",
    "branch_review": "收到验收退回意见",
}
_END = {
    "subagent/completed": "completed",
    "branch/completed": "completed",
    "branch/stopped": "cancelled",
    "branch/blocked": "blocked",
    "branch/closed": "closed",
}


def _text(value: Any, limit: int = 240) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _number(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


class SessionTree:
    """每个打开的视图持有一份。仅在查看分支树时增量续读，日志替换时重建。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._reset("")

    def _reset(self, session_id: str) -> None:
        self._session_id = session_id
        self._fp: FileFingerprint | None = None
        self._offset = 0
        self._tail = b""
        self._events: list[dict[str, Any]] = []
        self._turn = 0
        self._names = BranchNames()
        self._branches: dict[str, dict[str, Any]] = {}
        self._starts: dict[str, int] = {}
        self._ended: set[str] = set()
        self._pending: set[str] = set()
        self._returned = 0
        self._received: set[tuple[str, str, int]] = set()
        self._decisions: dict[str, dict[str, Any]] = {}
        self._signals: dict[str, str] = {}
        self._routers: dict[str, str] = {}

    def read(self, store: SessionStore, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            fp = store.fingerprint(session_id)
            if (
                session_id != self._session_id
                or fp is None
                or (
                    self._fp is not None
                    and self._fp != fp
                    and (self._fp.ino != fp.ino or self._fp.size >= fp.size)
                )
            ):
                self._reset(session_id)
            if self._fp != fp:
                delta = store.read_delta(session_id, self._offset, self._tail)
                if delta.offset - len(delta.data) != self._offset:
                    self._reset(session_id)
                for line in delta.data.splitlines():
                    try:
                        raw = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if isinstance(raw, dict):
                        self._apply(raw)
                self._offset, self._tail, self._fp = delta.offset, delta.tail_sig, fp
            return list(self._events)

    def _add(self, kind: str, branch: str, title: str, **fields: Any) -> None:
        event = {
            "id": f"event-{len(self._events)}",
            "kind": kind,
            "branch": branch,
            "title": title,
            "turn": self._turn,
        }
        event.update({key: value for key, value in fields.items() if value})
        self._events.append(event)

    def _apply(self, raw: dict[str, Any]) -> None:
        kind = _text(raw.get("type"))
        if kind == "turn/started":
            self._turn += 1
            self._returned = 0
            self._add("turn", "trunk", f"第 {self._turn} 轮")
        elif kind == "turn/completed":
            self._add(
                "answer",
                "trunk",
                "本轮结束",
                status=_text(raw.get("status")),
                summary=f"本轮收到 {self._returned} 份回传，仍有 {len(self._pending)} 项未回传",
            )
        elif kind == "user/choice":
            self._choice(raw)
        elif kind == "worktree/applied":
            wt = _text(raw.get("worktree_id"))
            if wt and raw.get("ok") is True and raw.get("check_only") is False:
                self._add("apply", "trunk", f"已应用工作树 · {wt}", worktree=wt)
        elif kind == "branch/injected":
            target = _text(raw.get("branch_id"))
            sender = _text(raw.get("sender"))
            if target and sender:
                signal_kind = _text(raw.get("kind"))
                self._add(
                    "signal",
                    target,
                    _SIGNALS.get(signal_kind, "收到消息"),
                    sources=[sender],
                    step=_number(raw.get("step")),
                    method=signal_kind,
                    summary=f"来源 · {sender}",
                )
        elif kind == "branch/signal":
            signal_id = _text(raw.get("signal_id"))
            source = _text(raw.get("source_branch"))
            if signal_id and source:
                self._signals[signal_id] = source
        elif kind == "branch/routed":
            self._routed(raw)
        elif kind in ("decision/started", "decision/completed"):
            self._decision(kind, raw)
        elif kind == "branch/received":
            self._join(raw)
        elif kind in ("branch/spawned", "subagent/started"):
            self._spawn(raw)
        elif kind in _END or kind in ("branch/started", "branch/model", "branch/usage"):
            branch = _text(raw.get("branch_id") or raw.get("child_id"))
            info = self._branches.get(branch)
            if not info:
                return
            if kind in ("branch/model", "branch/usage"):
                if kind == "branch/model" or not info["model"]:
                    info["model"] = _text(raw.get("model")) or info["model"]
                    info["modelLabel"] = model_label(
                        {**info, "response_model": raw.get("response_model")}
                    )
                    self._update_start(branch, **info)
            elif kind == "branch/started":
                run = _number(raw.get("turns")) or 1
                if branch in self._ended or run > info["run"]:
                    self._ended.discard(branch)
                    info.update(run=run, modelLabel=model_label(info))
                    self._starts[branch] = len(self._events)
                    self._add("resume", branch, **info, status="running")
                    if info["parent"] == "trunk":
                        self._pending.add(branch)
                else:
                    info["modelLabel"] = model_label(info)
                    self._update_start(branch, status="running", **info)
            elif branch not in self._ended:
                self._ended.add(branch)
                self._add(
                    "end",
                    branch,
                    **info,
                    status=_text(raw.get("status")) or _END[kind],
                    summary=_text(raw.get("error") or raw.get("reason") or raw.get("summary")),
                )

    def _choice(self, raw: dict[str, Any]) -> None:
        direction = _text(raw.get("direction")) or "custom"
        label = _text(raw.get("direction_label")) or direction
        outcome = _text(raw.get("outcome")) or "picked"
        selected_text = _text(raw.get("selected_text"))
        raw_options = raw.get("options")
        options = [
            {
                "text": _text(opt.get("text")),
                "direction": _text(opt.get("direction")) or "execute",
                "label": _text(opt.get("label")) or _text(opt.get("direction")) or "落地",
            }
            for opt in (raw_options if isinstance(raw_options, list) else [])
            if isinstance(opt, dict) and _text(opt.get("text"))
        ]
        sel_idx = raw.get("selected_index")
        latency_ms = _number(raw.get("latency_ms"))
        self._add(
            "choice",
            "trunk",
            f"决策记录 · {label}",
            direction=direction,
            directionLabel=label,
            outcome=outcome,
            source=_text(raw.get("source")) or "suggest",
            selectedText=selected_text,
            options=options,
            latencyMs=latency_ms,
            summary=selected_text,
        )
        if self._events:
            self._events[-1]["selectedIndex"] = sel_idx if isinstance(sel_idx, int) else -1

    def _update_start(self, branch: str, **fields: Any) -> None:
        # 已返回的快照可能还在 Web 线程编码，更新时替换整行。
        index = self._starts[branch]
        self._events[index] = {**self._events[index], **fields}

    def _spawn(self, raw: dict[str, Any]) -> None:
        child = _text(raw.get("child_id"))
        branch = _text(raw.get("branch_id")) or child
        if not branch or not child:
            return
        parent = _text(raw.get("parent") or raw.get("parent_branch_id")) or "trunk"
        self._starts[branch] = len(self._events)
        if parent == "trunk":
            self._pending.add(branch)
        info = self._branches[branch] = {
            "run": 1,
            "modelLabel": model_label({**raw, "status": raw.get("state")}),
            "title": self._names.add(child, raw),
            "parent": parent,
            "childId": child,
            "context": _text(raw.get("context_mode")),
            "worktree": _text(raw.get("worktree_id")),
            "worktreeOrigin": _text(raw.get("worktree_origin")),
            "model": _text(raw.get("model")),
        }
        self._ended.discard(branch)
        batch = _text(raw.get("batch_id"))
        step = _number(raw.get("step"))
        self._add(
            "spawn",
            branch,
            **info,
            step=step,
            status=_text(raw.get("state")) or "running",
            batch=f"{self._turn}:{parent}:{batch}" if batch else "",
            summary="" if step or raw.get("reviewer_of") else "历史记录未提供派发步骤",
        )

    def _decision(self, kind: str, raw: dict[str, Any]) -> None:
        key = _text(raw.get("decision_id"))
        if not key:
            return
        branch = f"decision:{key}"
        if kind == "decision/started":
            title = _DECISIONS.get(_text(raw.get("kind")), "独立判断")
            if tool := _text(raw.get("tool")):
                title += f" · {tool}"
            if raw.get("mode") == "snapshot_fork":
                title += " · 快照路由"
            elif raw.get("mode") == "micro_fork":
                title += " · 微路由"
            info = self._decisions[key] = {
                "title": title,
                "parent": _text(raw.get("parent")) or "trunk",
                "model": _text(raw.get("model")),
                "step": _number(raw.get("step")),
            }
            if router_id := _text(raw.get("router_id")):
                self._routers[router_id] = key
            sources = raw.get("sources")
            self._add(
                "decision",
                branch,
                **info,
                status="running",
                modelLabel=model_label(raw),
                sources=[_text(s) for s in sources if _text(s)]
                if isinstance(sources, list)
                else [],
            )
            return
        start = self._decisions.pop(key, None)
        if start is None:
            return
        summary = _text(raw.get("summary"))
        self._add(
            "end",
            branch,
            **start,
            status=_text(raw.get("status")),
            summary=summary,
            modelLabel=model_label({**start, **raw}),
            durationMs=_number(raw.get("duration_ms")),
            attempts=_number(raw.get("attempts")),
        )
        if raw.get("returned") is True:
            self._add(
                "join",
                start["parent"],
                f"{start['title']}返回",
                sources=[branch],
                summary=summary,
                model=start["model"],
            )

    def _routed(self, raw: dict[str, Any]) -> None:
        """旧日志没有决策事件时，用路由结果补一条可证实的路由判断。"""
        router_id = _text(raw.get("router_id"))
        if not router_id or router_id in self._routers:
            return
        signal_ids = raw.get("signal_ids")
        sources: list[str] = []
        for signal_id in signal_ids if isinstance(signal_ids, list) else []:
            source = self._signals.get(_text(signal_id))
            if source and source not in sources:
                sources.append(source)
        raw_delivered = raw.get("delivered")
        delivered = (
            [_text(item) for item in raw_delivered if _text(item)]
            if isinstance(raw_delivered, list)
            else []
        )
        escalated = raw.get("escalated") is True
        parts: list[str] = []
        if delivered:
            parts.append(f"投递 {'、'.join(delivered)}")
        if escalated:
            parts.append("升级主干")
        if not parts:
            parts.append("未投递")
        if reason := _text(raw.get("reason")):
            parts.append(reason)
        start = {
            "kind": "branch_router",
            "decision_id": f"router:{router_id}",
            "mode": _text(raw.get("mode")),
            "parent": "trunk",
            "model": "",
            "sources": sources,
        }
        self._decision("decision/started", start)
        self._decision(
            "decision/completed",
            {
                **start,
                "status": "completed",
                "summary": _text(" · ".join(parts)),
                "duration_ms": _number(raw.get("latency_ms")),
                "returned": bool(delivered or escalated),
            },
        )

    def _join(self, raw: dict[str, Any]) -> None:
        receiver = _text(raw.get("branch_id")) or "trunk"
        entries = raw.get("sources")
        if not isinstance(entries, list):
            return
        sources: list[str] = []
        lines: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            source = _text(entry.get("branch_id"))
            summary = _text(entry.get("summary"))
            key = receiver, source, _number(entry.get("turns"))
            if not summary or source not in self._branches or key in self._received:
                continue
            self._received.add(key)
            sources.append(source)
            if receiver == "trunk":
                self._returned += 1
                self._pending.discard(source)
            lines.append(("收到错误 · " if entry.get("status") == "failed" else "") + summary)
        if sources:
            self._add(
                "join",
                receiver,
                f"收到 {len(sources)} 份回传",
                sources=sources,
                summaries=lines,
                method=_text(raw.get("method")),
                step=_number(raw.get("step")),
            )
