"""固定窗口、逐调用大输出计数和取消证据归因。"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from xsgent.agent.session import SessionStore
from xsgent.app.audit.rsi import build_rsi_report, format_rsi_markdown

END = datetime.fromisoformat("2026-12-27T10:12:42+08:00")
START = "2026-12-25T02:12:42Z"


def test_event_window_counts_calls_not_tools(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    old = store.create(tmp_path)
    before = "2026-12-25T02:12:41.999Z"
    old.append_audit_event({"type": "turn/started", "at": before})
    old.append_audit_event({"type": "session/archive", "at": START})
    for at, size, tool in [
        (before, 15000, "read_file"),
        (START, 12000, "read_file"),
        (START, 12001, "read_file"),
        (START, 16000, "read_file"),
        (START, 17000, "run_command"),
        ("2026-12-27T02:12:41.999Z", 15000, "result_read"),
        (END.isoformat(), 16000, "read_file"),
        ("invalid", 16000, "read_file"),
    ]:
        session.append_audit_event(
            {"type": "tool/executed", "tool": tool, "at": at, "output_chars": size, "status": "ok"}
        )
    os.utime(store.path_for(session.id), (1, 1))
    report = build_rsi_report(store, since_days=2, until=END, cwd=tmp_path)
    assert report["sessions_scanned"] == 1
    row = next(r for r in report["failure_registry"] if r["rule_id"] == "R11_TOOL_OUTPUT_BLOAT")
    assert row["occurrences"] == 3
    assert row["breakdown"] == {"read_file": 2, "result_read": 1}
    assert datetime.fromisoformat(report["window"]["end_exclusive"]) == END
    assert "事件范围" in format_rsi_markdown(report)


def test_cancel_evidence_does_not_imply_rejection_or_steering(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    child = store.create(tmp_path)
    parent.append_audit_event(
        {"type": "branch/spawned", "branch_id": "b", "child_id": child.id, "at": START}
    )
    parent.append_audit_event(
        {"type": "branch/completed", "branch_id": "b", "status": "timeout", "at": START}
    )
    for i, at in enumerate([START, "2026-12-25T02:13:42Z", "2026-12-25T02:13:44Z"]):
        child.append_audit_event(
            {
                "type": "turn/completed",
                "turn_id": str(i),
                "trigger": "subagent",
                "status": "cancelled",
                "timing_ms": {"wall": 45000},
                "at": at,
            }
        )
    # 两个候选回合紧邻同一停止事件，不凭时长猜测。
    parent.append_audit_event(
        {"type": "branch/stopped", "branch_id": "b", "at": "2026-12-25T02:13:43Z"}
    )
    parent.append_audit_event(
        {
            "type": "turn/completed",
            "turn_id": "u",
            "trigger": "user",
            "status": "cancelled",
            "cancel_reason": "user_stop",
            "at": START,
        }
    )
    report = build_rsi_report(store, since_days=2, until=END)
    assert report["cancellations"] == {
        "total": 4,
        "by_trigger": {"user": 1, "subagent": 3},
        "by_reason": {"timeout": 1, "unknown": 2, "user_stop": 1},
    }
    assert not any(r["rule_id"].startswith("R18") for r in report["failure_registry"])
