"""全局去重事实账本（FactLedger）与认知 Git DAG 事件日志（EventGraph）。

对照设计 0017 §3.2 C/E：
- FactLedger：按 fact_key 去重更新（维护 revision、updated_at），保留有序 Signal 序列，
  支持 since_signal 游标查询及 ≤3000 字符精简摘要渲染。
- EventGraph：追加写入 `<session_dir>/branches/graph.jsonl`（单调 seq、at、type），
  并提供离线读取、树重建与 ASCII 渲染工具。
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from xsgent.agent.branch.models import (
    MAX_LEDGER_SUMMARY_CHARS,
    Fact,
    Signal,
    now_iso,
)

_CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}


class FactLedger:
    """单会话共享的去重事实账本与有序信号日志。"""

    def __init__(self) -> None:
        self._facts: dict[str, Fact] = {}
        self._signals: list[Signal] = []
        self._seq: int = 0

    @property
    def latest_signal_seq(self) -> int:
        return self._seq

    @property
    def facts(self) -> dict[str, Fact]:
        return dict(self._facts)

    def next_signal_id(self) -> tuple[int, str]:
        """分配单调递增的信号序号与 ID（sig-1, sig-2, ...）。"""
        self._seq += 1
        return self._seq, f"sig-{self._seq}"

    def record_signal(self, signal: Signal) -> tuple[Signal, Fact | None]:
        """记入一条信号；若携带 fact_key，则按 key 去重写入或递增 revision 更新 FactLedger。"""
        if signal.seq <= 0:
            seq, sig_id = self.next_signal_id()
            final_id = signal.id or sig_id
            signal = replace(signal, seq=seq, id=final_id)
        elif signal.seq > self._seq:
            self._seq = signal.seq
        self._signals.append(signal)

        updated_fact: Fact | None = None
        if signal.fact_key:
            key = signal.fact_key.strip()
            if key:
                existing = self._facts.get(key)
                if existing is None:
                    updated_fact = Fact(
                        key=key,
                        value=signal.summary,
                        source=signal.source,
                        author=signal.source_branch,
                        signal_id=signal.id,
                        confidence=signal.confidence,
                        revision=1,
                        updated_at=signal.created_at,
                    )
                else:
                    updated_fact = Fact(
                        key=key,
                        value=signal.summary,
                        source=signal.source,
                        author=signal.source_branch,
                        signal_id=signal.id,
                        confidence=signal.confidence,
                        revision=existing.revision + 1,
                        updated_at=signal.created_at,
                    )
                self._facts[key] = updated_fact
        return signal, updated_fact

    def get_fact(self, key: str) -> Fact | None:
        return self._facts.get(key)

    def list_facts(self) -> list[Fact]:
        """返回全部去重后的最新事实（按更新时间/置信度稳定排序）。"""
        return list(self._facts.values())

    def signals_since(self, since_signal: int = 0) -> list[Signal]:
        """返回所有 seq > since_signal 的信号（保持发射顺序）。"""
        if since_signal <= 0:
            return list(self._signals)
        return [sig for sig in self._signals if sig.seq > since_signal]

    def render_summary(self, max_chars: int = MAX_LEDGER_SUMMARY_CHARS) -> str:
        """渲染给 clean / summary 上下文使用的精简事实摘要（严格 ≤ max_chars）。"""
        if max_chars <= 0:
            return ""
        if not self._facts:
            return ""
        # 优先保留高置信度与最新更新的事实，避免老低优条目挤掉关键证据
        ordered = sorted(
            self._facts.values(),
            key=lambda f: (f.updated_at, _CONFIDENCE_RANK.get(f.confidence, 0), f.revision),
            reverse=True,
        )
        lines: list[str] = []
        used = 0
        for fact in ordered:
            value = " ".join(fact.value.split())
            line = (
                f"- [{fact.key}] (r{fact.revision}, {fact.confidence}, "
                f"@{fact.author}/{fact.signal_id}, 来源: {fact.source}) {value}"
            )
            if len(line) > 360:
                line = line[:359] + "…"
            extra = len(line) + (1 if lines else 0)
            if used + extra > max_chars:
                if not lines:
                    return line[: max_chars - 1] + "…"
                break
            lines.append(line)
            used += extra
        # 按原本发现先后（反回正序）输出更便于模型理解
        lines.reverse()
        return "\n".join(lines)

    def render_facts_read(
        self, *, facts_only: bool = True, since_signal: int = 0
    ) -> dict[str, Any]:
        """构造 facts_read 工具的结构化返回载荷。"""
        sigs = [] if facts_only else [s.to_dict() for s in self.signals_since(since_signal)]
        return {
            "facts": [f.to_dict() for f in self._facts.values()],
            "signals": sigs,
            "next_since_signal": self._seq,
        }


class EventGraph:
    """认知 Git DAG 单一事件日志（`<session_dir>/branches/graph.jsonl`）。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._seq = 0
        self._events: list[dict[str, Any]] = []
        if path is not None and path.is_file():
            existing = load_graph_events(path)
            self._events = existing
            if existing:
                last_seq = existing[-1].get("seq")
                if isinstance(last_seq, int) and not isinstance(last_seq, bool):
                    self._seq = last_seq

    @property
    def latest_seq(self) -> int:
        return self._seq

    def append(self, event_type: str, **payload: Any) -> dict[str, Any]:
        """追加写入一条带单调 seq 与时间戳的事件。"""
        self._seq += 1
        entry: dict[str, Any] = {
            **payload,
            "seq": self._seq,
            "at": now_iso(),
            "type": event_type,
        }
        self._events.append(entry)
        if self.path is not None:
            with contextlib.suppress(OSError):
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    fh.flush()
        return entry

    def events_since(self, since: int = 0) -> list[dict[str, Any]]:
        if since <= 0:
            return list(self._events)
        return [ev for ev in self._events if int(ev.get("seq") or 0) > since]


def load_graph_events(path: Path, *, since: int = 0) -> list[dict[str, Any]]:
    """离线读取 graph.jsonl（跳过损坏行），支持 since 游标增量读取。"""
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict) or "type" not in item:
                    continue
                seq = item.get("seq")
                if since > 0 and isinstance(seq, int) and seq <= since:
                    continue
                events.append(item)
    except OSError:
        return []
    return events


def reconstruct_branch_tree(events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """从 graph.jsonl 事件序列离线重建分支节点、依赖边、信号与路由决策摘要。"""
    nodes: dict[str, dict[str, Any]] = {
        "trunk": {
            "branch_id": "trunk",
            "parent": None,
            "children": [],
            "role": "trunk",
            "state": "active",
            "stale": False,
            "signals_emitted": 0,
            "signals_received": 0,
            "depends_on": [],
            "context_mode": None,
            "worktree_id": None,
            "reviews": [],
        }
    }
    signals: list[dict[str, Any]] = []
    router_decisions: list[dict[str, Any]] = []

    def ensure_node(branch_id: str) -> dict[str, Any]:
        node = nodes.get(branch_id)
        if node is None:
            node = {
                "branch_id": branch_id,
                "parent": "trunk",
                "children": [],
                "role": None,
                "state": "unknown",
                "stale": False,
                "signals_emitted": 0,
                "signals_received": 0,
                "depends_on": [],
                "context_mode": None,
                "worktree_id": None,
                "reviews": [],
            }
            nodes[branch_id] = node
            if branch_id != "trunk" and branch_id not in nodes["trunk"]["children"]:
                nodes["trunk"]["children"].append(branch_id)
        return node

    for ev in events:
        etype = str(ev.get("type") or "")
        if etype == "branch/spawned":
            bid = str(ev.get("branch_id") or "")
            if not bid:
                continue
            parent_id = str(ev.get("parent") or "trunk")
            parent = ensure_node(parent_id)
            node = nodes.get(bid)
            if node is None:
                node = {
                    "branch_id": bid,
                    "child_id": ev.get("child_id"),
                    "parent": parent_id,
                    "children": [],
                    "role": ev.get("role"),
                    "state": ev.get("state") or "starting",
                    "stale": False,
                    "signals_emitted": 0,
                    "signals_received": 0,
                    "depends_on": list(ev.get("depends_on") or []),
                    "context_mode": ev.get("context_mode"),
                    "worktree_id": ev.get("worktree_id"),
                    "reviews": [],
                }
                nodes[bid] = node
            else:
                node["parent"] = parent_id
                node["role"] = ev.get("role")
                node["context_mode"] = ev.get("context_mode")
                node["depends_on"] = list(ev.get("depends_on") or [])
                if ev.get("child_id"):
                    node["child_id"] = ev.get("child_id")
                if ev.get("worktree_id"):
                    node["worktree_id"] = ev.get("worktree_id")
            if bid not in parent["children"]:
                parent["children"].append(bid)
        elif etype in ("branch/started", "branch/resumed"):
            bid = str(ev.get("branch_id") or "")
            if bid:
                ensure_node(bid)["state"] = str(ev.get("state") or "running")
        elif etype == "branch/blocked":
            bid = str(ev.get("branch_id") or "")
            if bid:
                ensure_node(bid)["state"] = "blocked"
        elif etype == "branch/awaiting_review":
            bid = str(ev.get("branch_id") or "")
            if bid:
                ensure_node(bid)["state"] = "awaiting_review"
        elif etype == "branch/completed":
            bid = str(ev.get("branch_id") or "")
            if bid:
                ensure_node(bid)["state"] = str(ev.get("status") or "completed")
        elif etype == "branch/stopped":
            bid = str(ev.get("branch_id") or "")
            if bid:
                ensure_node(bid)["state"] = str(ev.get("status") or "cancelled")
        elif etype == "branch/closed":
            bid = str(ev.get("branch_id") or "")
            if bid:
                ensure_node(bid)["state"] = "closed"
        elif etype == "branch/stale":
            bid = str(ev.get("branch_id") or "")
            if bid:
                node = ensure_node(bid)
                node["stale"] = True
                node["stale_reason"] = ev.get("reason")
                if ev.get("action") == "auto_stop":
                    node["state"] = "pruned"
        elif etype == "branch/injected":
            bid = str(ev.get("branch_id") or "")
            if bid:
                ensure_node(bid)["signals_received"] += 1
        elif etype == "branch/reviewed":
            bid = str(ev.get("branch_id") or "")
            if bid:
                ensure_node(bid)["reviews"].append(
                    {
                        "reviewer": ev.get("reviewer"),
                        "approve": bool(ev.get("approve")),
                        "feedback": ev.get("feedback") or "",
                        "invalid": bool(ev.get("invalid", False)),
                    }
                )
        elif etype == "signal/emitted":
            src = str(ev.get("source_branch") or "trunk")
            ensure_node(src)["signals_emitted"] += 1
            signals.append(dict(ev))
        elif etype == "router/decided":
            router_decisions.append(dict(ev))

    return {
        "nodes": nodes,
        "signals": signals,
        "router_decisions": router_decisions,
        "event_count": len(events),
    }


def render_graph_ascii(events: Sequence[dict[str, Any]]) -> str:
    """将认知 Git DAG 事件日志渲染为人类可读的 ASCII 分支树。"""
    tree = reconstruct_branch_tree(events)
    nodes: dict[str, dict[str, Any]] = tree["nodes"]
    lines: list[str] = []

    def _format_node(node: dict[str, Any]) -> str:
        bid = node["branch_id"]
        if bid == "trunk":
            sig = node["signals_emitted"]
            recv = node["signals_received"]
            return f"trunk (signals ↑{sig} ↓{recv})"
        role = f" [{node['role']}]" if node.get("role") else ""
        ctx = f" ctx={node['context_mode']}" if node.get("context_mode") else ""
        stale = " [STALE]" if node.get("stale") else ""
        deps = f" deps={','.join(node['depends_on'])}" if node.get("depends_on") else ""
        wt = f" wt={node['worktree_id']}" if node.get("worktree_id") else ""
        sig = f" ↑{node['signals_emitted']} ↓{node['signals_received']}"
        return f"{bid}{role} ({node['state']}){ctx}{deps}{wt}{stale}{sig}"

    def _walk(bid: str, prefix: str, *, is_last: bool, is_root: bool) -> None:
        node = nodes[bid]
        if is_root:
            lines.append(_format_node(node))
            child_prefix = ""
        else:
            connector = "└── " if is_last else "├── "
            lines.append(f"{prefix}{connector}{_format_node(node)}")
            child_prefix = prefix + ("    " if is_last else "│   ")
        children: list[str] = list(node.get("children") or [])
        for idx, cid in enumerate(children):
            if cid in nodes:
                _walk(cid, child_prefix, is_last=(idx == len(children) - 1), is_root=False)

    _walk("trunk", "", is_last=True, is_root=True)
    if tree["signals"]:
        lines.append(
            f"signals: {len(tree['signals'])}  router_decisions: {len(tree['router_decisions'])}"
        )
    return "\n".join(lines)
