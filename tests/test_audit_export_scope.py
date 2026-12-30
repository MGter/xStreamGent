"""44-B 作用域分层审计导出与资源限制测试（设计 0044 §44-B）。"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from xsgent.agent.session import SessionStore
from xsgent.app.audit.redact import RedactRulesConfig
from xsgent.app.audit.scoped_export import (
    ExportLimitError,
    ExportSelection,
    ExportSelectionError,
    build_scoped_export_bundle,
    dry_run_scoped_export,
    preview_export_selection,
)


def _seed_session(
    store: SessionStore,
    cwd: Path,
    *,
    title: str,
    ts_utc: datetime,
    user_text: str,
    model: str = "fake-model",
) -> str:
    sess = store.create(cwd)
    p = store.path_for(sess.id)
    at_iso = ts_utc.isoformat(timespec="seconds")
    events = [
        {"type": "session/title", "title": title, "at": at_iso},
        {
            "type": "message",
            "at": at_iso,
            "message": {"role": "user", "content": user_text},
        },
        {
            "type": "llm/call",
            "at": at_iso,
            "model": model,
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        },
        {
            "type": "usage",
            "at": at_iso,
            "purpose": "main",
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
        },
    ]
    with p.open("a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    store.invalidate_cache(sess.id)
    return sess.id


def test_preview_and_hierarchical_zip_stats_only_vs_full_text(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    ws1 = tmp_path / "proj_alpha"
    ws2 = tmp_path / "proj_beta"
    ws1.mkdir()
    ws2.mkdir()

    sid_in = _seed_session(
        store,
        ws1,
        title="Alpha Secret Investigation",
        ts_utc=datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC),
        user_text="Check SecretClientAlpha with token sk-AAAABBBBCCCCDDDDEEEE",
    )
    _seed_session(
        store,
        ws2,
        title="Old Session Out of Window",
        ts_utc=datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC),
        user_text="Old text",
    )

    sel = ExportSelection(
        time_from="2026-12-29",
        time_to="2026-12-29",
        timezone_name="UTC",
        content_mode="stats_only",
        redact_profile="strict",
        adhoc_keywords=["SecretClientAlpha"],
    )
    preview = preview_export_selection(store, sel)
    assert preview.total_matched == 1
    assert preview.sessions[0].session_id == sid_in
    assert preview.by_day == {"2026-12-29": 1}

    # Dry-run never leaks plaintext
    dry = dry_run_scoped_export(store, sel, rules_config=RedactRulesConfig())
    assert dry.session_count == 1
    dry_str = json.dumps(dry.to_dict(), ensure_ascii=False)
    assert "SecretClientAlpha" not in dry_str
    assert "sk-AAAABBBBCCCCDDDDEEEE" not in dry_str

    # stats_only bundle has ZERO transcript.md / events.jsonl and ZERO user prompt text
    stats_zip = tmp_path / "stats.zip"
    res_stats = build_scoped_export_bundle(
        store, sel, out_path=stats_zip, rules_config=RedactRulesConfig()
    )
    assert res_stats.session_count == 1
    with zipfile.ZipFile(stats_zip, "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "summary/audit-multi.json" in names
        assert not any(n.endswith("transcript.md") for n in names)
        assert not any(n.endswith("events.jsonl") for n in names)
        assert any(n.startswith("hierarchy/DAY_001/WS_001/SESSION_001/metrics.json") for n in names)
        for name in names:
            body = zf.read(name).decode("utf-8")
            assert "SecretClientAlpha" not in body
            assert "sk-AAAABBBBCCCCDDDDEEEE" not in body
            assert "Alpha Secret Investigation" not in body

    # full_text bundle includes redacted transcript.md & events.jsonl, still zero leaks
    sel_full = ExportSelection(
        time_from="2026-12-29",
        time_to="2026-12-29",
        timezone_name="UTC",
        session_ids=[sid_in],
        content_mode="full_text",
        redact_profile="strict",
        adhoc_keywords=["SecretClientAlpha"],
    )
    full_zip = tmp_path / "full.zip"
    build_scoped_export_bundle(store, sel_full, out_path=full_zip, rules_config=RedactRulesConfig())
    with zipfile.ZipFile(full_zip, "r") as zf:
        names = set(zf.namelist())
        assert any(n.endswith("transcript.md") for n in names)
        assert any(n.endswith("events.jsonl") for n in names)
        for name in names:
            body = zf.read(name).decode("utf-8")
            assert "SecretClientAlpha" not in body
            assert "sk-AAAABBBBCCCCDDDDEEEE" not in body


def test_scoped_export_enforces_limits_and_fail_closed_policy(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_session(
        store,
        ws,
        title="S1",
        ts_utc=datetime(2026, 12, 29, 8, 0, 0, tzinfo=UTC),
        user_text="hello 1",
    )
    _seed_session(
        store,
        ws,
        title="S2",
        ts_utc=datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC),
        user_text="hello 2",
    )

    # Disallow unredacted without explicit flag
    with pytest.raises(ExportSelectionError):
        preview_export_selection(store, ExportSelection(redact_profile="none"))

    # Disallow invalid time range
    with pytest.raises(ExportSelectionError):
        preview_export_selection(
            store, ExportSelection(time_from="2026-12-30", time_to="2026-12-29")
        )

    # Enforce max_sessions limit
    with pytest.raises(ExportLimitError) as exc_info:
        build_scoped_export_bundle(
            store,
            ExportSelection(max_sessions=1),
            rules_config=RedactRulesConfig(),
        )
    assert exc_info.value.code == "MAX_SESSIONS_EXCEEDED"


def test_stats_export_never_serializes_auxiliary_text_or_provider_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent import choices, trace_audit

    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "workspace-private-label"
    ws.mkdir()
    sid = _seed_session(
        store,
        ws,
        title="private-title",
        ts_utc=datetime(2026, 12, 29, 10, tzinfo=UTC),
        user_text="private-prompt-text",
        model="private-provider-route",
    )
    for path, event in (
        (
            choices.choice_history_path(),
            {"type": "user/choice", "source": "suggest", "text": "private-choice-freeform"},
        ),
        (
            trace_audit.trace_audit_path(),
            {"type": "remote/connect", "text": "private-trace-freeform"},
        ),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({**event, "session_id": sid, "at": "2026-12-29T10:00:00Z"}) + "\n",
            encoding="utf-8",
        )
    result = build_scoped_export_bundle(
        store,
        ExportSelection(session_ids=[sid], redact_profile="standard"),
        out_path=tmp_path / "safe.zip",
        rules_config=RedactRulesConfig(),
    )
    assert result.output_path is not None
    with zipfile.ZipFile(result.output_path) as zf:
        content = b"".join(zf.read(name) for name in zf.namelist())
        for raw in (
            sid,
            "workspace-private-label",
            "private-title",
            "private-prompt-text",
            "private-provider-route",
            "private-choice-freeform",
            "private-trace-freeform",
        ):
            assert raw.encode() not in content
        summary = json.loads(zf.read("summary/audit-multi.json"))
        assert summary["usage"]["llm_calls"] == 1
        # The usage ledger must be retained without duplicating llm/call measurements.
        assert summary["usage"]["total_tokens"] == 150
        assert summary["coverage"]["rsi"] == "projected_allowlist"
        assert summary["coverage"]["choices"] == "projected_allowlist"
        assert summary["coverage"]["traces"] == "projected_allowlist"
        assert "summary/rsi.json" in zf.namelist()
        assert "summary/choices.json" in zf.namelist()
        assert "summary/traces.json" in zf.namelist()


def test_export_blocks_snapshot_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from xsgent.app.audit import scoped_export

    store = SessionStore(tmp_path / "sessions")
    sid = _seed_session(
        store,
        tmp_path,
        title="a",
        ts_utc=datetime(2026, 12, 29, 10, tzinfo=UTC),
        user_text="a",
    )
    real_build = scoped_export.build_session_audit

    def changed(*args, **kwargs):
        result = real_build(*args, **kwargs)
        with store.path_for(sid).open("a", encoding="utf-8") as handle:
            handle.write("\n")
        return result

    monkeypatch.setattr(scoped_export, "build_session_audit", changed)
    target = tmp_path / "drift.zip"
    with pytest.raises(ExportSelectionError, match="变化"):
        build_scoped_export_bundle(
            store,
            ExportSelection(session_ids=[sid]),
            out_path=target,
            rules_config=RedactRulesConfig(),
        )
    assert not target.exists()


def test_selected_text_does_not_include_other_sessions_or_raw_event_fields(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    at = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
    a = _seed_session(store, tmp_path, title="A", ts_utc=at, user_text="A-visible")
    b = _seed_session(store, tmp_path, title="B", ts_utc=at, user_text="B-NOTEXT-CANARY")
    store.append_event(
        a,
        {
            "type": "tool/executed",
            "at": at.isoformat(),
            "tool": "synthetic",
            "arguments": "RAW-ARGS-CANARY",
            "unknown": "RAW-EVENT-CANARY",
        },
    )
    result = build_scoped_export_bundle(
        store,
        ExportSelection(session_ids=[a, b], content_mode="full_text", text_session_ids=[a]),
        rules_config=RedactRulesConfig(),
        return_bytes=True,
    )
    import io

    with zipfile.ZipFile(io.BytesIO(result.zip_bytes or b"")) as package:
        all_data = b"".join(package.read(name) for name in package.namelist())
        assert b"A-visible" in all_data
        for marker in (b"B-NOTEXT-CANARY", b"RAW-ARGS-CANARY", b"RAW-EVENT-CANARY"):
            assert marker not in all_data
        assert sum(name.endswith("/transcript.md") for name in package.namelist()) == 1


def test_utc_export_does_not_require_system_timezone_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zoneinfo import ZoneInfoNotFoundError

    from xsgent.app.audit import scoped_export

    def unavailable(_name: str):
        raise ZoneInfoNotFoundError("synthetic missing database")

    monkeypatch.setattr(scoped_export, "ZoneInfo", unavailable)
    start, end, *_ = scoped_export.resolve_time_window("2026-12-29", "2026-12-29", "UTC")
    assert start is not None and end is not None and end - start == 86400
    with pytest.raises(ExportSelectionError):
        scoped_export.resolve_time_window("2026-12-29", "2026-12-29", "Not/AZone")


def test_export_date_bounds_respect_iana_dst_transition() -> None:
    from xsgent.app.audit.scoped_export import resolve_time_window

    start, end, *_ = resolve_time_window("2026-03-08", "2026-03-08", "America/New_York")
    assert start is not None and end is not None and end - start == 23 * 3600


def test_scoped_export_include_sections_filters_summary_files(tmp_path: Path) -> None:
    import zipfile

    store = SessionStore(tmp_path / "sessions")
    sess = store.create(tmp_path)
    sess.set_title("Section selection test")
    now = "2026-06-15T12:00:00+00:00"
    store.append_event(
        sess.id,
        {"type": "llm/call", "at": now, "model": "demo", "usage": {"prompt_tokens": 5}},
    )

    out_zip = tmp_path / "out.zip"
    sel = ExportSelection(
        session_ids=[sess.id],
        include_sections=("model", "harness"),
    )
    res = build_scoped_export_bundle(store, sel, out_path=out_zip)
    assert res.output_path == out_zip
    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
        assert "summary/audit-multi.json" in names
        assert "summary/traces.json" in names
        assert "summary/choices.json" not in names
        assert "summary/rsi.json" not in names
        summary = json.loads(zf.read("summary/audit-multi.json"))
        assert summary["included_sections"] == ["model", "harness"]
        assert summary["coverage"]["choices"] == "omitted"
        assert summary["coverage"]["rsi"] == "omitted"
        assert summary["coverage"]["traces"] == "projected_allowlist"
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["included_sections"] == ["model", "harness"]
        assert manifest["coverage"]["choices"] == "omitted"
        assert "suggestions" not in json.loads(zf.read("summary/traces.json"))

    # Omitting model must omit hierarchical model metrics and the Markdown
    # token count, not merely remove one pointer from the JSON summary.
    harness_zip = tmp_path / "harness-only.zip"
    build_scoped_export_bundle(
        store,
        ExportSelection(session_ids=[sess.id], include_sections=("harness",)),
        out_path=harness_zip,
    )
    with zipfile.ZipFile(harness_zip) as zf:
        names = set(zf.namelist())
        assert not any(name.endswith(("/metrics.json", "/report.md")) for name in names)
        summary = json.loads(zf.read("summary/audit-multi.json"))
        assert "usage" not in summary and "sessions" not in summary and "cost" not in summary
        assert "Tokens" not in zf.read("summary/audit-multi.md").decode()
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["included_sections"] == ["harness"]
        assert all("model" not in row and not row["files"] for row in manifest["sessions"])
        assert set(names) == {
            "summary/traces.json",
            "summary/audit-multi.json",
            "summary/audit-multi.md",
            "manifest.json",
        }

    with pytest.raises(ExportSelectionError):
        build_scoped_export_bundle(
            store,
            ExportSelection(session_ids=[sess.id], include_sections=()),
        )
    with pytest.raises(ExportSelectionError):
        build_scoped_export_bundle(
            store,
            ExportSelection(session_ids=[sess.id], include_sections=("unknown",)),
        )


def test_preview_skips_oversized_or_corrupt_sessions_and_explicit_still_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.app.audit import scoped_export

    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    at = datetime(2026, 12, 30, 10, 0, 0, tzinfo=UTC)

    good_sid = _seed_session(store, ws, title="Good Session", ts_utc=at, user_text="ok")
    oversized_sid = _seed_session(
        store, ws, title="Oversized Line", ts_utc=at, user_text="x" * 2048
    )
    broken_sid = _seed_session(store, ws, title="Broken Tail", ts_utc=at, user_text="ok")
    with store.path_for(broken_sid).open("ab") as fh:
        fh.write(b'{"type": "message", "truncated": true')  # incomplete tail line

    # Subagent session with a giant line must be pruned via meta peek before snapshot read.
    sub = store.create(ws, parent_id=good_sid)
    with store.path_for(sub.id).open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "message",
                    "at": at.isoformat(),
                    "message": {"role": "user", "content": "y" * 2048},
                }
            )
            + "\n"
        )
    store.invalidate_cache(sub.id)

    monkeypatch.setattr(scoped_export, "MAX_SESSION_LINE_BYTES", 1024)

    preview = preview_export_selection(
        store,
        ExportSelection(
            time_from="2026-12-30",
            time_to="2026-12-30",
            timezone_name="UTC",
            max_read_bytes=1_000_000,
        ),
    )
    assert [c.session_id for c in preview.sessions] == [good_sid]
    assert preview.skipped_count == 2
    assert preview.truncated is False

    unlimited = preview_export_selection(
        store,
        ExportSelection(time_from="2026-12-30", time_to="2026-12-30", timezone_name="UTC"),
    )
    assert {c.session_id for c in unlimited.sessions} == {good_sid, oversized_sid}
    assert unlimited.skipped_count == 1

    # Explicit programmatic budgets still fail closed for oversized sessions.
    with pytest.raises(ExportLimitError) as exc_info:
        preview_export_selection(
            store, ExportSelection(session_ids=[oversized_sid], max_read_bytes=1_000_000)
        )
    assert exc_info.value.code == "SESSION_LINE_TOO_LARGE"
    with pytest.raises(ExportSelectionError):
        preview_export_selection(store, ExportSelection(session_ids=[broken_sid]))


def test_preview_truncate_discovery_and_mtime_prune_and_multi_megabyte_line(
    tmp_path: Path,
) -> None:
    import os

    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()

    # Old session whose mtime is 5 days before the query window and has broken tail:
    # mtime pre-filter should skip it without even reading or incrementing skipped_count.
    old_sid = _seed_session(
        store,
        ws,
        title="Very Old",
        ts_utc=datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC),
        user_text="old",
    )
    old_path = store.path_for(old_sid)
    with old_path.open("ab") as fh:
        fh.write(b"{broken-old-tail")
    old_ts = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC).timestamp()
    os.utime(old_path, (old_ts, old_ts))

    # Session with a 2.5 MiB message line (above old 2 MiB limit, within 8 MiB cap).
    at = datetime(2026, 12, 30, 11, 0, 0, tzinfo=UTC)
    big_sid = _seed_session(
        store,
        ws,
        title="Big Message Line",
        ts_utc=at,
        user_text="A" * (2_500_000),
    )
    s2 = _seed_session(store, ws, title="Recent 2", ts_utc=at, user_text="hello 2")
    s3 = _seed_session(store, ws, title="Recent 3", ts_utc=at, user_text="hello 3")

    preview_all = preview_export_selection(
        store,
        ExportSelection(time_from="2026-12-30", time_to="2026-12-30", timezone_name="UTC"),
    )
    assert {c.session_id for c in preview_all.sessions} == {big_sid, s2, s3}
    assert preview_all.skipped_count == 0

    # Exporting the 2.5 MiB line session safely omits oversized message content in full_text mode.
    zip_out = tmp_path / "big.zip"
    build_scoped_export_bundle(
        store,
        ExportSelection(
            session_ids=[big_sid],
            content_mode="full_text",
            text_session_ids=[big_sid],
        ),
        out_path=zip_out,
        rules_config=RedactRulesConfig(),
    )
    with zipfile.ZipFile(zip_out) as zf:
        transcript = next(
            zf.read(name).decode("utf-8")
            for name in zf.namelist()
            if name.endswith("transcript.md")
        )
        assert "[结构化或超长内容已省略]" in transcript

    # truncate_discovery caps preview cleanly instead of failing with MAX_SESSIONS_EXCEEDED.
    truncated = preview_export_selection(
        store,
        ExportSelection(
            time_from="2026-12-30",
            time_to="2026-12-30",
            timezone_name="UTC",
            max_sessions=2,
        ),
        truncate_discovery=True,
    )
    assert len(truncated.sessions) == 2
    assert truncated.truncated is True

    with pytest.raises(ExportLimitError) as exc_info:
        preview_export_selection(
            store,
            ExportSelection(
                time_from="2026-12-30",
                time_to="2026-12-30",
                timezone_name="UTC",
                max_sessions=2,
            ),
            truncate_discovery=False,
        )
    assert exc_info.value.code == "MAX_SESSIONS_EXCEEDED"
