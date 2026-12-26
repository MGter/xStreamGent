"""会话持久化的单元测试：JSONL 写入、恢复、用量累计与损坏文件。"""

from __future__ import annotations

import json  # 检查 JSONL 文件内容
import os  # 调整会话文件修改时间
from pathlib import Path  # 临时目录类型
from typing import Any, cast  # Any=任意类型；cast=类型检查器断言

import pytest  # 测试框架
from openai.types.chat import ChatCompletionMessageParam  # 消息类型

from xsgent.agent.permissions import (
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
)
from xsgent.agent.session import (  # 被测对象
    SESSION_ID_PATTERN,
    Session,
    SessionError,
    SessionStore,
    create_child_session,
    default_sessions_dir,
    is_temp_workspace,
)
from xsgent.llm import TokenUsage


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


def test_default_sessions_dir_uses_xsgent_home(monkeypatch: Any, tmp_path: Path) -> None:
    """设置了 XSGENT_HOME 时，默认会话目录在它下面。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    assert default_sessions_dir() == tmp_path / "xsgent-home" / "sessions"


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

    summaries = store.list_sessions(include_temp=True)

    assert [summary.id for summary in summaries] == [second.id, first.id]
    assert summaries[0].message_count == 0
    assert summaries[1].message_count == 1
    assert summaries[1].cwd == str(tmp_path)


def test_list_sessions_skips_corrupt_files(tmp_path: Path) -> None:
    """损坏的会话文件被跳过，不影响其他会话的列表和最新会话查找。"""
    store = SessionStore(tmp_path)
    good = store.create(tmp_path)
    store.path_for("broken").write_text("not json\n", encoding="utf-8")

    summaries = store.list_sessions(include_temp=True)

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


def test_list_sessions_hides_temp_workspaces_by_default(tmp_path: Path) -> None:
    """默认不列出系统临时目录（/tmp）下的会话，显式 include_temp 才返回。"""
    store = SessionStore(tmp_path / "sessions")
    normal = store.create(Path.home() / "project")
    temp_session = store.create(tmp_path)

    assert [summary.id for summary in store.list_sessions()] == [normal.id]
    assert {summary.id for summary in store.list_sessions(include_temp=True)} == {
        normal.id,
        temp_session.id,
    }
    # 显式按临时目录查找最近会话时不过滤
    assert store.latest(tmp_path).id == temp_session.id
    assert is_temp_workspace(tmp_path)
    assert not is_temp_workspace(Path.home() / "project")


def _append_events(session: Session, events: list[dict[str, Any]]) -> None:
    """把测试事件手工追加到会话文件。"""
    assert session.path is not None
    with session.path.open("a", encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event) + "\n")


def test_permission_defaults_and_roundtrip(tmp_path: Path) -> None:
    """切换预设写轴事件和 preset 审计事件，重新加载后状态一致。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    assert session.permission == PermissionState()

    assert session.set_permission("read-only") is True
    assert session.set_permission("read-only") is False  # 不重复写事件
    assert session.permission == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)

    loaded = store.load(session.id)
    assert loaded.permission == session.permission
    assert session.path is not None
    events = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]
    assert [event["type"] for event in events] == [
        "meta",
        "sandbox/mode",
        "permission/preset",
    ]
    assert events[1]["mode"] == "read-only"
    assert events[2]["preset"] == "read-only"
    assert "at" in events[1] and "at" in events[2]


def test_switching_to_danger_writes_both_axes_in_order(tmp_path: Path) -> None:
    """两条轴都变化时先写轴事件，再写 preset 审计事件；重放按轴生效。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    session.set_permission("danger-full-access")
    assert session.path is not None
    events = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]
    assert [event["type"] for event in events] == [
        "meta",
        "sandbox/mode",
        "approval/policy",
        "permission/preset",
    ]
    assert store.load(session.id).permission == PermissionState(
        SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.NEVER
    )


def test_permission_events_are_projected_from_axes(tmp_path: Path) -> None:
    """preset 事件不参与投影；轴事件的重放结果可能是 custom。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    _append_events(
        session,
        [
            {"type": "sandbox/mode", "mode": "workspace-write"},
            {"type": "approval/policy", "policy": "never"},
            {"type": "permission/preset", "preset": "danger-full-access"},
        ],
    )
    loaded = store.load(session.id)
    assert loaded.permission == PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER)
    assert loaded.permission.preset_name == "custom"

    # 只有 preset 事件、没有轴事件时仍是默认状态
    store2 = SessionStore(tmp_path / "other")
    other = store2.create(tmp_path)
    _append_events(other, [{"type": "permission/preset", "preset": "danger-full-access"}])
    assert store2.load(other.id).permission == PermissionState()


@pytest.mark.parametrize(
    ("event", "message"),
    [
        ({"type": "sandbox/mode", "mode": "unknown"}, "沙箱模式不合法"),
        ({"type": "approval/policy", "policy": "always"}, "审批策略不合法"),
        ({"type": "permission/preset", "preset": "custom"}, "预设名不合法"),
    ],
)
def test_invalid_permission_events_raise(
    tmp_path: Path, event: dict[str, Any], message: str
) -> None:
    """已知权限事件取值不合法时加载报错，不静默回退到更宽权限。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    _append_events(session, [event])
    with pytest.raises(SessionError, match=message):
        store.load(session.id)


def test_set_permission_state_custom_and_unknown_preset(tmp_path: Path) -> None:
    """自定义轴状态也能写入/重放；未知预设名直接报错。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    custom = PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER)
    assert session.set_permission_state(custom) is True
    assert store.load(session.id).permission == custom

    with pytest.raises(ValueError, match="未知权限预设"):
        session.set_permission("no-such-preset")


def test_audit_event_appends_timestamp(tmp_path: Path) -> None:
    """append_audit_event 追加事件并补 at 字段，不进入消息历史。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    session.append_audit_event(
        {"type": "approval/asked", "request_id": "apr_1", "tool": "write_file"}
    )
    assert session.messages == []
    assert session.path is not None
    events = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]
    assert events[-1]["type"] == "approval/asked"
    assert events[-1]["request_id"] == "apr_1"
    assert "at" in events[-1]


def test_names_roundtrip_and_noop(tmp_path: Path) -> None:
    """名称更新写 identity 事件；重新加载后保留，重复设置不写事件。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    assert session.user_name == "user"
    assert session.agent_name == "xSgent"

    assert session.set_names(user_name="用户A") is True
    assert session.set_names(agent_name="助手B") is True
    assert session.set_names(user_name="用户A", agent_name="助手B") is False

    loaded = store.load(session.id)
    assert loaded.user_name == "用户A"
    assert loaded.agent_name == "助手B"
    assert session.path is not None
    events = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]
    assert [event["type"] for event in events] == [
        "meta",
        "identity/user",
        "identity/agent",
    ]
    assert events[1]["name"] == "用户A"
    assert events[2]["name"] == "助手B"


def test_invalid_names_raise(tmp_path: Path) -> None:
    """空名称、过长名称和控制字符都拒绝。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    for bad in ("   ", "x" * 41, "a\nb"):
        with pytest.raises(ValueError, match="不能"):
            session.set_names(user_name=bad)


def test_invalid_identity_event_raises(tmp_path: Path) -> None:
    """会话文件里的名称事件不合法时加载报错。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    _append_events(session, [{"type": "identity/user", "name": ""}])
    with pytest.raises(SessionError, match="名称不合法"):
        store.load(session.id)


def test_title_roundtrip_truncation_and_noop(tmp_path: Path) -> None:
    """标题写入 session/title 事件，过长时截断，重复设置不写事件。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    assert session.title is None
    assert session.set_title("修复空指针问题") is True
    assert session.set_title("修复空指针问题") is False
    assert store.load(session.id).title == "修复空指针问题"

    long_title = "很长的标题" * 20
    assert session.set_title(long_title) is True
    assert session.title is not None
    assert len(session.title) <= 30
    assert session.title.endswith("…")
    assert session.path is not None
    events = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]
    assert [event["type"] for event in events].count("session/title") == 2
    assert events[-1]["title"] == session.title


def test_invalid_title_event_raises(tmp_path: Path) -> None:
    """会话文件里的标题事件为空或不是字符串时加载报错。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    _append_events(session, [{"type": "session/title", "title": "   "}])
    with pytest.raises(SessionError, match="标题不合法"):
        store.load(session.id)


def test_session_updated_at_and_summary_metadata(tmp_path: Path) -> None:
    """摘要包含标题、创建/更新时间、用量和消息数。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    session.append_message(_msg("user", "hi"))
    session.record_usage(TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15))
    session.set_title("标题A")

    summaries = store.list_sessions(include_temp=True)
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.id == session.id
    assert summary.title == "标题A"
    assert summary.created_at == session.created_at
    assert summary.updated_at == session.updated_at
    assert summary.message_count == 1
    assert summary.usage == TokenUsage(10, 5, 15)
    assert session.path is not None
    assert summary.modified_at == session.path.stat().st_mtime


def _fork_history() -> list[Any]:
    return [
        {"role": "user", "content": "q1"},
        {
            "role": "assistant",
            "content": "a1",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q2"},
    ]


def test_fork_cut_keeps_tool_results() -> None:
    from xsgent.agent.session import fork_cut

    history = _fork_history()
    assert fork_cut(history, 1) == 3
    assert fork_cut(history, 3) == 4
    with pytest.raises(ValueError):
        fork_cut(history, 5)


def test_fork_session_copies_prefix_and_persists(tmp_path: Path) -> None:
    from xsgent.agent.session import fork_session

    store = SessionStore(tmp_path)
    source = store.create(tmp_path)
    source.set_names(user_name="Me", agent_name="Bot")
    source.set_title("原会话")
    for message in _fork_history():
        source.append_message(message)
    fork = fork_session(source, 4)
    assert fork.id != source.id
    assert fork.messages == _fork_history()[:4]
    loaded = store.load(fork.id)
    assert loaded.messages == _fork_history()[:4]
    assert loaded.title == "⑂ 原会话"
    assert (loaded.user_name, loaded.agent_name) == ("Me", "Bot")
    assert len(store.load(source.id).messages) == 5  # 原会话不变


def test_fork_session_drops_unanswered_tool_calls(tmp_path: Path) -> None:
    from xsgent.agent.session import fork_session

    source = SessionStore(tmp_path).create(tmp_path)
    for message in _fork_history()[:2]:  # 工具结果还没回来
        source.append_message(message)
    fork = fork_session(source, 2)
    assert fork.messages == [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
    ]


def test_discard_if_blank_only_removes_sessions_without_content(tmp_path: Path) -> None:
    """离开空会话时删除：没发过消息的删掉；有消息或别的进程已写入消息的保留。"""
    store = SessionStore(tmp_path / "sessions")
    blank = store.create(tmp_path)
    blank.set_names(user_name="me", agent_name="bot")  # 只改了名字仍算空会话
    assert blank.is_blank
    assert store.discard_if_blank(blank)
    assert not store.path_for(blank.id).exists()

    used = store.create(tmp_path)
    used.append_message({"role": "user", "content": "hi"})
    assert not store.discard_if_blank(used) and store.path_for(used.id).exists()

    # 内存里还是空的，但另一个进程已经往文件里写了消息：以磁盘为准，不删
    stale = store.create(tmp_path)
    store.load(stale.id).append_message({"role": "user", "content": "from web"})
    assert stale.is_blank and not store.discard_if_blank(stale)
    assert store.path_for(stale.id).exists()


# ---- 多端写入：写入者标记、外部改动检测与跨进程租约 ----------------------------------


def test_each_line_records_its_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """写进会话文件的每一行都带写入者（by）和写入对象令牌（w）。"""
    from xsgent.agent import session as session_module

    monkeypatch.setattr(session_module, "_writer_kind", "web")
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    session.append_message(_msg("user", "hi"))
    lines = [
        json.loads(line) for line in store.path_for(session.id).read_text("utf-8").splitlines()
    ]
    assert all(line["by"].startswith("web@") for line in lines)
    assert all(line["w"] == session.writer_token for line in lines)


def test_external_changes_are_detected_and_synced_in_place(tmp_path: Path) -> None:
    """另一处写入的消息和改名能被发现：说明谁改了什么，并原地更新内存里的会话。"""
    store = SessionStore(tmp_path)
    mine = store.create(tmp_path)
    mine.append_message(_msg("user", "我的提问"))
    assert mine.sync_external() is None  # 自己写的不算外部改动

    other = store.load(mine.id)  # 模拟另一个进程（另一个会话对象）
    other.append_message(_msg("user", "别处的提问"))
    other.append_message(_msg("assistant", "别处的回答"))
    other.set_title("别处起的名字")

    same_object = mine
    change = mine.sync_external()
    assert change is not None
    assert (change.user_messages, change.assistant_messages) == (1, 1)
    assert "改了标题" in change.other
    text = change.describe()
    assert "追加了 2 条消息（提问 1、回答 1）" in text and "改了标题" in text
    assert mine is same_object
    assert [m.get("content") for m in mine.messages] == ["我的提问", "别处的提问", "别处的回答"]
    assert mine.title == "别处起的名字"
    assert mine.sync_external() is None  # 已同步：不会重复报告

    mine.append_message(_msg("user", "接着问"))  # 同步后本地继续写，对方能看到
    assert other.sync_external() is not None
    assert other.messages[-1].get("content") == "接着问"


def test_half_written_line_waits_for_completion(tmp_path: Path) -> None:
    """别处正写到一半的行不读：等它写完整再算作改动。"""
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    path = store.path_for(session.id)
    full = json.dumps({"type": "message", "message": {"role": "user", "content": "x"}})
    with path.open("a", encoding="utf-8") as fh:
        fh.write(full[:10])
    assert session.sync_external() is None
    with path.open("a", encoding="utf-8") as fh:
        fh.write(full[10:] + "\n")
    change = session.sync_external()
    assert change is not None and change.user_messages == 1
    assert "未知来源" in change.describe()  # 没有 by 字段：旧版本或手工修改


def test_lease_blocks_second_holder_and_names_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一会话同一时间只允许一处跑回合；被拒时说明是谁、什么时候开始。"""
    from xsgent.agent import session as session_module
    from xsgent.agent.session import SessionBusyError

    monkeypatch.setattr(session_module, "_writer_kind", "web")
    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    lease = store.acquire_lease(session)
    with pytest.raises(SessionBusyError, match=r"Web（pid \d+）里运行回合"):
        store.acquire_lease(store.load(session.id))
    lease.release()
    with store.acquire_lease(session):  # 释放后可以再取
        pass


def test_lease_is_released_when_holder_process_dies(tmp_path: Path) -> None:
    """持有租约的进程退出后锁自动释放（不会留下死锁）；持有期间别的进程拿不到。"""
    import subprocess
    import sys

    store = SessionStore(tmp_path)
    session = store.create(tmp_path)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time\n"
            "from pathlib import Path\n"
            "from xsgent.agent.session import SessionStore\n"
            "store = SessionStore(Path(sys.argv[1]))\n"
            "lease = store.acquire_lease(store.load(sys.argv[2]))\n"
            "print('held', flush=True)\n"
            "time.sleep(30)\n",
            str(tmp_path),
            session.id,
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        with pytest.raises(SessionError, match="命令行"):
            store.acquire_lease(session)
    finally:
        holder.kill()
        holder.wait()
    with store.acquire_lease(session):
        pass


def test_last_run_at_tracks_only_run_events_and_survives_rename_and_cold_scan(
    tmp_path: Path,
) -> None:
    """last_run_at 仅记录实际运行事件时间，不受重命名/归档/标题用量或消息内伪时间戳干扰。"""
    from datetime import datetime

    store = SessionStore(tmp_path)
    blank = store.create(tmp_path)
    s_old = store.create(tmp_path)
    s_new = store.create(tmp_path)
    s_legacy = store.create(tmp_path)

    # 先让索引建立基线，覆盖 append_event 原地增量路径
    assert store.list_sessions(include_temp=True)

    t_old = "2026-06-01T10:00:00+00:00"
    t_new = "2026-06-01T10:05:00+00:00"
    ts_old = datetime.fromisoformat(t_old).timestamp()
    ts_new = datetime.fromisoformat(t_new).timestamp()

    store.append_event(
        s_old.id,
        {
            "type": "message",
            "message": {
                "role": "user",
                "content": '注意正文里伪造的 "at": "2099-01-01T00:00:00+00:00"} 不应被当成运行时间',
            },
            "at": t_old,
        },
    )
    store.append_event(
        s_new.id,
        {"type": "turn/started", "trigger": "user", "at": t_new},
    )
    store.append_event(
        s_legacy.id,
        {"type": "message", "message": {"role": "user", "content": "无 at 的旧消息"}},
    )

    # 重命名 s_old、写入 title 辅助用量与反馈（会让 s_old 的文件 mtime 比 s_new 更新）
    store.append_event(
        s_old.id,
        {
            "type": "usage",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "purpose": "title",
            "at": "2026-06-01T12:00:00+00:00",
        },
    )
    s_old.set_title("重命名后的旧会话")
    store.append_event(
        s_old.id,
        {"type": "feedback", "raw_index": 0, "rating": "up", "at": "2026-06-01T12:01:00+00:00"},
    )

    def _by_id() -> dict[str, Any]:
        return {item.id: item for item in store.list_sessions(include_temp=True)}

    # 1. 热索引增量路径
    warm = _by_id()
    assert warm[blank.id].last_run_at is None
    assert warm[s_old.id].last_run_at == pytest.approx(ts_old)
    assert warm[s_new.id].last_run_at == pytest.approx(ts_new)
    assert warm[s_legacy.id].last_run_at is not None

    # 2. 冷扫描路径（_scan_index_entry）
    store.invalidate_cache()
    cold = _by_id()
    assert cold[blank.id].last_run_at is None
    assert cold[s_old.id].last_run_at == pytest.approx(ts_old)
    assert cold[s_new.id].last_run_at == pytest.approx(ts_new)
    assert cold[s_legacy.id].last_run_at == pytest.approx(cold[s_legacy.id].modified_at)

    # 3. 完整 load 路径（_ReplayState.to_index_entry）
    store.invalidate_cache()
    store.load(s_old.id)
    store.load(s_new.id)
    store.load(blank.id)
    replayed = _by_id()
    assert replayed[blank.id].last_run_at is None
    assert replayed[s_old.id].last_run_at == pytest.approx(ts_old)
    assert replayed[s_new.id].last_run_at == pytest.approx(ts_new)


def test_last_run_at_edge_formats_and_warm_cold_consistency(tmp_path: Path) -> None:
    """含额外尾键/Windows 转义反斜杠/当前时间戳时，热索引、冷扫描与 load 口径完全一致。"""
    from datetime import datetime

    store = SessionStore(tmp_path)
    s_extra = store.create(tmp_path)
    s_bs = store.create(tmp_path)
    s_now = store.create(tmp_path)

    t_old = "2026-06-01T10:00:00+00:00"
    ts_old = datetime.fromisoformat(t_old).timestamp()
    t_now = datetime.now().astimezone().isoformat(timespec="seconds")
    ts_now = datetime.fromisoformat(t_now).timestamp()

    # 先建立热索引
    assert store.list_sessions(include_temp=True)

    # 1. 带额外尾键与 null turn_id 的 message 行，冷扫描应回退解析出真实 at
    _append_events(
        s_extra,
        [
            {
                "type": "message",
                "message": {"role": "user", "content": "hi"},
                "at": t_old,
                "turn_id": None,
                "extra": "tail",
            }
        ],
    )
    # 2. Windows 域主机名转义反斜杠
    _append_events(
        s_bs,
        [
            {
                "type": "message",
                "message": {"role": "user", "content": "win"},
                "at": t_old,
                "by": r"web@CORP\host:42",
            }
        ],
    )
    # 3. 当前时间戳（与文件 mtime 差值 < 2s）：热索引与冷扫描必须完全一致
    store.append_event(
        s_now.id,
        {
            "type": "message",
            "message": {"role": "user", "content": "now"},
            "at": t_now,
        },
    )

    warm = {item.id: item for item in store.list_sessions(include_temp=True)}
    assert warm[s_now.id].last_run_at == pytest.approx(ts_now)
    assert warm[s_extra.id].last_run_at == pytest.approx(ts_old)
    assert warm[s_bs.id].last_run_at == pytest.approx(ts_old)

    store.invalidate_cache()
    cold = {item.id: item for item in store.list_sessions(include_temp=True)}
    assert cold[s_now.id].last_run_at == pytest.approx(ts_now)
    assert cold[s_extra.id].last_run_at == pytest.approx(ts_old)
    assert cold[s_bs.id].last_run_at == pytest.approx(ts_old)

    # 4. invalidate_cache 后先 load() 再 list_sessions()，磁盘缓存不应覆盖内存新条目
    store.invalidate_cache()
    store.load(s_extra.id)
    after_load = {item.id: item for item in store.list_sessions(include_temp=True)}
    assert after_load[s_extra.id].last_run_at == pytest.approx(ts_old)


def test_set_permission_propagates_to_descendants_and_respects_sandbox_cap(
    tmp_path: Path,
) -> None:
    """主会话切换权限时沿 parent_id 传播给后代，钳制只读分支，不影响兄弟/祖先且防环。"""
    store = SessionStore(tmp_path / "sessions")
    root = store.create(tmp_path)
    normal = create_child_session(root, label="normal")
    grandchild = create_child_session(normal, label="grandchild")
    ro_child = create_child_session(root, label="ro-verifier", sandbox_cap=SandboxMode.READ_ONLY)
    ro_grandchild = create_child_session(ro_child, label="ro-sub")

    for child in (normal, grandchild, ro_child, ro_grandchild):
        root.subagent_sessions[child.id] = child

    # 切到 danger-full-access：普通子/孙跟随，只读分支与它的子分支留在 read-only + ask
    assert root.set_permission("danger-full-access") is True
    assert normal.permission == PermissionState.from_preset("danger-full-access")
    assert grandchild.permission == PermissionState.from_preset("danger-full-access")
    assert ro_child.permission == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)
    assert ro_grandchild.permission == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)

    # 再次直接调用 propagate 返回钳制列表且不重复更新
    updated, clamped = root.propagate_permission_to_children()
    assert updated == []
    assert [s.id for s in clamped] == [ro_child.id]

    # 在子会话上切换权限不影响父会话和兄弟分支
    assert normal.set_permission("read-only") is True
    assert root.permission == PermissionState.from_preset("danger-full-access")
    assert normal.permission == PermissionState.from_preset("read-only")
    assert grandchild.permission == PermissionState.from_preset("read-only")

    # 主会话收紧回 read-only：普通子/孙也随之收紧
    assert root.set_permission("read-only") is True
    assert normal.permission == PermissionState.from_preset("read-only")
    assert grandchild.permission == PermissionState.from_preset("read-only")
    assert ro_child.permission == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)

    # 人工构造 parent_id 环，确保不会死循环
    cycle_a = Session(
        id="20261226-000001-aaaaaa",
        created_at="2026-12-26T00:00:01+08:00",
        cwd=str(tmp_path),
        parent_id=root.id,
        root_id=root.id,
        depth=1,
        label="cycle-a",
    )
    cycle_b = Session(
        id="20261226-000002-bbbbbb",
        created_at="2026-12-26T00:00:02+08:00",
        cwd=str(tmp_path),
        parent_id=cycle_a.id,
        root_id=root.id,
        depth=2,
        label="cycle-b",
    )
    cycle_a.parent_id = cycle_b.id
    root.subagent_sessions[cycle_a.id] = cycle_a
    root.subagent_sessions[cycle_b.id] = cycle_b
    cycle_a.subagent_sessions = root.subagent_sessions
    cycle_b.subagent_sessions = root.subagent_sessions
    assert root.set_permission("workspace-write") is True
    assert normal.permission == PermissionState.from_preset("workspace-write")
    # cycle_a <-> cycle_b 与 root 断开，不会被误改，且不会死循环
    assert cycle_a.permission == PermissionState.from_preset("workspace-write")
    assert cycle_a.set_permission("read-only") is True
    assert cycle_b.permission == PermissionState.from_preset("read-only")
    assert root.permission == PermissionState.from_preset("workspace-write")


def test_create_child_session_with_read_only_cap_avoids_danger_events(tmp_path: Path) -> None:
    """父级为 danger-full-access 时创建只读子会话，JSONL 不应出现 danger-full-access/never。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent.set_permission("danger-full-access")
    child = create_child_session(parent, label="verify-1", sandbox_cap=SandboxMode.READ_ONLY)
    assert child.sandbox_cap is SandboxMode.READ_ONLY
    assert child.permission == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)
    assert child.path is not None
    events = [json.loads(line) for line in child.path.read_text(encoding="utf-8").splitlines()]
    sandbox_modes = [e["mode"] for e in events if e.get("type") == "sandbox/mode"]
    approval_policies = [e["policy"] for e in events if e.get("type") == "approval/policy"]
    assert sandbox_modes == ["read-only"]
    assert approval_policies == []
