"""针对 48 小时审计修复手册（#1–#11）的回归与契约测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _runtime_factories import make_branch_engine
from pydantic import SecretStr

from xsgent.agent.branch.engine import BranchHandle, BranchSnapshot
from xsgent.agent.loop import _extract_partial_branch_result
from xsgent.agent.output_filter import _trim_preserving_errors
from xsgent.agent.permissions import PermissionState
from xsgent.agent.tools import (
    FileEdit,
    FileStateTracker,
    ToolContext,
    ToolError,
    _apply_edit,
    _polling_shell_hint,
    _sync_readonly_shell_file_read,
)
from xsgent.app.audit.behavior import _empty_effort_row, collect_behavior
from xsgent.app.audit.events import collect_children
from xsgent.config import Settings, policy_from_settings
from xsgent.extensions.features import Skill, filter_skills_for_workspace
from xsgent.prompt import build_system_prompt


def test_01_tiered_policy_defaults() -> None:
    settings = Settings(api_key=SecretStr(""), model="m")
    policy = policy_from_settings(settings)
    assert policy.branch_budget_mode == "enforce"
    assert policy.request_guard_mode == "enforce"
    assert policy.claim_gate_mode == "enforce"
    assert policy.read_budget_mode == "observe"
    assert policy.file_hint_mode == "observe"
    assert policy.effort_policy_mode == "observe"


def test_02_partial_branch_result_extracted_on_timeout() -> None:
    child = SimpleNamespace(
        messages=[
            {
                "role": "assistant",
                "content": "已经定位到 loop.py 的超时根因，准备写修复。",
                "tool_calls": [
                    {
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "src/xsgent/agent/loop.py"}',
                        }
                    },
                    {
                        "function": {
                            "name": "edit_file",
                            "arguments": '{"path": "src/xsgent/agent/tools.py"}',
                        }
                    },
                ],
            }
        ]
    )
    handle = BranchHandle(
        snapshot=BranchSnapshot(
            branch_id="b-timeout",
            child_id="child-1",
            parent_session_id="parent-1",
            parent_branch_id="trunk",
            description="demo",
        )
    )
    out = _extract_partial_branch_result(child, handle)  # type: ignore[arg-type]
    assert "[部分结果保留" in out
    assert "src/xsgent/agent/loop.py" in out
    assert "src/xsgent/agent/tools.py" in out
    assert "已经定位到 loop.py 的超时根因" in out


def test_02_known_workspace_facts_injected_into_child_context() -> None:
    engine = make_branch_engine(
        parent_session_id="parent-1",
        trunk_messages_provider=lambda: [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "src/xsgent/config.py"}',
                        }
                    }
                ],
            }
        ],
    )
    summary = engine._build_known_read_summary(exclude_branch_id="b1")
    assert "<known_workspace_facts>" in summary
    assert "src/xsgent/config.py" in summary


def test_03_small_file_preview_auto_refreshes_read_state(tmp_path: Path) -> None:
    f = tmp_path / "small.py"
    f.write_text("x = 1\ny = 2\n", encoding="utf-8")
    tracker = FileStateTracker()
    with pytest.raises(ToolError) as exc_info:
        tracker.check_writable(f, "small.py", root=tmp_path)
    assert "已自动刷新已读状态" in str(exc_info.value)
    # 第二次校验应直接通过，无需额外 read_file
    tracker.check_writable(f, "small.py", root=tmp_path)


def test_03_edit_not_found_includes_fuzzy_near_match() -> None:
    text = "def greet(name):\n    msg = f'hello {name}'\n    return msg\n"
    with pytest.raises(ToolError) as exc_info:
        edit = FileEdit(old_string="    msg = f'hi {name}'", new_string="    msg = 'ok'")
        _apply_edit(text, "demo.py", edit)
    assert "最相近内容参考" in str(exc_info.value)
    assert "hello {name}" in str(exc_info.value)


def test_03_readonly_shell_cat_syncs_file_state(tmp_path: Path) -> None:
    f = tmp_path / "note.py"
    f.write_text("a = 1\n", encoding="utf-8")
    tracker = FileStateTracker()
    ctx = ToolContext(root=tmp_path, files=tracker)
    _sync_readonly_shell_file_read("cat note.py", ctx)
    tracker.check_writable(f, "note.py", root=tmp_path)


def test_04_system_prompt_has_align_before_editing_and_anti_shell_read() -> None:
    prompt = build_system_prompt(PermissionState())
    assert "Align before editing on large or open-ended work" in prompt
    assert "ask_user" in prompt
    assert "read_file or read_symbol first instead of shell sed/cat/grep" in prompt


def test_07_output_filter_preserves_middle_traceback_when_over_budget() -> None:
    head = "\n".join(f"collecting item {i} " + ("." * 40) for i in range(40))
    middle = (
        "tests/test_demo.py::test_x FAILED\n"
        "Traceback (most recent call last):\n"
        "  File 'a.py', line 10, in foo\n"
        "AssertionError: expected 42 got 0\n"
    )
    tail = "\n".join(f"cleanup line {i} " + ("." * 40) for i in range(40))
    full = f"{head}\n{middle}\n{tail}"
    trimmed, omitted = _trim_preserving_errors(full, budget=1200)
    assert len(trimmed) <= 1200
    assert omitted > 0
    assert "AssertionError: expected 42 got 0" in trimmed


def test_08_domain_skills_filtered_by_workspace(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    sk_cpp = Skill(
        name="cpp-build", description="cpp", path=tmp_path / "cpp/SKILL.md", source="builtin"
    )
    sk_trace = Skill(
        name="trace-code", description="trace", path=tmp_path / "t/SKILL.md", source="builtin"
    )
    visible = filter_skills_for_workspace([sk_cpp, sk_trace], tmp_path)
    assert [s.name for s in visible] == ["trace-code"]
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n", encoding="utf-8"
    )
    visible2 = filter_skills_for_workspace([sk_cpp, sk_trace], tmp_path)
    assert [s.name for s in visible2] == ["cpp-build", "trace-code"]


def test_09_polling_shell_hint_warns_on_sleep() -> None:
    hint = _polling_shell_hint("sleep 5")
    assert "command_output" in hint
    assert "branch_wait" in hint


def test_10_audit_merges_branch_completed_partial_and_worktree() -> None:
    events: list[dict[str, Any]] = [
        {"type": "subagent/started", "child_id": "c1", "role": "explorer", "isolation": "worktree"},
        {
            "type": "branch/completed",
            "child_id": "c1",
            "branch_id": "b1",
            "status": "timeout",
            "partial_result_preserved": True,
            "worktree_id": "wt-1",
        },
    ]
    fake_store = SimpleNamespace(exists=lambda _cid: False, load_events=lambda _cid: [])
    tree, meta = collect_children(fake_store, events)  # type: ignore[arg-type]
    assert len(tree) == 1
    assert tree[0]["partial_result_preserved"] is True
    assert meta["worktree_outcomes"]["used"] == 1


def test_11_effort_row_tracks_prompt_and_cached_tokens() -> None:
    row = _empty_effort_row()
    assert "prompt_tokens" in row and "cached_tokens" in row
    events: list[dict[str, Any]] = [
        {
            "type": "llm/call",
            "request_id": "r1",
            "turn_id": "t1",
            "model": "auto/gpt-6.3-astra",
            "reasoning_effort": "high",
            "status": "ok",
            "duration_ms": 1200,
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 800,
                "completion_tokens": 200,
                "reasoning_tokens": 50,
            },
            "tool_calls_emitted": ["read_file"],
        }
    ]
    beh = collect_behavior("s1", events, lambda _cid: [])
    eff = beh["auto/gpt-6.3-astra"]["by_effort"]["high"]
    assert eff["prompt_tokens"] == 1000
    assert eff["cached_tokens"] == 800
    assert eff["requests"] == 1
