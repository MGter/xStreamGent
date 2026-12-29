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
            "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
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
        assert any(
            n.startswith("hierarchy/2026-12-29/WS_001/SESSION_001/metrics.json") for n in names
        )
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
