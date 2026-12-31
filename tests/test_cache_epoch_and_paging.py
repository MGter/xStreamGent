"""Slice 2 (C1 + C2) regression tests C01–C05: paging, rolling fold, cache gate, epoch."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from openai.types.chat import ChatCompletionMessageParam

from xsgent.agent.context import build_request_messages
from xsgent.agent.kernel.context_pipeline import ContextPipeline
from xsgent.agent.result_tools import (
    ResultReadArgs,
    register_result_tools,
    write_through_spill,
)
from xsgent.agent.tools import READ_OUTPUT_CHARS, ToolContext, ToolRegistry
from xsgent.protocols import Endpoint, anthropic


def _tool_history(
    num_tool_calls: int, *, payload_chars: int = 2500
) -> list[ChatCompletionMessageParam]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Inspect files"}]
    for i in range(num_tool_calls):
        cid = f"call_{i}"
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": "read_file", "arguments": f'{{"i": {i}}}'},
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": cid,
                "content": f"tool_output_{i}_" + ("x" * payload_chars),
            }
        )
    return cast("list[ChatCompletionMessageParam]", messages)


@pytest.mark.asyncio
async def test_c01_write_through_spill_bounded_handle_paging_cap_and_degradation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = ToolContext(root=tmp_path, spill_dir=tmp_path / "spill")
    huge = "\n".join(f"line {i:04d} " + ("A" * 200) for i in range(400))

    rendered, handle = write_through_spill(huge, ctx, budget=1200)
    assert handle.spilled is True
    assert handle.ref is not None
    assert handle.degraded_reason is None
    assert handle.ref in rendered
    assert len(rendered) < 2000

    # result_read retains existing numbered-line cap even with a large limit
    reg = ToolRegistry(root=tmp_path)
    register_result_tools(reg)
    read_tool = reg.get("result_read")
    assert read_tool is not None
    out = await read_tool.handler(ResultReadArgs(ref=handle.ref, offset=1, limit=500), ctx)
    assert len(out) <= READ_OUTPUT_CHARS + 200
    assert "offset=" in out

    # Explicit degradation on OSError during spill write
    def fail_save(_ctx: ToolContext, _text: str) -> str:
        raise OSError("disk full")

    monkeypatch.setattr("xsgent.agent.result_tools.save_spill", fail_save)
    degraded_out, degraded_handle = write_through_spill(huge, ctx, budget=1200)
    assert degraded_handle.spilled is False
    assert degraded_handle.ref is None
    assert degraded_handle.degraded_reason == "spill_write_failed:OSError"
    assert "留底写入失败" in degraded_out


def test_c02_rolling_tool_fold_mode_ab_switch_and_hard_window_guard() -> None:
    history = _tool_history(10, payload_chars=2500)

    # Legacy mode (default): folds older large tool outputs
    legacy_res = build_request_messages(
        "sys",
        history,
        max_tokens=100_000,
        rolling_keep_recent_tools=4,
        rolling_tool_fold_mode="legacy",
    )
    assert legacy_res.rolling_compacted_tools == 6
    assert len(legacy_res.compacted_tool_call_ids) == 6

    # Candidate no_rolling_fold mode: preserves append-only prefix with zero mid-prefix mutation
    epoch_pipe = ContextPipeline(
        rolling_keep_recent_tools=4,
        rolling_tool_fold_mode="no_rolling_fold",
    )
    step1 = epoch_pipe.assemble("sys", _tool_history(8, payload_chars=2500), max_tokens=100_000)
    step2 = epoch_pipe.assemble("sys", history, max_tokens=100_000)
    assert step1.rolling_compacted_tools == 0
    assert step2.rolling_compacted_tools == 0
    assert step2.prefix_break_reason == "none"
    # Earlier messages are byte-identical (pure append-only prefix)
    assert step2.messages[: len(step1.messages)] == step1.messages

    # Hard window guard still trims even in no_rolling_fold mode (never overflows context)
    tight = build_request_messages(
        "sys",
        history,
        max_tokens=800,
        rolling_keep_recent_tools=4,
        rolling_tool_fold_mode="no_rolling_fold",
    )
    assert tight.rolling_compacted_tools == 0
    assert tight.shortened_tool_messages > 0 or tight.dropped_messages > 0


def test_c03_anthropic_explicit_cache_write_gate_default_vs_min_chars_gated() -> None:
    short_msgs = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "Ping"},
    ]
    long_msgs = [
        {"role": "system", "content": "S" * 5000},
        {"role": "user", "content": "Explain architecture"},
    ]

    ep_always = Endpoint(
        api="anthropic",
        base_url="https://api.anthropic.com",
        api_key="test-key",
        model="claude-sonnet-4",
        cache_write_gate="always",
    )
    body_always = anthropic.build_body(ep_always, short_msgs, None, None, None)
    assert "cache_control" in body_always["system"][0]
    assert "cache_control" in body_always["messages"][-1]["content"][-1]

    ep_gated = Endpoint(
        api="anthropic",
        base_url="https://api.anthropic.com",
        api_key="test-key",
        model="claude-sonnet-4",
        cache_write_gate="min_chars_gated",
        cache_write_min_chars=4096,
    )
    body_short = anthropic.build_body(ep_gated, short_msgs, None, None, None)
    assert "cache_control" not in body_short["system"][0]
    assert "cache_control" not in body_short["messages"][-1]["content"][-1]

    body_long = anthropic.build_body(ep_gated, long_msgs, None, None, None)
    assert "cache_control" in body_long["system"][0]
    assert "cache_control" in body_long["messages"][-1]["content"][-1]
