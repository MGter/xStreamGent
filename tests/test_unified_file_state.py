"""第一优先级测试：统一文件状态单表、零冗余 SHA-256 与分页读取内容缓存。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent import tools
from xsgent.agent.kernel import WorkspaceState
from xsgent.agent.tools import FileStateTracker, ReadFileArgs, ToolContext, ToolError


def _ctx(root: Path, tracker: FileStateTracker) -> ToolContext:
    return ToolContext(root=root, confine=True, files=tracker, read_budget_mode="off")


async def test_paginated_reads_reuse_cached_content_with_zero_extra_disk_or_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """分页连续读取未变更文件：仅首轮读盘一次，后续页零读盘、零 _digest_for 重算。"""
    path = tmp_path / "large.py"
    path.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 41)) + "\n", encoding="utf-8")
    time.sleep(0.025)  # 离开粗粒度时钟同 tick 窗口，模拟常规已落盘文件

    tracker = FileStateTracker()
    read_calls = 0
    hash_calls = 0
    orig_open = os.open
    orig_digest_for = FileStateTracker._digest_for

    def counting_open(file: Any, *args: Any, **kwargs: Any) -> int:
        nonlocal read_calls
        if Path(os.fsdecode(file)).resolve() == path.resolve():
            read_calls += 1
        return orig_open(file, *args, **kwargs)

    def counting_digest(p: Path) -> str | None:
        nonlocal hash_calls
        if p.resolve() == path.resolve():
            hash_calls += 1
        return orig_digest_for(p)

    monkeypatch.setattr(os, "open", counting_open)
    monkeypatch.setattr(FileStateTracker, "_digest_for", staticmethod(counting_digest))

    ctx = _ctx(tmp_path, tracker)
    p1 = await tools._read_file(ReadFileArgs(path="large.py", offset=1, limit=10), ctx)
    p2 = await tools._read_file(ReadFileArgs(path="large.py", offset=11, limit=10), ctx)
    p3 = await tools._read_file(ReadFileArgs(path="large.py", offset=21, limit=10), ctx)

    assert "line_1 = 1" in p1 and "line_10 = 10" in p1
    assert "line_11 = 11" in p2 and "line_20 = 20" in p2
    assert "line_21 = 21" in p3 and "line_30 = 30" in p3
    assert read_calls == (3 if os.name == "nt" else 1)
    assert hash_calls == 0

    rec = tracker.lookup(path, root=tmp_path)
    assert rec is not None
    assert rec.ranges == [(1, 10), (11, 20), (21, 30)]
    assert rec.digest is not None

    # 多轮 snapshot() 在文件未变更时零 SHA-256 重算
    for _ in range(5):
        entries = tracker.snapshot(root=tmp_path)
        assert len(entries) == 1 and entries[0].state == "partial"
    assert hash_calls == (5 if os.name == "nt" else 0)


async def test_workspace_state_and_tracker_share_single_file_record(tmp_path: Path) -> None:
    """WorkspaceState 与 FileStateTracker 共享同一份 FileRecord，写失效与上下文驱逐联动。"""
    path = tmp_path / "mod.py"
    path.write_text("x = 1\ny = 2\n", encoding="utf-8")

    tracker = FileStateTracker()
    ws = WorkspaceState(root=tmp_path, tracker=tracker)
    ctx = _ctx(tmp_path, tracker)

    await tools._read_file(ReadFileArgs(path="mod.py", offset=1, limit=2), ctx)
    req, stamp = ws.resolve_read_call("read_file", json.dumps({"path": "mod.py"})) or (None, None)
    assert req is not None and stamp is not None
    ws.record_read_cache(req, stamp, "call_1", range_end=2, total_lines=2)

    rec = tracker.lookup(path, root=tmp_path)
    assert rec is not None
    assert rec.context_reads == {("", 1, req.limit): ("call_1", 2, 2)}
    assert (rec.cached_text is not None) == (os.name != "nt")

    # 上下文驱逐只清 context_reads，保留磁盘记录与已读范围
    ws.evict_call_ids(["call_1"])
    assert rec.context_reads == {}
    assert rec.ranges == [(1, 2)]

    # 重新登记后，若通过 tracker 标记文件被编辑，WorkspaceState 读缓存与分页内容同步失效
    ws.record_read_cache(req, stamp, "call_2", range_end=2, total_lines=2)
    tracker.record(path, root=tmp_path, edited=True, source="edit_file")
    vis = ws.inspect_read_visibility(req, stamp, is_in_context=lambda _cid: True)
    assert vis.disk_valid is False and vis.can_short_circuit is False
    updated = tracker.lookup(path, root=tmp_path)
    assert updated is not None and updated.cached_text is None


async def test_paginated_cache_detects_same_mtime_same_size_overwrite(tmp_path: Path) -> None:
    """即使外部修改伪造了相同 mtime_ns 与字节数，ctime 变化仍会击穿缓存并拒绝拼接。"""
    path = tmp_path / "same_stamp.txt"
    path.write_text("\n".join(f"aaa-{i:02d}" for i in range(20)) + "\n", encoding="utf-8")
    tracker = FileStateTracker()
    ctx = _ctx(tmp_path, tracker)

    await tools._read_file(ReadFileArgs(path="same_stamp.txt", offset=1, limit=5), ctx)
    st = path.stat()
    path.write_text("\n".join(f"BBB-{i:02d}" for i in range(20)) + "\n", encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))

    with pytest.raises(ToolError, match="分页之间发生变化"):
        await tools._read_file(ReadFileArgs(path="same_stamp.txt", offset=6, limit=5), ctx)


async def test_content_cache_enforces_lru_limit_without_losing_metadata(tmp_path: Path) -> None:
    """分页内容缓存超过上限时按 LRU 淘汰正文，保留文件版本与已读元数据。"""
    tracker = FileStateTracker()
    ctx = _ctx(tmp_path, tracker)
    total_files = FileStateTracker._MAX_CACHED_CONTENT_FILES + 4

    for i in range(total_files):
        f = tmp_path / f"f{i}.txt"
        f.write_text(f"content-{i}\n", encoding="utf-8")
        await tools._read_file(ReadFileArgs(path=f.name), ctx)

    cached_count = sum(1 for r in tracker._records.values() if r.cached_text is not None)
    assert cached_count == (0 if os.name == "nt" else FileStateTracker._MAX_CACHED_CONTENT_FILES)
    oldest = tracker.lookup(tmp_path / "f0.txt", root=tmp_path)
    assert oldest is not None
    assert oldest.cached_text is None
    assert oldest.digest is not None
    assert oldest.ranges == [(1, 1)]


async def test_context_dedup_never_reuses_same_mtime_changed_content(tmp_path: Path) -> None:
    path = tmp_path / "mod.py"
    path.write_text("aaaa\n", encoding="utf-8")
    tracker = FileStateTracker()
    ws = WorkspaceState(root=tmp_path, tracker=tracker)
    await tools._read_file(ReadFileArgs(path=path.name), _ctx(tmp_path, tracker))
    resolved = ws.resolve_read_call("read_file", json.dumps({"path": path.name}))
    assert resolved is not None
    req, stamp = resolved
    ws.record_read_cache(req, stamp, "read", range_end=1, total_lines=1)
    assert ws.inspect_read_visibility(req, stamp, is_in_context=lambda _: True).can_short_circuit
    st = path.stat()
    path.write_text("bbbb\n", encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    changed = ws.resolve_read_call("read_file", json.dumps({"path": path.name}))
    assert changed is not None
    assert not ws.inspect_read_visibility(*changed, is_in_context=lambda _: True).can_short_circuit


async def test_version_change_after_read_does_not_attach_old_content_to_new_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "mod.py"
    path.write_text("old\n", encoding="utf-8")
    tracker = FileStateTracker()
    original_record = tracker.record

    def changed_record(*args, **kwargs):
        path.write_text("new version\n", encoding="utf-8")
        return original_record(*args, **kwargs)

    monkeypatch.setattr(tracker, "record", changed_record)
    await tools._read_file(ReadFileArgs(path=path.name), _ctx(tmp_path, tracker))
    rec = tracker.lookup(path, root=tmp_path)
    assert rec is not None and rec.stale
    assert rec.cached_text is None
    with pytest.raises(ToolError):
        tracker.check_writable(path, path.name, root=tmp_path)

def test_context_metadata_alone_cannot_create_file_record(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_text("secret\n", encoding="utf-8")
    ws = WorkspaceState(root=tmp_path)
    resolved = ws.resolve_read_call("read_file", json.dumps({"path": path.name}))
    assert resolved is not None
    req, stamp = resolved
    ws.record_read_cache(req, stamp, "unverified", range_end=1, total_lines=1)
    assert ws.tracker.lookup(path, root=tmp_path) is None
    assert not ws.inspect_read_visibility(
        req, stamp, is_in_context=lambda _: True
    ).can_short_circuit
