"""会话持久化的单元测试：JSONL 写入、恢复、用量累计与损坏文件。"""

from __future__ import annotations

import json  # 检查 JSONL 文件内容
import os  # 调整会话文件修改时间
from pathlib import Path  # 临时目录类型
from typing import Any, cast  # Any=任意类型；cast=类型检查器断言

import pytest  # 测试框架
from openai.types.chat import ChatCompletionMessageParam  # 消息类型

from gent.agent.session import (  # 被测对象
    SESSION_ID_PATTERN,
    Session,
    SessionError,
    SessionStore,
    default_sessions_dir,
)
from gent.llm import TokenUsage


def _msg(role: str, content: str | None = None, **extra: Any) -> ChatCompletionMessageParam:
    """造一条消息字典（测试里用 cast 满足类型检查器）。"""
    data: dict[str, Any] = {"role": role, "content": content}
    data.update(extra)
    return cast(ChatCompletionMessageParam, data)


def test_create_and_roundtrip(tmp_path: Path) -> None:
    """创建会话、追加消息和用量、重新加载后内容完全一致。"""
    store = SessionStore(tmp_path)  # 用临时目录当会话目录
    session = store.create(tmp_path)

    assert SESSION_ID_PATTERN.fullmatch(session.id)
    assert session.path is not None and session.path.is_file()

    # 第一行是 meta 事件
    first = json.loads(session.path.read_text(encoding="utf-8").splitlines()[0])
    assert first["type"] == "meta"
    assert first["id"] == session.id
    assert first["cwd"] == str(tmp_path)

    # 追加几条消息（包含带 tool_calls 的 assistant 消息）
    user = _msg("user", "你好")
    assistant = _msg(
        "assistant",
        None,
        tool_calls=[
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
            }
        ],
    )
    tool = _msg("tool", "文件内容", tool_call_id="c1")
    final = _msg("assistant", "读完了")
    for message in (user, assistant, tool, final):
        session.append_message(message)

    # 累计两次用量
    session.record_usage(TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15))
    session.record_usage(TokenUsage(prompt_tokens=20, completion_tokens=8, total_tokens=28))

    loaded = store.load(session.id)  # 重新从文件恢复
    assert loaded.id == session.id
    assert loaded.created_at == session.created_at
    assert loaded.cwd == session.cwd
    assert loaded.messages == [user, assistant, tool, final]
    assert loaded.usage == TokenUsage(prompt_tokens=30, completion_tokens=13, total_tokens=43)
    assert loaded.path == session.path
    assert loaded.store is store


def test_new_sessions_have_unique_files(tmp_path: Path) -> None:
    """连续创建的新会话 id 不同，文件互不覆盖。"""
    store = SessionStore(tmp_path)
    first = store.create(tmp_path)
    second = store.create(tmp_path)

    assert first.id != second.id
    assert first.path is not None and second.path is not None
    assert first.path != second.path
    assert first.path.exists() and second.path.exists()


def test_missing_session_raises(tmp_path: Path) -> None:
    """加载不存在的会话 id 抛出 SessionError。"""
    store = SessionStore(tmp_path)
    with pytest.raises(SessionError, match="会话不存在"):
        store.load("does-not-exist")


def test_invalid_session_id_raises(tmp_path: Path) -> None:
    """带路径分隔符或 .. 的 id 必须拒绝，防止路径穿越。"""
    store = SessionStore(tmp_path)
    for bad in ("../evil", "a/b", "a\\b", "has space", ""):
        with pytest.raises(SessionError, match="不合法"):
            store.path_for(bad)


def test_corrupted_json_line_raises(tmp_path: Path) -> None:
    """文件里有非法 JSON 行时报错并指出行号。"""
    store = SessionStore(tmp_path)
    path = store.path_for("badjson")
    path.write_text("not json\n", encoding="utf-8")

    with pytest.raises(SessionError, match="第 1 行"):
        store.load("badjson")


def test_missing_meta_raises(tmp_path: Path) -> None:
    """只有消息事件、没有 meta 行的文件视为损坏。"""
    store = SessionStore(tmp_path)
    path = store.path_for("nometa")
    path.write_text(
        json.dumps({"type": "message", "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(SessionError, match="meta"):
        store.load("nometa")


def test_unknown_events_are_ignored(tmp_path: Path) -> None:
    """未来版本写入的未知事件应被忽略，不影响已有数据的恢复。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    session.append_message(_msg("user", "hi"))
    assert session.path is not None
    # 手动追加一条未来才认识的事件
    with session.path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "future-event", "data": 1}) + "\n")

    loaded = store.load(session.id)
    assert loaded.messages == [_msg("user", "hi")]


def test_in_memory_session_without_store() -> None:
    """没有 store 的 Session 只在内存里工作，不写文件。"""
    session = Session(id="test", created_at="2026-12-20T00:00:00+08:00", cwd="/tmp")
    session.append_message(_msg("user", "hi"))
    session.record_usage(TokenUsage(1, 2, 3))

    assert len(session.messages) == 1
    assert session.usage == TokenUsage(1, 2, 3)
    assert session.path is None


def test_default_sessions_dir_uses_xdg(monkeypatch: Any, tmp_path: Path) -> None:
    """设置了 XDG_DATA_HOME 时，默认会话目录在它下面。"""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert default_sessions_dir() == tmp_path / "xdg" / "gent" / "sessions"


def test_list_sessions_sorted_by_modified_time(tmp_path: Path) -> None:
    """会话列表按文件修改时间倒序，并带消息数和创建时 cwd。"""
    store = SessionStore(tmp_path)
    first = store.create(tmp_path)
    first.append_message(_msg("user", "hi"))
    second = store.create(tmp_path)
    assert first.path is not None and second.path is not None
    # 显式设置时间，避免文件系统时间戳粒度影响排序
    os.utime(first.path, (1_000_000, 1_000_000))
    os.utime(second.path, (2_000_000, 2_000_000))

    summaries = store.list_sessions()

    assert [summary.id for summary in summaries] == [second.id, first.id]
    assert summaries[0].message_count == 0
    assert summaries[1].message_count == 1
    assert summaries[1].cwd == str(tmp_path)


def test_list_sessions_skips_corrupt_files(tmp_path: Path) -> None:
    """损坏的会话文件被跳过，不影响其他会话的列表和最新会话查找。"""
    store = SessionStore(tmp_path)
    good = store.create(tmp_path)
    store.path_for("broken").write_text("not json\n", encoding="utf-8")

    summaries = store.list_sessions()

    assert [summary.id for summary in summaries] == [good.id]
    assert store.latest(tmp_path).id == good.id


def test_latest_filters_by_cwd(tmp_path: Path) -> None:
    """latest(cwd) 只考虑创建时工作目录相同的会话。"""
    store = SessionStore(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    here = store.create(tmp_path)
    there = store.create(other)
    assert here.path is not None and there.path is not None
    os.utime(here.path, (2_000_000, 2_000_000))
    os.utime(there.path, (1_000_000, 1_000_000))

    assert store.latest(tmp_path).id == here.id
    assert store.latest(other).id == there.id

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(SessionError, match="没有可恢复的会话"):
        store.latest(empty)


def test_list_sessions_without_directory(tmp_path: Path) -> None:
    """会话目录还不存在时返回空列表。"""
    store = SessionStore(tmp_path / "missing")
    assert store.list_sessions() == []
