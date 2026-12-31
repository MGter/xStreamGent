"""1A streaming Chrome/Perfetto trace writer, sharding, and Perfetto schema validation tests."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.app.audit.scoped_export import (
    ExportCancelledError,
    ExportSelection,
    build_scoped_export_bundle,
)
from xsgent.app.audit.trace_export import (
    StreamingChromeTraceWriter,
    validate_chrome_trace_perfetto,
)


def _synthetic_session_events(
    n_pairs: int, *, secret: str = "CANARY_SECRET_XYZ"
) -> list[dict[str, Any]]:
    base = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    events: list[dict[str, Any]] = []
    for i in range(n_pairs):
        t_llm = base + timedelta(seconds=i * 2)
        t_tool = t_llm + timedelta(milliseconds=500)
        events.append(
            {
                "type": "llm/call",
                "at": t_llm.isoformat(),
                "step": i + 1,
                "turn_id": f"turn-{i}",
                "purpose": "main",
                "status": "ok",
                "model": "gpt-4o",
                "duration_ms": 320,
                "usage": {"prompt_tokens": 1000 + i * 10, "completion_tokens": 120},
                "content": f"Should never leak {secret}",
            }
        )
        events.append(
            {
                "type": "tool/executed",
                "at": t_tool.isoformat(),
                "step": i + 1,
                "turn_id": f"turn-{i}",
                "tool": "read_file",
                "status": "ok",
                # Alternate complete span vs incomplete instant event
                **({"duration_ms": 45} if i % 2 == 0 else {}),
                "args": {"path": f"/Users/alice/{secret}/file_{i}.py"},
            }
        )
    return events


def test_streaming_chrome_trace_writer_large_trace_and_perfetto_validation(tmp_path: Path) -> None:
    out_file = tmp_path / "large.chrome.json"
    canary = "CANARY_PRIVATE_TOKEN_88771"
    ev_s1 = _synthetic_session_events(600, secret=canary)
    ev_s2 = _synthetic_session_events(600, secret=canary)

    with StreamingChromeTraceWriter(include_cost=False, target_path=out_file) as writer:
        writer.write_session(
            "SESSION_A",
            ev_s1,
            alias_fn=lambda prefix, raw: f"{prefix}_1",
            pid_offset=0,
        )
        writer.write_session(
            "SESSION_B",
            ev_s2,
            alias_fn=lambda prefix, raw: f"{prefix}_2",
            pid_offset=1,
        )
        summary = writer.finish()

    raw_text = out_file.read_text(encoding="utf-8")
    assert canary not in raw_text
    assert "/Users/alice" not in raw_text
    assert summary["session_count"] == 2
    assert summary["llm_spans"] == 1200
    assert summary["tool_spans"] == 1200
    assert summary["span_count"] == 1800  # 1200 llm + 600 complete tool
    assert summary["incomplete_span_count"] == 600

    check = validate_chrome_trace_perfetto(out_file)
    assert check["valid"] is True, check["errors"]
    assert check["complete_spans"] == 1800
    assert check["instant_events"] == 600
    assert check["pids"] == [1, 2]


def test_trace_writer_refuses_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "existing.json"
    target.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        StreamingChromeTraceWriter(target_path=target)
    assert target.read_text(encoding="utf-8") == "keep"


def test_streaming_trace_writer_respects_cancellation() -> None:
    events = _synthetic_session_events(20)
    calls = 0

    def cancel_after_five() -> None:
        nonlocal calls
        calls += 1
        if calls > 5:
            raise ExportCancelledError("cancelled by test")

    with (
        StreamingChromeTraceWriter(include_cost=False) as writer,
        pytest.raises(ExportCancelledError),
    ):
        writer.write_session(
            "S_CANCEL",
            events,
            alias_fn=lambda p, _r: f"{p}_1",
            check_cancelled=cancel_after_five,
        )


def test_validate_chrome_trace_perfetto_rejects_fabricated_dur_on_instant() -> None:
    bad_doc = {
        "displayTimeUnit": "ms",
        "traceEvents": [
            {"ph": "M", "pid": 1, "tid": 0, "name": "process_name", "args": {"name": "S1"}},
            {"ph": "M", "pid": 1, "tid": 3, "name": "thread_name", "args": {"name": "tool"}},
            {
                "ph": "i",
                "s": "t",
                "pid": 1,
                "tid": 3,
                "name": "tool/executed",
                "ts": 1000,
                "dur": 500,  # forbidden on instant event
            },
        ],
    }
    res = validate_chrome_trace_perfetto(bad_doc)
    assert res["valid"] is False
    assert any("instant_must_not_have_dur" in err for err in res["errors"])


def test_scoped_export_streams_valid_perfetto_trace_into_zip(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    session.record_telemetry(
        "llm/call",
        {
            "at": base.isoformat(),
            "step": 1,
            "turn_id": "t1",
            "purpose": "main",
            "status": "ok",
            "model": "gpt-4o",
            "duration_ms": 250,
            "usage": {"prompt_tokens": 500, "completion_tokens": 80},
        },
    )
    session.record_telemetry(
        "tool/executed",
        {
            "at": (base + timedelta(milliseconds=400)).isoformat(),
            "step": 1,
            "turn_id": "t1",
            "tool": "read_file",
            "status": "ok",
            "duration_ms": 30,
        },
    )

    out_zip = tmp_path / "export.zip"
    build_scoped_export_bundle(
        store,
        selection=ExportSelection(
            session_ids=[session.id],
            include_sections=("model", "execution_trace"),
            include_cost=False,
        ),
        out_path=out_zip,
    )

    with zipfile.ZipFile(out_zip) as zf:
        chrome_bytes = zf.read("traces/execution_trace.chrome.json")
        doc = json.loads(chrome_bytes.decode("utf-8"))
        assert doc["metadata"]["streamed"] is True
        check = validate_chrome_trace_perfetto(doc)
        assert check["valid"] is True, check["errors"]
        assert check["complete_spans"] == 2


def test_scoped_trace_writer_closes_on_projection_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.record_telemetry(
        "llm/call",
        {
            "purpose": "main",
            "status": "ok",
            "model": "synthetic",
            "duration_ms": 1,
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
    )
    closed = []
    original_close = StreamingChromeTraceWriter.close

    def explode(self: StreamingChromeTraceWriter, *args: Any, **kwargs: Any) -> None:
        raise ExportCancelledError("synthetic interrupted projection")

    def close(self: StreamingChromeTraceWriter) -> None:
        original_close(self)
        closed.append(True)

    monkeypatch.setattr(StreamingChromeTraceWriter, "write_session", explode)
    monkeypatch.setattr(StreamingChromeTraceWriter, "close", close)
    target = tmp_path / "cancelled.zip"
    with pytest.raises(ExportCancelledError):
        build_scoped_export_bundle(
            store,
            ExportSelection(session_ids=[session.id], include_sections=("execution_trace",)),
            out_path=target,
        )
    assert closed == [True]
    assert not target.exists()
