"""P3：实测 Token 校准、前缀监测、提示去重与优先滚动压缩的回归。"""

from __future__ import annotations

from typing import Any

from xsgent.agent.context import ROLLING_COMPACT_MARKER, estimate_messages_tokens
from xsgent.agent.file_state_view import FileHintProjector, FileStateEntry
from xsgent.agent.kernel import ContextPipeline
from xsgent.agent.stats import SessionStats


def test_existing_prefix_monitor_tracks_prompt_and_tools_without_parallel_state() -> None:
    stats = SessionStats()
    tools = [{"type": "function", "function": {"name": "read_file"}}]
    assert stats.record_prompt("base\n\n# Rules\nv1", tools)[0] is None
    assert stats.record_prompt("base\n\n# Rules\nv1", tools)[0] is None
    assert stats.record_prompt("base\n\n# Rules\nv2", tools)[0] is not None
    assert len(stats.cache_breaks) == 1
    assert stats.record_prompt("base\n\n# Rules\nv2", [])[0] is not None
    assert len(stats.cache_breaks) == 2


def test_hint_dedup_uses_actual_projection_and_invalidates_after_eviction() -> None:
    hints = FileHintProjector()
    first = [FileStateEntry(path="a.py", state="partial", version=1, ranges=((1, 2),))]
    unchanged = [FileStateEntry(path="a.py", state="partial", version=2, ranges=((1, 2),))]
    changed = [FileStateEntry(path="a.py", state="partial", version=3, ranges=((1, 3),))]
    note = hints.render(first, edit_intent=True)
    assert note
    assert hints.render(unchanged, edit_intent=True) == ""
    hints.retain_visible_hint([{"role": "user", "content": "[文件状态提示]\n" + note}])
    assert hints.render(unchanged, edit_intent=True) == ""
    hints.retain_visible_hint([{"role": "user", "content": "new task"}])
    assert hints.render(unchanged, edit_intent=True) == note
    assert hints.render(changed, edit_intent=True) != note


def test_real_token_calibration_ewma_clamps_outliers_and_tightens_budget() -> None:
    pipe = ContextPipeline()
    pipe.select_scope("s1", "m1", "p1", "chat")
    assert pipe.calibration_ratio == 1.0
    assert pipe.observe_usage(1000, 1500) == 1.5
    assert pipe.calibrated_estimate(1000) == 1500
    assert pipe.effective_max_tokens(15000) == 10000
    r2 = pipe.observe_usage(100, 10000)
    assert 1.5 < r2 <= 2.0
    assert pipe.calibration_samples == 2
    pipe.select_scope("s1", "m1", "p1", "chat")
    assert pipe.calibration_samples == 2
    pipe.select_scope("s1", "m2", "p1", "chat")
    assert pipe.calibration_ratio == 1 and pipe.calibration_samples == 0
    pipe.observe_usage(1000, 500)
    assert pipe.effective_max_tokens(10000) == 10000
    assert pipe.calibrated_estimate(1000) == 1000


def test_calibrated_budget_counts_tool_schema_and_real_output_reserve_consistently() -> None:
    pipe = ContextPipeline()
    pipe.observe_usage(100, 200)
    history: list[Any] = [
        {"role": "user", "content": "x" * 900},
        {"role": "assistant", "content": "old"},
        {"role": "user", "content": "latest"},
    ]
    result = pipe.assemble(
        "system", history, max_tokens=700, tool_schema_tokens=100, reserve_tokens=100
    )
    assert result.dropped_turns == 1
    assert result.messages[-1]["content"] == "latest"
    assert result.estimated_tokens == 2 * (estimate_messages_tokens(result.messages) + 100) + 100
    assert not result.budget_exceeded
    overflow = pipe.assemble(
        "system", [{"role": "user", "content": "x" * 900}],
        max_tokens=700, tool_schema_tokens=100, reserve_tokens=100,
    )
    assert overflow.budget_exceeded
    assert overflow.messages[-1]["content"] == "x" * 900


def _tool_turn(cid: str, text: str) -> list[Any]:
    return [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": cid, "content": text},
    ]


def test_rolling_compaction_preserves_older_turn_that_would_not_fit_uncompressed() -> None:
    pipe = ContextPipeline(rolling_keep_recent_tools=1, rolling_min_chars=80)
    big_output = "old data " * 500
    history = [
        {"role": "user", "content": "previous task"},
        *_tool_turn("old", big_output),
        {"role": "assistant", "content": "previous answer"},
        {"role": "user", "content": "current task"},
        *_tool_turn("recent", "recent result"),
    ]
    out = pipe.assemble("system", history, max_tokens=500)
    assert out.dropped_turns == 0
    assert out.rolling_compacted_tools == 1
    assert out.compacted_tool_call_ids == ("old",)
    assert any(ROLLING_COMPACT_MARKER in str(m.get("content")) for m in out.messages)
    assert any(m.get("content") == "previous task" for m in out.messages)
    assert history[2]["content"] == big_output


def test_short_tool_outputs_are_never_enlarged_by_rolling_compaction() -> None:
    pipe = ContextPipeline(rolling_keep_recent_tools=1, rolling_min_chars=80)
    history = [{"role": "user", "content": "q"}, *_tool_turn("old", "a" * 100),
               *_tool_turn("recent", "recent")]
    out = pipe.assemble("system", history, max_tokens=1000)
    assert out.rolling_compacted_tools == 0
    assert out.messages[2]["content"] is None
    assert out.messages[3]["content"] == "a" * 100


def test_hard_trim_preserves_current_user_and_permission_instruction_chain() -> None:
    pipe = ContextPipeline()
    previous = "[系统通知] [项目指令已更新] 只允许修改指定目录。"
    current = "请修复既有构建错误，不要修改其他文件。"
    supplement = "[用户在你工作时补充] 不要改变公共接口。"
    hint = "[文件状态提示]\n" + ("状态提示" * 100)
    history = [
        {"role": "user", "content": "old user " * 200},
        {"role": "user", "content": previous},
        {"role": "user", "content": current},
        *_tool_turn("big", "big output " * 500),
        {"role": "user", "content": supplement},
        {"role": "user", "content": hint},
    ]
    result = pipe.assemble("system", history, max_tokens=180)
    contents = [m.get("content") for m in result.messages]
    assert result.hard_trimmed
    assert previous in contents and current in contents and supplement in contents
    assert hint not in contents
    assert "old user " * 200 not in contents
    assert result.compacted_tool_call_ids == ()


def test_checkpoint_remains_when_budget_is_smaller_than_irreducible_context() -> None:
    from xsgent.agent.session import checkpoint_message

    checkpoint = checkpoint_message("The old task requires a particular verification step.")
    history = [checkpoint, {"role": "user", "content": "latest question"}]
    result = ContextPipeline().assemble(
        "system", history, max_tokens=20, tool_schema_tokens=100
    )
    assert result.budget_exceeded
    assert result.messages[1] == checkpoint
    assert result.messages[2]["content"] == "latest question"


async def test_rolling_compaction_eviction_forces_actual_registry_read(tmp_path) -> None:
    import json

    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.kernel import SecurityGate, ToolRuntime, WorkspaceState
    from xsgent.agent.permissions import SandboxMode
    from xsgent.agent.session import SessionStore
    from xsgent.agent.telemetry import ToolExecMeta, ToolStatus
    from xsgent.agent.tools import build_default_registry
    from xsgent.llm import ToolCall

    path = tmp_path / "target.py"
    path.write_text("".join(f"line_{i} = {i} # {'x' * 30}\n" for i in range(160)),
                    encoding="utf-8")
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    registry = build_default_registry(tmp_path)
    ws = WorkspaceState(root=tmp_path, tracker=registry.files)
    runtime = ToolRuntime(
        workspace=ws,
        security=SecurityGate(
            approval_service=ApprovalService(session, []), permission_rules=(),
            workspace_root=tmp_path,
        ),
    )

    async def read(cid: str, meta: ToolExecMeta) -> str:
        return await runtime.execute_tool_call(
            ToolCall(cid, "read_file", json.dumps({"path": "target.py"})),
            session=session, mode=SandboxMode.WORKSPACE_WRITE, executor=registry, meta=meta,
            is_in_context=lambda _: True,
        )

    first = await read("first", ToolExecMeta())
    cache = ToolExecMeta()
    assert "未重复读取" in await read("cached", cache)
    assert cache.status is ToolStatus.DEDUP_HIT
    pipe = ContextPipeline(rolling_keep_recent_tools=1, rolling_min_chars=80)
    result = pipe.assemble("system", [
        {"role": "user", "content": "review"},
        *_tool_turn("first", first), *_tool_turn("recent", "recent output"),
    ], max_tokens=20_000)
    assert result.compacted_tool_call_ids == ("first",)
    ws.evict_call_ids(result.compacted_tool_call_ids)
    fresh = ToolExecMeta()
    assert "未重复读取" not in await read("fresh", fresh)
    assert fresh.status is ToolStatus.OK
