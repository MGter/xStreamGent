from pathlib import Path

import pytest

from xsgent.agent.session import SessionBusyError, SessionError, SessionStore
from xsgent.agent.storage.manifest import write_file_durable


def test_storage_durable_write_is_byte_exact(tmp_path: Path) -> None:
    # Binary payload deliberately includes LF, CRLF and DOS EOF bytes; must
    # not be translated by the Windows CRT before manifest/hash verification.
    data = bytes(range(256)) * 5
    target = tmp_path / "segment.bin"
    write_file_durable(target, data)
    assert target.read_bytes() == data


def test_session_jsonl_append_is_byte_exact(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "line 1\nline 2"})
    raw = store.path_for(session.id).read_bytes()
    assert b"\r\n" not in raw
    assert raw.endswith(b"\n")
    assert store.load(session.id).messages[-1].get("content") == "line 1\nline 2"


@pytest.mark.parametrize("archived", [False, True])
def test_confirmed_deletion_blocks_stale_writers(tmp_path: Path, archived: bool) -> None:
    root = tmp_path / "project"
    root.mkdir()
    keep = root / "keep.txt"
    keep.write_text("keep")
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    session.set_title("delete me")
    session.set_archived(archived)
    stale_store = SessionStore(store.directory)
    stale = stale_store.load(session.id)
    store.delete_session(session.id)
    assert not store.exists(session.id)
    assert session.id not in store.list_ids()
    assert not store.path_for(session.id).exists()
    assert (store.directory / f"{session.id}.deleted").read_bytes() == b""
    with pytest.raises(SessionError):
        stale.set_title("must not revive")
    with pytest.raises(SessionError):
        stale_store.acquire_lease(stale)
    assert stale_store.create(root, session_id=session.id).id != session.id
    assert keep.read_text() == "keep"
    store.delete_session(session.id)


def test_refuses_active_and_linked_sessions(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    with store.acquire_lease(session), pytest.raises(SessionBusyError):
        store.delete_session(session.id)
    child = store.create(tmp_path, parent_id=session.id, depth=1)
    for candidate in (session, child):
        with pytest.raises(SessionError, match="分支"):
            store.delete_session(candidate.id)
        assert store.exists(candidate.id)


def test_deletes_sealed_archive_but_keeps_tool_outputs(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", compression="gzip", seal_bytes=1024)
    session = store.create(tmp_path)
    session.set_title("archived history")
    session.set_archived(True)
    assert store.seal_if_needed(session.id, force=True).status == "sealed"
    archive = store.directory / session.id / "archive"
    tools = store.directory / session.id / "tool-outputs"
    tools.mkdir(parents=True)
    (tools / "out-1.txt").write_text("preserve")
    assert archive.is_dir()
    store.delete_session(session.id)
    assert not archive.exists()
    assert (tools / "out-1.txt").read_text() == "preserve"


def test_refuses_parent_with_archive_only_child(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", compression="gzip", seal_bytes=1024)
    parent = store.create(tmp_path)
    child = store.create(tmp_path, parent_id=parent.id, depth=1)
    assert store.seal_if_needed(child.id, force=True).status == "sealed"
    store.path_for(child.id).unlink()
    assert store.exists(child.id)
    with pytest.raises(SessionError, match="分支"):
        store.delete_session(parent.id)
    assert store.exists(parent.id)


def test_partial_cleanup_stays_deleted_and_can_retry(tmp_path: Path, monkeypatch) -> None:
    from xsgent.agent.storage import log

    store = SessionStore(tmp_path / "sessions", compression="gzip", seal_bytes=1024)
    session = store.create(tmp_path)
    session.set_title("history")
    assert store.seal_if_needed(session.id, force=True).status == "sealed"
    archive = store.directory / session.id / "archive"

    def fail(*_args, **_kwargs):
        raise OSError("test failure")

    with monkeypatch.context() as patch:
        patch.setattr(log.shutil, "rmtree", fail)
        with pytest.raises(SessionError, match="物理清理未完成"):
            store.delete_session(session.id)
    assert store.is_deleted(session.id)
    assert archive.exists()
    with pytest.raises(SessionError):
        store.load(session.id)
    store.delete_session(session.id)
    assert not archive.exists()
