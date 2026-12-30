"""P-TRACE-0 离线 Chrome/Perfetto 执行 Trace 安全导出专项测试。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from xsgent.agent.session import Session, SessionStore
from xsgent.app.audit.scoped_export import (
    ExportCancelledError,
    ExportSelection,
    build_scoped_artifacts,
    build_scoped_export_bundle,
)
from xsgent.config import ModelPrice


def _seed_trace_session(store: SessionStore, workspace: Path) -> Session:
    session = store.create(workspace)
    session.set_model("claude-sonnet-4-5")
    session.append_message({"role": "user", "content": "SECRET_CANARY_USER_PROMPT_999"})
    session.record_telemetry(
        "turn/claim",
        {"turn_id": "turn-1", "started_at": "2026-12-30T09:00:00Z"},
    )
    session.record_telemetry(
        "llm/call",
        {
            "turn_id": "turn-1",
            "step": 1,
            "purpose": "main",
            "model": "claude-sonnet-4-5",
            "protocol": "anthropic",
            "status": "ok",
            "duration_ms": 1200,
            "ttft_ms": 180,
            "finish_reason": "tool_calls",
            "prefix_break_reason": "rolling_tool_fold",
            "usage": {
                "prompt_tokens": 2000,
                "completion_tokens": 150,
                "total_tokens": 2150,
                "cached_tokens": 500,
                "cache_write_tokens": 800,
            },
            "at": "2026-12-30T09:00:02Z",
        },
    )
    # Incomplete LLM call (missing duration_ms) -> must become ph="i", s="t", incomplete=True
    session.record_telemetry(
        "llm/call",
        {
            "turn_id": "turn-1",
            "step": 2,
            "purpose": "main",
            "model": "claude-sonnet-4-5",
            "protocol": "anthropic",
            "status": "error",
            "at": "2026-12-30T09:00:03Z",
        },
    )
    session.record_telemetry(
        "tool/executed",
        {
            "turn_id": "turn-1",
            "call_id": "call-secret-1",
            "tool": "read_file",
            "status": "ok",
            "reason_code": "OK",
            "duration_ms": 45,
            "path": "/Users/alice/private_repo/secret_canary_file.py",
            "arguments": {"secret_arg": "DO_NOT_LEAK_ARGS"},
            "output": "DO_NOT_LEAK_TOOL_OUTPUT",
            "at": "2026-12-30T09:00:04Z",
        },
    )
    session.record_telemetry(
        "turn/completed",
        {
            "turn_id": "turn-1",
            "outcome": "completed",
            "duration_ms": 4000,
            "at": "2026-12-30T09:00:04Z",
        },
    )
    return session


def test_execution_trace_is_opt_in_default_off(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_trace_session(store, ws)

    _preview, files, manifest, _report, _warnings = build_scoped_artifacts(store, ExportSelection())
    assert "execution_trace" not in manifest["included_sections"]
    assert "traces/execution_trace.chrome.json" not in files
    assert "traces/trace_summary.json" not in files
    assert manifest["coverage"]["execution_trace"] == "omitted"


def test_execution_trace_whitelist_projection_privacy_and_incomplete_spans(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    session = _seed_trace_session(store, ws)

    prices = {
        "claude-sonnet-4-5": ModelPrice(
            model="claude-sonnet-4-5",
            input_per_million=3.0,
            cached_input_per_million=0.3,
            cache_write_per_million=3.75,
            output_per_million=15.0,
        )
    }

    # 1. With include_cost=False (default)
    zip_path = tmp_path / "bundle_no_cost.zip"
    build_scoped_export_bundle(
        store,
        ExportSelection(
            session_ids=[session.id],
            include_sections=("model", "execution_trace"),
            include_cost=False,
        ),
        out_path=zip_path,
        prices=prices,
    )
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert "traces/execution_trace.chrome.json" in names
        assert "traces/trace_summary.json" in names
        raw_chrome = zf.read("traces/execution_trace.chrome.json").decode("utf-8")
        raw_summary = zf.read("traces/trace_summary.json").decode("utf-8")

    # Canary / privacy boundary checks: zero free text, zero raw paths, zero raw tool args/output
    for forbidden in (
        "SECRET_CANARY_USER_PROMPT_999",
        "DO_NOT_LEAK_ARGS",
        "DO_NOT_LEAK_TOOL_OUTPUT",
        "secret_canary_file.py",
        "/Users/alice",
    ):
        assert forbidden not in raw_chrome
        assert forbidden not in raw_summary

    chrome = json.loads(raw_chrome)
    summary = json.loads(raw_summary)
    assert chrome["metadata"]["relative_time_us"] is True
    assert chrome["metadata"]["include_cost"] is False
    assert "known_cost_usd" not in summary
    assert summary["cache_write_tokens"] == 800
    assert summary["prefix_break_reasons"] == {"rolling_tool_fold": 1}

    events = chrome["traceEvents"]
    llm_complete = [e for e in events if e.get("cat") == "llm" and e.get("ph") == "X"]
    llm_incomplete = [e for e in events if e.get("cat") == "llm" and e.get("ph") == "i"]
    tool_spans = [e for e in events if e.get("cat") == "tool" and e.get("ph") == "X"]

    assert len(llm_complete) == 1
    assert llm_complete[0]["dur"] == 1_200_000
    assert llm_complete[0]["args"]["cache_write_tokens"] == 800
    assert "known_cost_usd" not in llm_complete[0]["args"]

    assert len(llm_incomplete) == 1
    assert llm_incomplete[0]["s"] == "t"
    assert llm_incomplete[0]["args"]["incomplete"] is True
    assert "dur" not in llm_incomplete[0]

    assert len(tool_spans) == 1
    assert tool_spans[0]["dur"] == 45_000
    assert tool_spans[0]["args"]["file_ids"]  # aliased FILE id
    assert all(fid.startswith("FILE_") for fid in tool_spans[0]["args"]["file_ids"])

    # 2. With include_cost=True -> cost appears
    _preview, files_cost, _manifest, _rep, _warn = build_scoped_artifacts(
        store,
        ExportSelection(
            session_ids=[session.id],
            include_sections=("model", "execution_trace"),
            include_cost=True,
        ),
        prices=prices,
    )
    summary_cost = json.loads(files_cost["traces/trace_summary.json"].decode("utf-8"))
    assert summary_cost["known_cost_usd"] is not None
    assert summary_cost["known_cost_usd"] > 0


def test_execution_trace_respects_cancellation(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    session = _seed_trace_session(store, ws)

    calls = 0

    def cancel_soon() -> bool:
        nonlocal calls
        calls += 1
        return calls > 4

    with pytest.raises(ExportCancelledError):
        build_scoped_artifacts(
            store,
            ExportSelection(
                session_ids=[session.id],
                include_sections=("model", "execution_trace"),
            ),
            cancelled=cancel_soon,
        )


def test_trace_rejects_arbitrary_enum_values_and_unknown_clock() -> None:
    from xsgent.app.audit.trace_export import project_execution_trace

    canary = "SECRET_FIELD_NOT_ALLOWED_123"
    events = [
        {
            "type": "llm/call",
            "at": "2026-12-30T09:00:00Z",
            "duration_ms": 3000,
            "purpose": canary,
            "status": canary,
            "protocol": canary,
            "finish_reason": canary,
            "prefix_break_reason": canary,
        },
        {
            "type": "tool/executed",
            "at": "2026-12-30T09:00:02Z",
            "duration_ms": 100,
            "tool": canary,
            "status": canary,
            "reason_code": canary,
        },
        {"type": "compaction", "at": "2026-12-30T09:00:03Z", "trigger": canary},
        {"type": "llm/call", "duration_ms": 10},
        {
            "type": "turn/completed",
            "at": "2026-12-30T09:00:03Z",
            "active_ms": 100,
            "outcome": canary,
        },
    ]
    trace, summary = project_execution_trace(
        [("SESSION_1", events)], alias_fn=lambda k, _: f"{k}_1"
    )
    assert canary not in json.dumps((trace, summary))
    assert summary["missing_timestamp_count"] == 1
    llm = next(e for e in trace["traceEvents"] if e.get("cat") == "llm")
    assert llm["ts"] == 0 and llm["dur"] == 3_000_000
    assert next(e for e in trace["traceEvents"] if e.get("cat") == "turn")["ph"] == "i"
    assert trace["metadata"]["cross_session_clock_aligned"] is False
