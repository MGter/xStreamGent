"""分支回传只在调用者写入工具消息后确认，按调用者和来源轮次去重。"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from xsgent.agent.branch.models import BranchSnapshot


class BranchTrace:
    def __init__(self, emit: Callable[[str, dict[str, Any]], None]) -> None:
        self.emit = emit
        self.answers: set[tuple[str, int]] = set()
        self.pending: dict[tuple[str, str], dict[str, Any]] = {}
        self.seen: set[tuple[str, str, int]] = set()
        self._models: dict[str, tuple[int, str, str]] = {}

    def model(self, snap: BranchSnapshot, model: str | None, response: str = "") -> None:
        requested = (model or "").strip()
        value = (snap.turns, requested, response)
        if (requested or response) and self._models.get(snap.child_id) != value:
            self._models[snap.child_id] = value
            self.emit(
                "branch/model",
                {
                    "branch_id": snap.branch_id,
                    "child_id": snap.child_id,
                    "turns": snap.turns,
                    "model": requested,
                    "response_model": response,
                },
            )

    def stage(self, caller: str, call_id: str, snap: BranchSnapshot) -> None:
        if call_id:
            self.pending[caller, call_id] = snap.compact_row()

    def received(self, caller: str, step: int, call_id: str, content: str, *, wait: bool) -> None:
        rows = _reached(content) if wait else [self.pending.pop((caller, call_id), {})]
        sources = []
        for row in rows:
            branch = row.get("branch_id")
            turns = row.get("turns")
            status = row.get("state")
            if not isinstance(branch, str) or not isinstance(turns, int):
                continue
            key = caller, branch, turns
            if key in self.seen:
                continue
            if status in ("completed", "idle") and (branch, turns) in self.answers:
                text = row.get("result_preview")
                if not wait and not content.startswith(text or ""):
                    continue
            elif status == "failed":
                text = row.get("last_error")
                if not wait and text and text not in content:
                    continue
            else:
                continue
            if not isinstance(text, str) or not text.strip():
                continue
            self.seen.add(key)
            sources.append(
                {"branch_id": branch, "turns": turns, "summary": text[:240], "status": status}
            )
        if sources:
            self.emit(
                "branch/received",
                {
                    "branch_id": caller,
                    "step": step,
                    "call_id": call_id,
                    "sources": sources,
                    "method": "branch_wait" if wait else "branch_spawn",
                },
            )


def _reached(content: str) -> list[dict[str, Any]]:
    """逐行解析 wait 的 JSON 数组，只纳入截断点之前完整返回的对象。"""
    prefix = '{\n  "reached": ['
    if not content.startswith(prefix):
        return []
    decoder = json.JSONDecoder()
    rows = []
    pos = len(prefix)
    while pos < len(content):
        if content[pos] in " \n,":
            pos += 1
            continue
        if content[pos] != "{":
            break
        try:
            row, pos = decoder.raw_decode(content, pos)
        except ValueError:
            break
        rows.append(row)
    return rows
