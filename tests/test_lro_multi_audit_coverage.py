"""LRO-12: a missing or corrupt session is not an apparently complete audit."""

from pathlib import Path

import pytest

from xsgent.agent.session import SessionError, SessionStore
from xsgent.app.audit import build_multi_session_audit


def test_multi_audit_window_reports_skips_and_bad_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(tmp_path / "sessions")
    good = store.create(tmp_path)
    good.append_message({"role": "user", "content": "synthetic current event"})
    bad = store.create(tmp_path)
    bad.append_message({"role": "user", "content": "synthetic second event"})
    broken = store.create(tmp_path)
    broken.append_message({"role": "user", "content": "synthetic third event"})
    with store.path_for(good.id).open("ab") as handle:
        handle.write(b"bad synthetic line\n")

    original = store.iter_lines

    def read_lines(sid: str):
        if sid == bad.id:
            raise SessionError("synthetic unreadable log")
        yield from original(sid)

    monkeypatch.setattr(store, "iter_lines", read_lines)
    report = build_multi_session_audit(store, since_days=1, prices={})
    coverage = report["scope"]["coverage"]
    assert coverage["status"] == "partial"
    assert coverage["discovered_logs"] == 3
    assert coverage["included_sessions"] == 2
    assert coverage["skipped_by_reason"] == {"unreadable_log": 1}
    assert coverage["invalid_lines"] == 1


def test_multi_audit_reports_source_change_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "synthetic original"})
    original = store.iter_lines
    changed = False

    def read_lines(sid: str):
        nonlocal changed
        yield from original(sid)
        if sid == session.id and not changed:
            changed = True
            with store.path_for(sid).open("ab") as handle:
                handle.write(b"synthetic concurrent append\n")

    monkeypatch.setattr(store, "iter_lines", read_lines)
    report = build_multi_session_audit(store, since_days=1, prices={})
    assert report["scope"]["coverage"]["status"] == "partial"
    assert report["scope"]["coverage"]["skipped_by_reason"] == {"source_changed": 1}
    assert report["scope"]["coverage"]["sources_changed"] == 1
