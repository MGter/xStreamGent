"""设计 0030 A5（P0-2）：文件状态记录、版本核验与提示投影。"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from xsgent.agent.approval import ApprovalService
from xsgent.agent.context import estimate_tokens
from xsgent.agent.file_state_view import (
    HINT_HEADER,
    FileHintProjector,
    FileStateEntry,
    hint_signature,
    project_file_hints,
)
from xsgent.agent.loop import Agent
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import FileStateTracker, ToolError, ToolRegistry, build_default_registry
from xsgent.config import RuntimePolicy
from xsgent.llm import LLM, AssistantTurn, StreamEvent, ToolCall, TurnComplete


def _registry(root: Path) -> ToolRegistry:
    return build_default_registry(root)


def test_same_timestamp_different_content_is_rejected(tmp_path: Path) -> None:
    """相同时间戳但内容已变化（可疑同戳篡改）用摘要核验拒绝写入。"""
    target = tmp_path / "a.txt"
    target.write_text("aaaa", encoding="utf-8")
    tracker = FileStateTracker()
    tracker.record(target, root=tmp_path)
    before = target.stat()
    target.write_text("bbbb", encoding="utf-8")
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(ToolError, match="同一时间戳但内容已变化"):
        tracker.check_writable(target, "a.txt", root=tmp_path)
    # 重新读取后恢复可写
    tracker.record(target, root=tmp_path)
    tracker.check_writable(target, "a.txt", root=tmp_path)


def test_another_writer_and_cross_tree_evidence(tmp_path: Path) -> None:
    """另一写者修改版本后过期拒写；跨工作树证据不能授予已读权限。"""
    ws1 = tmp_path / "wt1"
    ws2 = tmp_path / "wt2"
    ws1.mkdir()
    ws2.mkdir()
    a1 = ws1 / "a.txt"
    a2 = ws2 / "a.txt"
    a1.write_text("one\n", encoding="utf-8")
    a2.write_text("one\n", encoding="utf-8")
    tracker = FileStateTracker()
    tracker.record(a1, root=ws1)
    tracker.check_writable(a1, "a.txt", root=ws1)
    with pytest.raises(ToolError, match="还没有读过"):
        tracker.check_writable(a2, "a.txt", root=ws2)
    # 另一写者修改（mtime/size 变化）
    a1.write_text("one changed\n", encoding="utf-8")
    with pytest.raises(ToolError, match="上次读取后被修改过"):
        tracker.check_writable(a1, "a.txt", root=ws1)


async def test_softlink_escape_is_blocked(tmp_path: Path) -> None:
    """软链接指向工作区外时写入 fence 拒绝（读/写都不授予已读）。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret\n", encoding="utf-8")
    link = ws / "link.txt"
    link.symlink_to(outside)
    registry = _registry(ws)
    with pytest.raises(ToolError):
        await registry.execute("read_file", json.dumps({"path": "link.txt"}))
    tracker = registry.files
    assert tracker is not None
    assert tracker.snapshot(root=ws) == []
    # 软链接被替换后，原有记录不再匹配新的规范路径
    real = ws / "real.txt"
    real.write_text("ok\n", encoding="utf-8")
    tracker.record(real, root=ws)
    real.unlink()
    real.symlink_to(outside)
    with pytest.raises(ToolError, match=r"还没有读过|工作区之外"):
        tracker.check_writable(real, "real.txt", root=ws)


async def test_partial_read_tracks_only_returned_range(tmp_path: Path) -> None:
    """仅记录实际返回的正文范围；截断/部分读取不算整文件已读。"""
    path = tmp_path / "big.txt"
    path.write_text("\n".join(f"line-{i}" for i in range(1, 21)) + "\n", encoding="utf-8")
    registry = _registry(tmp_path)
    result = await registry.execute(
        "read_file", json.dumps({"path": "big.txt", "offset": 1, "limit": 2})
    )
    assert "line-1" in result and "line-3" not in result
    tracker = registry.files
    assert tracker is not None
    entries = tracker.snapshot(root=tmp_path)
    assert len(entries) == 1
    entry = entries[0]
    assert entry.partial is True
    assert entry.ranges == ((1, 2),)
    assert entry.state == "partial"
    # 部分读取仍满足原有写前契约（版本一致），但提示会标出未读范围
    tracker.check_writable(path, "big.txt", root=tmp_path)


async def test_read_during_change_marks_stale(tmp_path: Path, monkeypatch: Any) -> None:
    """读取前后版本不一致标过期，之后写入被拒绝。"""
    path = tmp_path / "a.txt"
    path.write_text("content\n", encoding="utf-8")
    tracker = FileStateTracker()
    sequence = iter([(1, 10), (2, 20)])

    def fake_stamp(_path: Path) -> tuple[int, int]:
        return next(sequence, (2, 20))

    monkeypatch.setattr(FileStateTracker, "_stamp", staticmethod(fake_stamp))
    tracker.record(path, root=tmp_path, stale=True, source="read_file")
    # 即使磁盘戳与记录一致，读取期间已变化也标 stale
    monkeypatch.undo()
    entries = tracker.snapshot(root=tmp_path)
    assert entries[0].state == "stale" and entries[0].stale is True
    with pytest.raises(ToolError, match="上次读取后被修改过"):
        tracker.check_writable(path, "a.txt", root=tmp_path)
    # 重新读取（可信记录）恢复
    tracker.record(path, root=tmp_path)
    tracker.check_writable(path, "a.txt", root=tmp_path)


def test_revalidate_and_compaction_rebuild_projection() -> None:
    """恢复/压缩后重验版本并从可信记录重建提示；状态不变不重复发送。"""
    entries1 = [
        FileStateEntry(path="a.py", state="edited", edited_seq=2, version=2),
        FileStateEntry(path="b.py", state="stale", stale=True, version=1),
        FileStateEntry(path="c.py", state="clean", version=1),
    ]
    projector = FileHintProjector()
    assert projector.render(entries1, edit_intent=False) == ""
    text = projector.render(entries1, edit_intent=True)
    assert HINT_HEADER in text and "a.py" in text and "b.py" in text and "c.py" not in text
    assert projector.render(entries1, edit_intent=True) == ""
    # 状态变化后再发
    entries2 = [FileStateEntry(path="a.py", state="edited", edited_seq=2, version=3)]
    text2 = projector.render(entries2, edit_intent=True)
    assert "a.py" in text2
    # 压缩后 reset：同一状态也重新从可信记录投影
    projector.reset()
    assert "a.py" in projector.render(entries2, edit_intent=True)
    assert hint_signature(entries1) != hint_signature(entries2)


def test_projection_limits_order_and_token_budget() -> None:
    """按最近编辑/目标/过期排序，最多 8 项且估算不超过 256 Token。"""
    entries = [
        FileStateEntry(path=f"stale-{i}.py", state="stale", stale=True, version=1) for i in range(5)
    ]
    entries += [
        FileStateEntry(path=f"edited-{i}.py", state="edited", edited_seq=i + 1, version=2)
        for i in range(4)
    ]
    entries.append(FileStateEntry(path="target.py", state="clean", version=1))
    entries.append(
        FileStateEntry(path="partial.py", state="partial", partial=True, ranges=((1, 3),))
    )
    text = project_file_hints(entries, target_paths=["target.py"])
    lines = text.splitlines()
    item_lines = [line for line in lines if line.startswith("- ")]
    assert len(item_lines) <= 8
    assert "edited-3.py" in lines[1]  # 最近编辑优先
    assert "…另有" in text
    assert estimate_tokens(text) <= 256
    assert "target.py" in "\n".join(item_lines)
    # 目标文件（无编辑）在过期状态之前
    assert text.index("target.py") < text.index("stale-")


class _HintLLM:
    model_name = "test-model"

    def __init__(self) -> None:
        self.step = 0

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.step += 1
        if self.step == 1:
            args = json.dumps({"path": "new.txt", "content": "hello\n"})
            yield TurnComplete(AssistantTurn("", [ToolCall("w1", "write_file", args)]))
            return
        yield TurnComplete(AssistantTurn("完成"))


@pytest.mark.parametrize("mode", ["observe", "enforce"])
async def test_agent_file_hints_and_tool_metadata(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    """编辑意图+状态改变时投影提示；observe 只遥测不注入；tool/executed 带读/写元数据。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = Agent(
        llm=cast(LLM, _HintLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        policy=RuntimePolicy(file_hint_mode=mode),
    )
    try:
        assert await agent.run(session, "写文件") == "完成"
    finally:
        await agent.aclose()
    events = store.read_events(session.id)
    hints = [e for e in events if e["type"] == "harness/file_hint"]
    assert hints and hints[-1]["mode"] == mode
    assert hints[-1]["tokens_est"] <= 256
    if mode == "enforce":
        assert hints[-1]["emitted"] is True
        messages = cast(list[dict[str, Any]], session.messages)
        assert any(
            m.get("role") == "user"
            and isinstance(m.get("content"), str)
            and "[文件状态提示]" in str(m.get("content"))
            for m in messages
        )
    else:
        assert hints[-1]["emitted"] is False
        messages = cast(list[dict[str, Any]], session.messages)
        assert not any(
            isinstance(m.get("content"), str)
            and "[文件状态提示]" in str(m.get("content"))
            for m in messages
        )
    writes = [e for e in events if e["type"] == "tool/executed" and e["tool"] == "write_file"]
    assert writes and writes[0]["precondition"] in ("new_file", "read_verified")
    assert "version_after" in writes[0] and writes[0]["version_after"]


async def test_read_tool_executed_has_range_and_continuation_metadata(tmp_path: Path) -> None:
    """read_file 的 tool/executed 记录范围、送达量、截断与续读提示。"""
    (tmp_path / "f.txt").write_text("\n".join(f"row {i}" for i in range(10)), encoding="utf-8")
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    class _ReadLLM:
        model_name = "test-model"
        step = 0

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            self.step += 1
            if self.step == 1:
                yield TurnComplete(
                    AssistantTurn(
                        "",
                        [
                            ToolCall(
                                "r1",
                                "read_file",
                                json.dumps({"path": "f.txt", "offset": 1, "limit": 3}),
                            )
                        ],
                    )
                )
                return
            yield TurnComplete(AssistantTurn("完成"))

    agent = Agent(
        llm=cast(LLM, _ReadLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
    )
    try:
        await agent.run(session, "读文件")
    finally:
        await agent.aclose()
    row = next(
        e
        for e in store.read_events(session.id)
        if e["type"] == "tool/executed" and e["tool"] == "read_file"
    )
    assert row["range_start"] == 1 and row["range_end"] == 3
    assert row["truncated"] is True
    assert row["continuation_ref"] == "offset=4"
    assert row["read_kind"] == "range"
    assert row["delivered_chars"] > 0 and row["sent_tokens_est"] > 0
    assert row["file_version"]
