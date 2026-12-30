from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from xsgent.agent import trace_audit


def test_trace_stream_filters_before_limit_and_reports_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "trace.jsonl"
    now = datetime.now(UTC).isoformat()
    rows = [
        {"type": "tool/trace", "at": now, "session_id": "selected", "seq": n}
        for n in range(3)
    ] + [
        {"type": "tool/trace", "at": now, "session_id": "other", "seq": n}
        for n in range(6)
    ]
    source.write_bytes(
        b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        + b"not-json\n"
        + b'{"type":"incomplete"'
    )
    monkeypatch.setattr(trace_audit, "trace_audit_path", lambda: source)

    def no_full_read(*args, **kwargs):
        raise AssertionError("whole-file read forbidden")

    monkeypatch.setattr(Path, "read_text", no_full_read)
    snapshot = trace_audit.read_global_trace_snapshot(session_id="selected", limit=2)
    assert [event["seq"] for event in snapshot.events] == [1, 2]
    assert snapshot.coverage["matched_events"] == 3
    assert snapshot.coverage["omitted_by_limit"] == 1
    assert snapshot.coverage["invalid_lines"] == 1
    assert snapshot.coverage["incomplete_tail"] is True
    assert snapshot.coverage["status"] == "partial"
    report = trace_audit.build_lifecycle_traces_audit(
        global_events=snapshot.events, global_coverage=snapshot.coverage
    )
    assert report["global_trace_coverage"] == snapshot.coverage


def test_trace_oversize_line_is_drained_without_losing_next_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "trace.jsonl"
    source.write_bytes(b"x" * 150 + b'\n{"type":"kept"}\n')
    monkeypatch.setattr(trace_audit, "trace_audit_path", lambda: source)
    monkeypatch.setattr(trace_audit, "MAX_TRACE_LINE_BYTES", 64)
    snapshot = trace_audit.read_global_trace_snapshot()
    assert snapshot.events == [{"type": "kept"}]
    assert snapshot.coverage["invalid_lines"] == 1
    assert snapshot.coverage["status"] == "partial"
