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


REVIEW_BUDGET_CHARS = 24_000


def _cap_lists(obj: Any, max_len: int) -> tuple[Any, bool]:
    """递归裁剪过长列表，返回 (裁剪后对象, 是否发生裁剪)。"""
    changed = False
    if isinstance(obj, list):
        if len(obj) > max_len:
            changed = True
            obj = obj[:max_len]
        new_list: list[Any] = []
        for item in obj:
            ni, nc = _cap_lists(item, max_len)
            new_list.append(ni)
            changed = changed or nc
        return new_list, changed
    if isinstance(obj, dict):
        new_dict: dict[str, Any] = {}
        for k, v in obj.items():
            nv, nc = _cap_lists(v, max_len)
            new_dict[k] = nv
            changed = changed or nc
        return new_dict, changed
    return obj, False


def build_review_payload(
    audit: dict[str, Any],
    *,
    max_chars: int = REVIEW_BUDGET_CHARS,
) -> tuple[dict[str, Any], str]:
    """构建严格脱敏并按优先级/预算结构化裁剪的复核载荷（避免尾部硬截断）。"""
    tasks_raw = audit.get("tasks") or {}
    tasks_summary_obj: dict[str, Any] | None = None
    if isinstance(tasks_raw, dict) and tasks_raw:
        items = list(tasks_raw.get("items") or ())
        bad_items = [
            {
                "task_id": it.get("task_id"),
                "source": it.get("source"),
                "delivery_status": it.get("delivery_status"),
                "verification_status": it.get("verification_status"),
                "constraint_reasons": it.get("constraint_reasons"),
            }
            for it in items
            if isinstance(it, dict) and it.get("delivery_status") != "delivered"
        ][:10]
        tasks_summary_obj = {
            "summary": tasks_raw.get("summary"),
            "non_delivered_samples": bad_items,
        }

    ctx_raw = audit.get("context_and_cache") or {}
    raw_whitelist: dict[str, Any] = {
        "session": audit.get("session"),
        "timing": audit.get("timing"),
        "tokens_and_cost": audit.get("tokens_and_cost"),
        "commands": {k: v for k, v in audit.get("commands", {}).items() if k != "records"},
        "tools": audit.get("tools"),
        "subagents": audit.get("subagents"),
        "skills": audit.get("skills"),
        "mcp": audit.get("mcp"),
        "context_and_cache": {
            k: v for k, v in ctx_raw.items() if k not in ("step_curve", "attribution")
        },
        "context_attribution": ctx_raw.get("attribution"),
        "outcome_and_rework": audit.get("outcome_and_rework"),
        "llm_reliability": audit.get("llm_reliability"),
        "tasks": tasks_summary_obj,
        "failure_taxonomy": audit.get("failure_taxonomy"),
        "goal_and_compaction": audit.get("goal_and_compaction"),
        "approval_summary": audit.get("approval_summary"),
        "diagnostics": audit.get("diagnostics"),
    }
    redacted = redact_obj(
        raw_whitelist,
        profile="strict",
        workspace=(audit.get("session") or {}).get("cwd"),
    )
    if not isinstance(redacted, dict):
        redacted = {"data": redacted}

    def _dump(payload: dict[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=False, indent=2)

    original_text = _dump(redacted)
    original_chars = len(original_text)
    if original_chars <= max_chars:
        redacted["_review_truncation"] = {
            "truncated": False,
            "original_chars": original_chars,
            "budget_chars": max_chars,
            "trimmed_paths": [],
        }
        final_text = _dump(redacted)
        if len(final_text) <= max_chars:
            return redacted, final_text

    trimmed_paths: list[str] = []
    candidate: dict[str, Any] = dict(redacted)
    candidate.pop("_review_truncation", None)

    # 第一阶段：逐步收紧大数组样本长度，保留全部诊断章节骨架
    for cap in (15, 8, 4, 2):
        capped, did_cap = _cap_lists(candidate, cap)
        if did_cap:
            candidate = capped
            marker = f"lists_capped_to_{cap}"
            if marker not in trimmed_paths:
                trimmed_paths.append(marker)
        candidate["_review_truncation"] = {
            "truncated": True,
            "original_chars": original_chars,
            "budget_chars": max_chars,
            "trimmed_paths": list(trimmed_paths),
        }
        text = _dump(candidate)
        if len(text) <= max_chars:
            return candidate, text

    # 第二阶段：按低优先级顺序移除次要明细段，绝不破坏 JSON 结构或切掉核心诊断
    drop_order = (
        "skills",
        "mcp",
        "subagents",
        "approval_summary",
        "goal_and_compaction",
        "context_and_cache",
        "tools",
        "commands",
        "timing",
    )
    for key in drop_order:
        if key in candidate:
            candidate.pop(key)
            trimmed_paths.append(f"dropped:{key}")
            candidate["_review_truncation"] = {
                "truncated": True,
                "original_chars": original_chars,
                "budget_chars": max_chars,
                "trimmed_paths": list(trimmed_paths),
            }
            text = _dump(candidate)
            if len(text) <= max_chars:
                return candidate, text

    candidate["_review_truncation"] = {
        "truncated": True,
        "original_chars": original_chars,
        "budget_chars": max_chars,
        "trimmed_paths": list(trimmed_paths),
    }
    return candidate, json.dumps(candidate, ensure_ascii=False)


async def run_llm_review(settings: Settings, audit: dict[str, Any]) -> str:
    """使用当前配置模型对 strict 脱敏后的审计摘要做可选二次复核。"""
    _payload, content = build_review_payload(audit)
    llm = LLM(settings)
    deltas: list[str] = []
    final_content: str | None = None
    try:
        async for event in llm.stream_turn(
            [
                {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ]
        ):
            if isinstance(event, TextDelta):
                deltas.append(event.text)
            elif isinstance(event, TurnComplete):
                final_content = event.turn.content
    finally:
        await llm.aclose()
    return (final_content if final_content is not None else "".join(deltas)).strip()
