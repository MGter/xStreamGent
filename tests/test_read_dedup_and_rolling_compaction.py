"""同会话重复读短路（子范围覆盖 + 路径级写失效）与旧工具输出滚动压缩测试。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent

from xsgent.agent.approval import ApprovalService
from xsgent.agent.context import ROLLING_COMPACT_MARKER, build_request_messages
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TextDelta, ToolCall, TurnComplete


def test_rolling_compaction_shrinks_old_large_tool_outputs_without_mutating_history() -> None:
    """保留最近 N 条工具输出原样，对更早的大体积工具输出做首尾滚动压缩。"""
    big_old = "\n".join(f"old_line_{i}: " + ("x" * 60) for i in range(40))
    small_old = "ok: edited 1 line"
    big_recent = "\n".join(f"recent_line_{i}: " + ("y" * 60) for i in range(40))

    history: list[Any] = [
        {"role": "user", "content": "开始分析"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tc_old_big",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                },
                {
                    "id": "tc_old_small",
                    "type": "function",
                    "function": {"name": "edit_file", "arguments": "{}"},
                },
                {
                    "id": "tc_rec_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                },
                {
                    "id": "tc_rec_2",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "tc_old_big", "content": big_old},
        {"role": "tool", "tool_call_id": "tc_old_small", "content": small_old},
        {"role": "tool", "tool_call_id": "tc_rec_1", "content": big_recent},
        {"role": "tool", "tool_call_id": "tc_rec_2", "content": big_recent},
    ]

    result = build_request_messages(
        "sys",
        history,
        max_tokens=128_000,
        rolling_keep_recent_tools=2,
        rolling_min_chars=1200,
    )

    assert result.rolling_compacted_tools == 1
    assert result.shortened_tool_messages == 1
    assert result.compacted_tool_call_ids == ("tc_old_big",)

    by_id: dict[str, str] = {
        str(m.get("tool_call_id")): str(m.get("content") or "")
        for m in result.messages
        if isinstance(m, dict) and m.get("role") == "tool"
    }
    assert ROLLING_COMPACT_MARKER in by_id["tc_old_big"]
    assert "old_line_0" in by_id["tc_old_big"]
    assert "old_line_39" in by_id["tc_old_big"]
    assert by_id["tc_old_small"] == small_old
    assert by_id["tc_rec_1"] == big_recent
    assert by_id["tc_rec_2"] == big_recent
    # 原始历史不被原地篡改
    assert history[2]["content"] == big_old


class _ScriptedLLM:
    model_name = "test-dedup-model"

    def __init__(self, turns: list[AssistantTurn]) -> None:
        self._turns = list(turns)
        self._idx = 0

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        turn = self._turns[self._idx]
        self._idx += 1
        if turn.content:
            yield TextDelta(turn.content)
        yield TurnComplete(turn)


async def test_read_dedup_subrange_and_path_scoped_write_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改 a.py 不清 b.py 缓存；对 b.py 的子范围重读直接短路，改过的 a.py 重新读取。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    (tmp_path / "a.py").write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")
    (tmp_path / "b.py").write_text(
        "\n".join(f"line_{i} = {i}" for i in range(1, 31)) + "\n",
        encoding="utf-8",
    )

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    llm = _ScriptedLLM(
        [
            # 1. 同时读取 a.py 和 b.py
            AssistantTurn(
                content="",
                tool_calls=[
                    ToolCall(id="r_a1", name="read_file", arguments=json.dumps({"path": "a.py"})),
                    ToolCall(id="r_b1", name="read_file", arguments=json.dumps({"path": "b.py"})),
                ],
            ),
            # 2. 编辑 a.py
            AssistantTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="e_a",
                        name="edit_file",
                        arguments=json.dumps(
                            {"path": "a.py", "old_string": "alpha = 1", "new_string": "alpha = 99"}
                        ),
                    ),
                ],
            ),
            # 3. 子范围重读 b.py（应命中短路）+ 重读已修改的 a.py（应重新读取）
            AssistantTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="r_b_sub",
                        name="read_file",
                        arguments=json.dumps({"path": "b.py", "offset": 5, "limit": 10}),
                    ),
                    ToolCall(id="r_a2", name="read_file", arguments=json.dumps({"path": "a.py"})),
                ],
            ),
            AssistantTurn(content="完成"),
        ]
    )

    agent = make_agent(
        llm=cast(LLM, llm),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    try:
        answer = await agent.run(session, "检查并更新 a.py")
    finally:
        await agent.aclose()

    assert "完成" in answer
    tool_results: dict[str, str] = {
        str(m.get("tool_call_id")): str(m.get("content") or "")
        for m in session.messages
        if isinstance(m, dict) and m.get("role") == "tool"
    }
    assert "未重复读取" in tool_results["r_b_sub"]
    assert "请求行范围已被先前读取覆盖" in tool_results["r_b_sub"]
    assert "alpha = 99" in tool_results["r_a2"]
    assert "未重复读取" not in tool_results["r_a2"]
