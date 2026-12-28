"""Tests for subagent shared read-file registry and soft-timeout graceful handoff."""

from __future__ import annotations

from pathlib import Path
from typing import cast

from openai.types.chat import ChatCompletionMessageParam

from xsgent.agent.branch.shared_reads import (
    SharedReadRegistry,
    synthesize_timeout_handoff,
)
from xsgent.agent.session import Session
from xsgent.agent.tools import FileStateTracker


def test_shared_read_registry_ingest_and_format(tmp_path: Path) -> None:
    f1 = tmp_path / "src" / "alpha.py"
    f1.parent.mkdir(parents=True)
    f1.write_text("def compute():\n    return 42\n", encoding="utf-8")
    f2 = tmp_path / "src" / "beta.py"
    f2.write_text("class Worker:\n    pass\n", encoding="utf-8")

    parent_tracker = FileStateTracker()
    parent_tracker.record(f1, root=tmp_path, total_lines=2, partial=False, source="read_file")

    child_tracker = FileStateTracker()
    child_tracker.record(
        f2, root=tmp_path, total_lines=2, partial=False, source="edit_file", edited=True
    )

    reg = SharedReadRegistry()
    assert reg.ingest_tracker(parent_tracker, root=tmp_path, reader_branch="parent") == 1
    assert reg.ingest_tracker(child_tracker, root=tmp_path, reader_branch="b1") == 1

    # Sibling b2 sees both parent and b1 reads
    brief_b2 = reg.format_brief(exclude_branch="b2")
    assert "<shared_read_files>" in brief_b2
    assert "src/alpha.py" in brief_b2
    assert "src/beta.py" in brief_b2
    assert "已修改" in brief_b2

    # b1 excludes its own reads and sees only parent's
    brief_b1 = reg.format_brief(exclude_branch="b1")
    assert "src/alpha.py" in brief_b1
    assert "src/beta.py" not in brief_b1


def test_synthesize_timeout_handoff_preserves_findings_and_files(tmp_path: Path) -> None:
    f_read = tmp_path / "pkg" / "core.py"
    f_read.parent.mkdir(parents=True)
    f_read.write_text("x = 1\n", encoding="utf-8")
    f_edit = tmp_path / "pkg" / "fix.py"
    f_edit.write_text("y = 2\n", encoding="utf-8")

    tracker = FileStateTracker()
    tracker.record(f_read, root=tmp_path, total_lines=1, partial=False, source="read_file")
    tracker.record(
        f_edit, root=tmp_path, total_lines=1, partial=False, source="edit_file", edited=True
    )

    child = Session(id="child_1", cwd=str(tmp_path), created_at="2026-12-28T00:00:00Z")
    child.messages.append(
        cast(
            ChatCompletionMessageParam,
            {
                "role": "assistant",
                "content": "已定位根因在 pkg/core.py 第 1 行，并已修复 pkg/fix.py。",
                "tool_calls": [
                    {"id": "c1", "name": "read_file", "arguments": '{"path": "pkg/core.py"}'},
                    {"id": "c2", "name": "edit_file", "arguments": '{"path": "pkg/fix.py"}'},
                ],
            },
        )
    )

    handoff = synthesize_timeout_handoff(
        child, tracker, root=tmp_path, branch_id="b_sub1", timeout_seconds=120.0
    )
    assert "软超时自动收口交接" in handoff
    assert "pkg/fix.py" in handoff
    assert "pkg/core.py" in handoff
    assert "read_file → edit_file" in handoff
    assert "已定位根因" in handoff
