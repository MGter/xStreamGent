"""会话日志审核留痕与可选 LLM-as-Judge 复核（设计 0010 §8.3）。

审核结果独立存放在 ``<sessions_dir>/<session_id>/audit-review.json``，
不改写原始会话 ``.jsonl``，保证审计证据不可篡改。
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionStore
from xsgent.app.audit.redact import redact_obj
from xsgent.config import Settings
from xsgent.llm import LLM, TextDelta, TurnComplete

REVIEW_FILENAME = "audit-review.json"
REVIEW_SYSTEM_PROMPT = (
    "You are an AI Harness Engineer auditing a strictly redacted xsgent session audit report. "
    "Identify the top 3 concrete harness bottlenecks (tools, output filters, skills, MCP context "
    "tax, prompt caching, subagent delegation, or guardrails) grounded ONLY in the JSON numbers "
    "and reason codes. Output concise Markdown in Chinese with actionable changes and which "
    "eval metric should verify each change."
)


def review_path(store: SessionStore, session_id: str) -> Path:
    return store.path_for(session_id).with_suffix("") / REVIEW_FILENAME


def load_review(store: SessionStore, session_id: str) -> dict[str, Any]:
    path = review_path(store, session_id)
    if not path.is_file():
        return {"session_id": session_id, "status": "unreviewed", "updated_at": None, "entries": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"session_id": session_id, "status": "unreviewed", "updated_at": None, "entries": []}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def append_review_entry(
    store: SessionStore,
    session_id: str,
    *,
    verdict: str,
    reviewer: str = "human",
    note: str = "",
    tags: list[str] | None = None,
    linked_findings: list[str] | None = None,
    linked_eval_task: str | None = None,
    linked_commit: str | None = None,
) -> dict[str, Any]:
    """追加一条审核记录（approved / flagged / actionable），返回最新审核文档。"""
    doc = load_review(store, session_id)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    entry: dict[str, Any] = {
        "review_id": f"rev_{secrets.token_hex(3)}",
        "at": now,
        "reviewer": reviewer,
        "verdict": verdict,
        "tags": list(tags or ()),
        "note": note.strip(),
        "linked_findings": list(linked_findings or ()),
        "linked_eval_task": linked_eval_task,
        "linked_commit": linked_commit,
    }
    doc["session_id"] = session_id
    doc["status"] = verdict
    doc["updated_at"] = now
    doc.setdefault("entries", []).append(entry)
    _atomic_write_json(review_path(store, session_id), doc)
    return doc


async def run_llm_review(settings: Settings, audit: dict[str, Any]) -> str:
    """使用当前配置模型对 strict 脱敏后的审计摘要做可选二次复核。"""
    redacted = redact_obj(
        {
            "session": audit.get("session"),
            "timing": audit.get("timing"),
            "tokens_and_cost": audit.get("tokens_and_cost"),
            "commands": {k: v for k, v in audit.get("commands", {}).items() if k != "records"},
            "tools": audit.get("tools"),
            "subagents": audit.get("subagents"),
            "skills": audit.get("skills"),
            "mcp": audit.get("mcp"),
            "context_and_cache": {
                k: v for k, v in audit.get("context_and_cache", {}).items() if k != "step_curve"
            },
            "diagnostics": audit.get("diagnostics"),
        },
        profile="strict",
        workspace=(audit.get("session") or {}).get("cwd"),
    )
    llm = LLM(settings)
    deltas: list[str] = []
    final_content: str | None = None
    try:
        async for event in llm.stream_turn(
            [
                {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(redacted, ensure_ascii=False, indent=2)[:24_000],
                },
            ]
        ):
            if isinstance(event, TextDelta):
                deltas.append(event.text)
            elif isinstance(event, TurnComplete):
                final_content = event.turn.content
    finally:
        await llm.aclose()
    return (final_content if final_content is not None else "".join(deltas)).strip()
