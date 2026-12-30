"""C0 prefix_break_reason 归因与新增折叠 vs 存量滚动折叠区分测试。"""

from __future__ import annotations

from typing import Any

from xsgent.agent.kernel.context_pipeline import ContextPipeline, classify_prefix_break_reason
from xsgent.app.audit.context_roi import analyze_prefix_and_cold_starts


def _make_tool_history(count: int, *, payload_chars: int = 1200) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = [{"role": "user", "content": "start"}]
    for i in range(count):
        cid = f"call_{i}"
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": "read_file", "arguments": f'{{"path":"f{i}.py"}}'},
                    }
                ],
            }
        )
        msgs.append(
            {
                "role": "tool",
                "tool_call_id": cid,
                "content": ("x" * payload_chars) + f" #{i}",
            }
        )
    return msgs


def test_classify_prefix_break_reason_categories() -> None:
    assert classify_prefix_break_reason() == "none"
    assert classify_prefix_break_reason(newly_folded_count=1) == "rolling_tool_fold"
    assert (
        classify_prefix_break_reason(prefix_changed=True, prefix_changed_sections=["tools"])
        == "schema_change"
    )
    assert classify_prefix_break_reason(model_or_route_changed=True) == "model_or_route_change"
    assert (
        classify_prefix_break_reason(
            prefix_changed=True, prefix_changed_sections=["permission_policy"]
        )
        == "security_or_privacy_epoch"
    )
    assert classify_prefix_break_reason(manual_compacted=True) == "manual_compact"
    assert (
        classify_prefix_break_reason(prefix_changed=True, prefix_changed_sections=["custom_banner"])
        == "unknown"
    )


def test_context_pipeline_distinguishes_newly_folded_from_stock() -> None:
    pipe = ContextPipeline(rolling_keep_recent_tools=2, rolling_min_chars=100)
    pipe.select_scope("s1", "claude-sonnet-4-5", "anthropic", "anthropic")

    # 3 large tool results -> oldest 1 (call_0) is newly folded
    history = _make_tool_history(3, payload_chars=800)
    first = pipe.assemble("sys", history, max_tokens=100_000)
    assert first.rolling_compacted_tools == 1
    assert first.compacted_tool_call_ids == ("call_0",)
    assert first.newly_folded_tool_call_ids == ("call_0",)
    assert first.prefix_break_reason == "rolling_tool_fold"

    # Re-assembling the same history (plus a short user follow-up) keeps call_0 as stock,
    # so it must NOT trigger a new rolling_tool_fold break!
    history.append({"role": "user", "content": "continue"})
    second = pipe.assemble("sys", history, max_tokens=100_000)
    assert second.rolling_compacted_tools == 1
    assert second.compacted_tool_call_ids == ("call_0",)
    assert second.newly_folded_tool_call_ids == ()
    assert second.prefix_break_reason == "none"


def test_audit_context_roi_attributes_prefix_breaks_without_stock_double_count() -> None:
    llm_events = [
        {
            "type": "llm/call",
            "purpose": "main",
            "status": "ok",
            "turn_id": "t1",
            "step": 1,
            "model": "claude-sonnet-4-5",
            "provider": "anthropic",
            "at": "2026-12-30T09:00:00Z",
            "usage": {"prompt_tokens": 5000, "cached_tokens": 0},
            "context_trimmed": {"rolling_tool_call_ids": ["call_0"]},
            "prefix_changed": False,
        },
        {
            # Stock carry-over of call_0 only -> must NOT be counted as a new rolling_tool_fold
            "type": "llm/call",
            "purpose": "main",
            "status": "ok",
            "turn_id": "t1",
            "step": 2,
            "model": "claude-sonnet-4-5",
            "provider": "anthropic",
            "at": "2026-12-30T09:00:05Z",
            "usage": {"prompt_tokens": 5200, "cached_tokens": 4800},
            "context_trimmed": {"rolling_tool_call_ids": ["call_0"]},
            "prefix_changed": False,
        },
        {
            # Schema change
            "type": "llm/call",
            "purpose": "main",
            "status": "ok",
            "turn_id": "t1",
            "step": 3,
            "model": "claude-sonnet-4-5",
            "provider": "anthropic",
            "at": "2026-12-30T09:00:10Z",
            "usage": {"prompt_tokens": 5400, "cached_tokens": 0},
            "context_trimmed": {"rolling_tool_call_ids": ["call_0"]},
            "prefix_changed": True,
            "prefix_changed_sections": ["tools"],
        },
        {
            # Model switch
            "type": "llm/call",
            "purpose": "main",
            "status": "ok",
            "turn_id": "t2",
            "step": 4,
            "model": "claude-opus-4-5",
            "provider": "anthropic",
            "at": "2026-12-30T09:00:20Z",
            "usage": {"prompt_tokens": 5600, "cached_tokens": 0},
            "context_trimmed": {"rolling_tool_call_ids": ["call_0"]},
            "prefix_changed": False,
        },
    ]
    res = analyze_prefix_and_cold_starts(llm_events)
    reasons = res["prefix_break_reasons"]
    assert reasons == {
        "rolling_tool_fold": 1,
        "schema_change": 1,
        "model_or_route_change": 1,
    }
    assert len(res["prefix_break_candidates"]) == 3
    assert len(res["prefix_breaks"]) == 1
    assert [b["reason"] for b in res["prefix_break_candidates"]] == [
        "rolling_tool_fold",
        "schema_change",
        "model_or_route_change",
    ]
