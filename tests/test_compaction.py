"""上下文压缩的单元测试：规划保留尾部、摘要调用、检查点落盘与自动触发。"""

from __future__ import annotations

import asyncio
import copy  # 记录请求快照
import json  # 构造/检查会话事件
from collections.abc import AsyncIterator  # 假 LLM 返回类型
from pathlib import Path  # 临时目录
from typing import Any, cast  # 类型断言工具

import pytest  # 测试框架
from _runtime_factories import make_agent
from click.testing import CliRunner  # 调用 CLI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import SecretStr  # 测试配置

from xsgent import cli  # 被测 CLI 模块（monkeypatch 用）
from xsgent.agent.approval import ApprovalService  # 构造不弹审批的服务
from xsgent.agent.compaction import (  # 被测对象
    CompactionError,
    compact_session,
    needs_auto_compaction,
    plan_keep_tail,
    render_transcript,
)
from xsgent.agent.session import (
    Session,
    SessionError,
    SessionStore,
    checkpoint_message,
    is_checkpoint_message,
)
from xsgent.agent.title import fallback_title
from xsgent.agent.tools import build_default_registry
from xsgent.config import Settings
from xsgent.llm import (
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    TurnComplete,
)


def _msg(role: str, content: str | None = None, **extra: Any) -> ChatCompletionMessageParam:
    data: dict[str, Any] = {"role": role, "content": content}
    data.update(extra)
    return cast(ChatCompletionMessageParam, data)


def _tool_call_msg(call_id: str = "c1") -> ChatCompletionMessageParam:
    return _msg(
        "assistant",
        None,
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
            }
        ],
    )


class FakeSummaryLLM:
    """记录请求并返回固定摘要的假 LLM。"""

    def __init__(
        self,
        text: str = "## Objective\n继续实现压缩",
        *,
        usage: TokenUsage | None = None,
        fail: bool = False,
        empty: bool = False,
    ) -> None:
        self.text = text
        self.usage = usage
        self.fail = fail
        self.empty = empty
        self.requests: list[dict[str, Any]] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
        if self.fail:
            raise RuntimeError("summary boom")
        content = "" if self.empty else self.text
        if content:
            yield TextDelta(content)
        yield TurnComplete(AssistantTurn(content=content), usage=self.usage)


def _llm(fake: FakeSummaryLLM) -> LLM:
    return cast(LLM, fake)


def _store_session(tmp_path: Path) -> Session:
    store = SessionStore(tmp_path / "sessions")
    return store.create(tmp_path)


def _append_basic(session: Session) -> None:
    session.append_message(_msg("user", "问题一"))
    session.append_message(_msg("assistant", "回答一"))
    session.append_message(_msg("user", "问题二"))
    session.append_message(_msg("assistant", "回答二"))


def _events(session: Session) -> list[dict[str, Any]]:
    assert session.path is not None
    return [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]


async def test_manual_compaction_replaces_history_and_persists_checkpoint(
    tmp_path: Path,
) -> None:
    """手动压缩把四轮消息压成摘要，会话文件仍保留原始 message 事件。"""
    session = _store_session(tmp_path)
    _append_basic(session)
    usage = TokenUsage(prompt_tokens=12, completion_tokens=8, total_tokens=20)
    fake = FakeSummaryLLM("## Objective\n修复登录问题", usage=usage)

    result = await compact_session(
        _llm(fake),
        session,
        max_context_tokens=128_000,
        trigger="manual",
        force=True,
    )

    assert result is not None
    assert result.summarized_messages == 4
    assert result.kept_messages == 0
    assert result.boundary == 4
    assert result.usage == usage
    assert result.trigger == "manual"
    assert session.compaction_count == 1
    assert session.compaction_boundary == 4
    assert session.raw_message_count == 4
    assert session.compaction_summary == "## Objective\n修复登录问题"
    assert len(session.messages) == 1
    assert is_checkpoint_message(session.messages[0])
    first_data = cast(dict[str, Any], session.messages[0])
    assert "修复登录问题" in str(first_data["content"])
    assert session.usage == usage  # 摘要调用的用量计入会话

    events = _events(session)
    summary_events = [event for event in events if event.get("type") == "compaction"]
    assert len(summary_events) == 1
    comp_event = summary_events[0]
    assert comp_event["summary"] == "## Objective\n修复登录问题"
    assert comp_event["boundary"] == 4
    assert comp_event["replaced_messages"] == 4
    assert comp_event["trigger"] == "manual"
    assert "at" in comp_event
    # 原始四条 message 事件仍在日志里
    assert len([event for event in events if event.get("type") == "message"]) == 4

    # 重新加载得到相同的逻辑历史与压缩状态
    assert session.store is not None
    reloaded = session.store.load(session.id)
    assert reloaded.messages == session.messages
    assert reloaded.compaction_boundary == 4
    assert reloaded.compaction_count == 1
    assert reloaded.raw_message_count == 4
    assert reloaded.compaction_summary == session.compaction_summary
    assert reloaded.usage == usage


async def test_manual_compaction_with_small_keep_budget_keeps_recent_tail(
    tmp_path: Path,
) -> None:
    """保留预算很小时，只保留最新一组消息原文，其余交给摘要。"""
    session = _store_session(tmp_path)
    session.append_message(_msg("user", "旧问题" + "a" * 300))
    session.append_message(_msg("assistant", "旧回答" + "b" * 300))
    session.append_message(_msg("user", "最近问题" + "c" * 300))
    last = _msg("assistant", "最近回答" + "d" * 300)
    session.append_message(last)
    fake = FakeSummaryLLM("摘要S")

    result = await compact_session(
        _llm(fake),
        session,
        max_context_tokens=2000,
        keep_tokens=30,
        trigger="manual",
        force=True,
    )

    assert result is not None
    assert result.kept_messages == 1
    assert result.boundary == 3
    assert result.summarized_messages == 3
    assert session.messages[0] == checkpoint_message("摘要S")
    assert session.messages[1:] == [last]
    # 摘要输入只包含被压缩的前缀，不包含保留的最近回答
    sent = fake.requests[0]["messages"][1]["content"]
    assert "旧问题" in sent and "最近问题" in sent
    assert "最近回答" not in sent


async def test_compaction_prompt_includes_tool_results_and_instruction(
    tmp_path: Path,
) -> None:
    """摘要请求包含用户/助手文本与工具调用结果，并带上自定义关注点。"""
    session = _store_session(tmp_path)
    session.append_message(_msg("user", "读一下 README.md"))
    session.append_message(_tool_call_msg("c1"))
    session.append_message(_msg("tool", "README 内容：项目约定", tool_call_id="c1"))
    session.append_message(_msg("assistant", "README 说要测试。"))
    fake = FakeSummaryLLM("总结完成")

    result = await compact_session(
        _llm(fake),
        session,
        max_context_tokens=128_000,
        trigger="manual",
        instruction="  保留数据库决策  ",
        force=True,
    )

    assert result is not None
    assert len(fake.requests) == 1
    assert fake.requests[0]["tools"] is None
    system_message = fake.requests[0]["messages"][0]
    user_message = fake.requests[0]["messages"][1]
    assert "CONTEXT CHECKPOINT COMPACTION" in system_message["content"]
    assert "保留数据库决策" in system_message["content"]
    transcript = user_message["content"]
    assert "User:" in transcript and "读一下 README.md" in transcript
    assert "[tool call] read_file(" in transcript
    assert "Tool result (c1):" in transcript
    assert "README 内容：项目约定" in transcript
    assert "README 说要测试。" in transcript
    comp_event = next(e for e in _events(session) if e.get("type") == "compaction")
    assert comp_event["instruction"] == "保留数据库决策"


async def test_compaction_without_history_is_noop(tmp_path: Path) -> None:
    """空历史或只剩检查点时不调用模型。"""
    session = _store_session(tmp_path)
    fake = FakeSummaryLLM()
    assert await compact_session(_llm(fake), session, max_context_tokens=1000, force=True) is None
    assert fake.requests == []

    _append_basic(session)
    await compact_session(
        _llm(FakeSummaryLLM("摘要")), session, max_context_tokens=1000, force=True
    )
    fake2 = FakeSummaryLLM("再来一次")
    assert await compact_session(_llm(fake2), session, max_context_tokens=1000, force=False) is None
    assert await compact_session(_llm(fake2), session, max_context_tokens=1000, force=True) is None
    assert fake2.requests == []


async def test_compaction_failures_do_not_mutate_session(tmp_path: Path) -> None:
    """模型异常或空摘要都抛 CompactionError，历史、用量与日志不变。"""
    session = _store_session(tmp_path)
    _append_basic(session)
    before_messages = list(session.messages)
    before_events = _events(session)

    with pytest.raises(CompactionError, match="summary boom"):
        await compact_session(
            _llm(FakeSummaryLLM(fail=True)),
            session,
            max_context_tokens=1000,
            force=True,
        )
    assert session.messages == before_messages
    assert session.compaction_count == 0
    assert session.usage == TokenUsage()

    with pytest.raises(CompactionError, match="空摘要"):
        await compact_session(
            _llm(FakeSummaryLLM(empty=True)),
            session,
            max_context_tokens=1000,
            force=True,
        )
    assert session.messages == before_messages
    assert session.compaction_count == 0
    assert _events(session) == before_events


async def test_second_compaction_merges_previous_summary(tmp_path: Path) -> None:
    """再次压缩会把上一条摘要与新对话一起摘要，边界持续前移。"""
    session = _store_session(tmp_path)
    _append_basic(session)
    await compact_session(
        _llm(FakeSummaryLLM("第一版摘要")),
        session,
        max_context_tokens=1000,
        force=True,
    )
    assert session.compaction_boundary == 4

    session.append_message(_msg("user", "新问题三"))
    session.append_message(_msg("assistant", "新回答三"))
    fake = FakeSummaryLLM("第二版摘要")
    result = await compact_session(
        _llm(fake),
        session,
        max_context_tokens=1000,
        keep_tokens=1,
        trigger="manual",
        force=True,
    )

    assert result is not None
    assert result.boundary == 5
    assert result.summarized_messages == 2  # 上一条检查点 + 新问题三
    assert result.kept_messages == 1  # 新回答三
    sent = fake.requests[0]["messages"][1]["content"]
    assert "Previous summary:" in sent
    assert "第一版摘要" in sent
    assert "新问题三" in sent
    assert session.raw_message_count == 6
    assert session.messages == [checkpoint_message("第二版摘要"), _msg("assistant", "新回答三")]

    loaded = session.store.load(session.id) if session.store is not None else None
    assert loaded is not None
    assert loaded.messages == session.messages
    assert loaded.compaction_count == 2
    assert loaded.compaction_boundary == 5


def test_plan_keep_tail_never_splits_tool_groups() -> None:
    """任意保留预算下，保留尾部都不会从 tool 消息开始，也不会拆散调用与结果。"""
    messages = [
        _msg("user", "q1"),
        _tool_call_msg("c1"),
        _msg("tool", "r1", tool_call_id="c1"),
        _msg("assistant", "a1"),
        _msg("user", "q2"),
        _tool_call_msg("c2"),
        _msg("tool", "r2", tool_call_id="c2"),
        _msg("assistant", "a2"),
    ]
    for keep in range(0, 400, 10):
        start = plan_keep_tail(messages, keep)
        tail = messages[start:]
        if tail:
            assert tail[0]["role"] != "tool"
        # 保留下来的 assistant(tool_calls) 后面必须有对应 tool 结果
        for index, message in enumerate(tail):
            data = cast(dict[str, Any], message)
            if data.get("role") == "assistant" and data.get("tool_calls"):
                call_id = data["tool_calls"][0]["id"]
                following = cast(dict[str, Any], tail[index + 1])
                assert following["role"] == "tool"
                assert following["tool_call_id"] == call_id
    # 最新一组始终保留
    assert plan_keep_tail(messages, 0) == len(messages) - 1
    # force 且全部塞得进保留预算时，全量摘要
    assert plan_keep_tail(messages, 100_000, force=True) == len(messages)
    assert plan_keep_tail(messages, 100_000, force=False) == 0


async def test_session_set_compaction_validates_arguments(tmp_path: Path) -> None:
    """空摘要、非法边界、非法触发方式都拒绝，不写事件。"""
    session = _store_session(tmp_path)
    _append_basic(session)
    before = len(_events(session))

    with pytest.raises(ValueError, match="摘要不能为空"):
        session.set_compaction("  ", 1, trigger="manual", replaced_messages=1)
    with pytest.raises(ValueError, match="边界"):
        session.set_compaction("s", 99, trigger="manual", replaced_messages=1)
    with pytest.raises(ValueError, match="边界"):
        session.set_compaction("s", -1, trigger="manual", replaced_messages=1)
    with pytest.raises(ValueError, match="边界"):
        session.set_compaction("s", True, trigger="manual", replaced_messages=1)
    with pytest.raises(ValueError, match="触发方式"):
        session.set_compaction("s", 1, trigger="cron", replaced_messages=1)
    assert len(_events(session)) == before


@pytest.mark.parametrize(
    ("bad_event", "message"),
    [
        (
            {"type": "compaction", "summary": " ", "boundary": 0, "trigger": "manual"},
            "摘要不合法",
        ),
        (
            {"type": "compaction", "summary": "s", "boundary": -1, "trigger": "manual"},
            "边界不合法",
        ),
        (
            {"type": "compaction", "summary": "s", "boundary": 9, "trigger": "manual"},
            "边界不合法",
        ),
        (
            {"type": "compaction", "summary": "s", "boundary": "1", "trigger": "manual"},
            "边界不合法",
        ),
        (
            {"type": "compaction", "summary": "s", "boundary": True, "trigger": "manual"},
            "边界不合法",
        ),
        (
            {"type": "compaction", "summary": "s", "boundary": 0, "trigger": "cron"},
            "触发方式不合法",
        ),
    ],
)
def test_invalid_compaction_events_raise(
    tmp_path: Path, bad_event: dict[str, Any], message: str
) -> None:
    """会话文件里的压缩事件不合法时加载报错。"""
    session = _store_session(tmp_path)
    session.append_message(_msg("user", "hi"))
    assert session.path is not None
    with session.path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(bad_event) + "\n")
    store = SessionStore(tmp_path / "sessions")
    with pytest.raises(SessionError, match=message):
        store.load(session.id)


def test_decreasing_compaction_boundary_raises(tmp_path: Path) -> None:
    """后一条压缩事件的边界小于前一条时，视为损坏。"""
    session = _store_session(tmp_path)
    for text in ("m1", "m2", "m3"):
        session.append_message(_msg("user", text))
    assert session.path is not None
    with session.path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"type": "compaction", "summary": "a", "boundary": 2, "trigger": "manual"})
            + "\n"
        )
        fh.write(
            json.dumps({"type": "compaction", "summary": "b", "boundary": 1, "trigger": "manual"})
            + "\n"
        )
    with pytest.raises(SessionError, match="边界不合法"):
        SessionStore(tmp_path / "sessions").load(session.id)


def test_render_transcript_truncates_long_tool_output() -> None:
    """摘要输入对超长工具输出做截断并注明。"""
    text = render_transcript(
        [_msg("user", "q"), _msg("tool", "x" * 5000, tool_call_id="c1")],
        max_tokens=10_000,
    )
    assert "x" * 1200 in text
    assert "truncated" in text
    assert len(text) < 5000


def test_needs_auto_compaction_threshold() -> None:
    """超过预算 80% 才触发，消息太少不触发。"""
    session = Session(id="t", created_at="2026-12-21T00:00:00+08:00", cwd="/tmp")
    session.append_message(_msg("user", "x" * 300))
    session.append_message(_msg("assistant", "y"))
    assert needs_auto_compaction(session, "sys", 128_000) is False
    assert needs_auto_compaction(session, "sys", 100) is True
    single = Session(id="t2", created_at="2026-12-21T00:00:00+08:00", cwd="/tmp")
    single.append_message(_msg("user", "x" * 300))
    assert needs_auto_compaction(single, "sys", 50) is False


def test_fallback_title_skips_checkpoint_message() -> None:
    """自动标题兜底不会把压缩检查点当成首个用户问题。"""
    session = Session(id="t", created_at="2026-12-21T00:00:00+08:00", cwd="/tmp")
    session.append_message(checkpoint_message("旧摘要"))
    session.append_message(_msg("user", "真实用户问题"))
    assert fallback_title(session) == "真实用户问题"


class AgentScriptedLLM:
    """给 Agent 自动压缩测试用的脚本假 LLM：按顺序返回预设事件并记录请求。"""

    def __init__(self, turns: list[list[StreamEvent]], *, fail_summary: bool = False) -> None:
        self._turns = list(turns)
        self.fail_summary = fail_summary
        self.requests: list[dict[str, Any]] = []
        self.summary_calls = 0

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
        first = messages[0] if messages else {}
        if (
            isinstance(first, dict)
            and first.get("role") == "system"
            and "CONTEXT CHECKPOINT COMPACTION" in str(first.get("content", ""))
        ):
            self.summary_calls += 1
            if self.fail_summary:
                raise RuntimeError("summary unavailable")
            for event in self._turns.pop(0):
                yield event
            return
        for event in self._turns.pop(0):
            yield event


def _basic_turn(text: str, usage: TokenUsage | None = None) -> list[StreamEvent]:
    return [
        TextDelta(text),
        TurnComplete(AssistantTurn(content=text), usage=usage),
    ]


async def test_agent_auto_compacts_before_request(tmp_path: Path) -> None:
    """历史达到阈值时，Agent 在请求前自动压缩并保留最新用户问题原文。"""
    session = Session(id="auto", created_at="2026-12-21T00:00:00+08:00", cwd=str(tmp_path))
    session.append_message(_msg("user", "旧问题" + "a" * 3000))
    session.append_message(_msg("assistant", "旧回答" + "b" * 3000))
    summary_usage = TokenUsage(5, 2, 7)
    answer_usage = TokenUsage(10, 4, 14)
    fake = AgentScriptedLLM(
        [
            _basic_turn("自动摘要", usage=summary_usage),
            _basic_turn("最终回答", usage=answer_usage),
        ]
    )
    notices: list[str] = []
    agent = make_agent(
        llm=cast(LLM, fake),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_context_tokens=4000,
        compact_keep_tokens=1,
        on_notice=notices.append,
    )

    answer = await agent.run(session, "新问题")

    assert answer == "最终回答"
    assert fake.summary_calls == 1
    assert any("压缩为交接摘要" in notice for notice in notices)
    assert session.compaction_count == 1
    assert session.compaction_boundary == 2
    assert is_checkpoint_message(session.messages[0])
    assert session.messages[1] == _msg("user", "新问题")
    assert session.messages[-1] == _msg("assistant", "最终回答")
    # 正式请求（第二次调用）以摘要检查点 + 最新问题开头
    sent = fake.requests[1]["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "user"]
    assert "自动摘要" in sent[1]["content"]
    assert sent[2]["content"] == "新问题"
    # 摘要调用与正式回答的用量都累计到会话
    assert session.usage == TokenUsage(15, 6, 21)


async def test_agent_auto_compaction_failure_falls_back_to_trim(tmp_path: Path) -> None:
    """自动压缩失败只提示一次，继续用请求裁剪并正常得到回答。"""
    session = Session(id="fail", created_at="2026-12-21T00:00:00+08:00", cwd=str(tmp_path))
    session.append_message(_msg("user", "旧问题" + "a" * 3000))
    session.append_message(_msg("assistant", "旧回答" + "b" * 3000))
    fake = AgentScriptedLLM([_basic_turn("回退回答")], fail_summary=True)
    notices: list[str] = []
    agent = make_agent(
        llm=cast(LLM, fake),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_context_tokens=3000,
        compact_keep_tokens=1,
        on_notice=notices.append,
    )

    answer = await agent.run(session, "新问题")

    assert answer == "回退回答"
    assert fake.summary_calls == 1
    assert any("自动压缩上下文失败" in notice for notice in notices)
    assert session.compaction_count == 0
    # 新问题仍然追加进历史，会话没被压坏
    assert session.messages[-2] == _msg("user", "新问题")
    assert session.messages[-1] == _msg("assistant", "回退回答")


def _cli_settings(compact_keep_tokens: int = 15_000) -> Settings:
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
        compact_keep_tokens=compact_keep_tokens,
    )


class CliFakeLLM:
    """CLI /compact 测试用假 LLM：只响应摘要请求。"""

    def __init__(self, usage: TokenUsage | None = None) -> None:
        self.usage = usage
        self.compaction_requests: list[list[Any]] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        first = messages[0] if messages else {}
        if "CONTEXT CHECKPOINT COMPACTION" in str(first.get("content", "")):
            self.compaction_requests.append(copy.deepcopy(messages))
            yield TextDelta("## Objective\n压缩后的摘要")
            yield TurnComplete(
                AssistantTurn(content="## Objective\n压缩后的摘要"),
                usage=self.usage,
            )
            return
        raise AssertionError("不应有其他模型请求")

    async def aclose(self) -> None:
        pass


def test_cli_compact_command_and_help(monkeypatch: Any, tmp_path: Path) -> None:
    """/compact 在聊天里压缩历史，输出提示；/session 展示压缩信息。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)
    store = SessionStore()
    session = store.create(tmp_path)
    _append_basic(session)
    usage = TokenUsage(9, 4, 13)
    fake = CliFakeLLM(usage=usage)
    monkeypatch.setattr(cli, "load_settings", lambda: _cli_settings())
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    lines = iter(["/help", "/session", "/compact 保留登录决策", "/session", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path), "--session", session.id])

    assert result.exit_code == 0, result.output
    assert "/compact [关注点]" in result.output
    assert "消息数：4" in result.output
    assert "已压缩上下文：4 条消息 → 摘要" in result.output
    assert "关注点：保留登录决策" in result.output
    assert "压缩用量" in result.output
    assert "压缩：1 次" in result.output
    assert "消息数：1" in result.output
    assert len(fake.compaction_requests) == 1
    sent = fake.compaction_requests[0]
    assert "保留登录决策" in sent[0]["content"]
    assert "问题一" in sent[1]["content"]

    reloaded = store.load(session.id)
    assert len(reloaded.messages) == 1
    assert is_checkpoint_message(reloaded.messages[0])
    reloaded_data = cast(dict[str, Any], reloaded.messages[0])
    assert "压缩后的摘要" in str(reloaded_data["content"])
    assert reloaded.usage == usage


def test_cli_compact_without_history(monkeypatch: Any, tmp_path: Path) -> None:
    """空会话执行 /compact 只提示没有可压缩历史，不调用模型。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(cli, "load_settings", lambda: _cli_settings())
    monkeypatch.setattr(cli, "LLM", lambda settings: CliFakeLLM())
    lines = iter(["/compact", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "没有可压缩的对话历史" in result.output


def test_slash_completion_includes_compact() -> None:
    """斜杠补全候选包含 /compact。"""
    assert cli._slash_candidates("/comp") == ["/compact"]
    assert cli._slash_candidates("/compact ") == []


def test_needs_auto_compaction_prefers_observed_prompt_tokens() -> None:
    """有服务端真实 prompt_tokens 时优先按真实值+增量判断，避免启发式高估误触发。"""
    session = Session(id="obs", created_at="2026-12-21T00:00:00+08:00", cwd="/tmp")
    # 启发式估算 > 1000（超过 1000 * 0.8 = 800），但真实观测值仅 600 + 增量 50 < 800
    session.append_message(_msg("user", "中" * 900))
    session.append_message(_msg("assistant", "ok"))
    assert needs_auto_compaction(session, "sys", 1000) is True
    assert (
        needs_auto_compaction(session, "sys", 1000, observed_prompt_tokens=600, delta_tokens=50)
        is False
    )
    assert (
        needs_auto_compaction(session, "sys", 1000, observed_prompt_tokens=760, delta_tokens=50)
        is True
    )


def test_effective_keep_tokens_scales_proportionally_when_unspecified() -> None:
    """未显式传 keep_tokens 时按上下文预算 15% 保留，封顶 48K 并支持低估校准。"""
    from xsgent.agent.compaction import effective_keep_tokens

    assert effective_keep_tokens(128_000, None) == int(128_000 * 0.15)
    assert effective_keep_tokens(200_000, None) == 30_000
    assert effective_keep_tokens(1_000_000, None) == 48_000
    assert effective_keep_tokens(128_000, 10_000) == 10_000
    # 实测比估算大 1.5 倍时收缩保留预算；低估比例 < 1 时不反向放大
    assert effective_keep_tokens(1_000_000, None, calibration_ratio=1.5) == 32_000
    assert effective_keep_tokens(1_000_000, None, calibration_ratio=0.5) == 48_000
    assert effective_keep_tokens(1_000_000, None, calibration_ratio=10.0) == 19_200


async def test_agent_uses_observed_usage_to_avoid_premature_compaction(tmp_path: Path) -> None:
    """上一轮真实 prompt_tokens 远低于 80% 时，即便启发式高估也不应误触发自动压缩。"""
    from xsgent.llm import ToolCall

    (tmp_path / "doc.txt").write_text("中" * 500, encoding="utf-8")
    session = Session(id="real-usage", created_at="2026-12-21T00:00:00+08:00", cwd=str(tmp_path))
    read_call = ToolCall(id="c1", name="read_file", arguments='{"path": "doc.txt"}')
    fake = AgentScriptedLLM(
        [
            [
                TurnComplete(
                    AssistantTurn(content="", tool_calls=[read_call]),
                    usage=TokenUsage(prompt_tokens=200, completion_tokens=10, total_tokens=210),
                )
            ],
            _basic_turn(
                "读完了",
                usage=TokenUsage(prompt_tokens=400, completion_tokens=10, total_tokens=410),
            ),
        ]
    )
    agent = make_agent(
        llm=cast(LLM, fake),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        # 80% 阈值 = 800；系统提示词+消息启发式估算 > 1500，但真实仅 200+500 < 800
        max_context_tokens=1000,
    )
    # 先跳过首轮（仅 1 条 user 消息不压缩）；第二轮基于首轮真实 prompt=200 + 增量估算约 550 < 800
    answer = await agent.run(session, "读一下 doc.txt")
    assert answer == "读完了"
    assert fake.summary_calls == 0


def test_needs_auto_compaction_scales_early_threshold_for_large_windows() -> None:
    """1M 大窗口下，96K/160K 绝对值不应过早打断缓存，应按窗口比例放大。"""
    session = Session(id="large-win", created_at="2026-12-24T00:00:00+08:00", cwd="/tmp")
    for i in range(10):
        session.append_message(
            _msg(
                "assistant",
                None,
                tool_calls=[
                    {
                        "id": f"c{i}",
                        "type": "function",
                        "function": {"name": "todo_write", "arguments": "{}"},
                    }
                ],
            )
        )
        # 10 条约 100K+ 估算 token 的工具输出
        session.append_message(_msg("tool", "中" * 11_000, tool_call_id=f"c{i}"))
    # 1M 窗口（边界线 350K）：仅 180K 真实 prompt 时不应提前压缩
    assert (
        needs_auto_compaction(
            session, "sys", 1_000_000, observed_prompt_tokens=180_000, delta_tokens=500
        )
        is False
    )
    # 272K 窗口（边界线保底 96K）：180K 已超边界线，应触发提前压缩
    assert (
        needs_auto_compaction(
            session, "sys", 272_000, observed_prompt_tokens=180_000, delta_tokens=500
        )
        is True
    )


async def test_compact_session_skips_low_yield_early_compaction(tmp_path: Path) -> None:
    """开启 skip_low_yield 时，若可压前缀占比过低则跳过自动压缩，避免浪费 KV cache。"""
    session = _store_session(tmp_path)
    session.append_message(_msg("user", "短前缀"))
    session.append_message(_msg("assistant", "ok"))
    session.append_message(_msg("user", "新任务"))
    session.append_message(_msg("assistant", "长输出" + "x" * 20_000))
    fake = FakeSummaryLLM()

    result = await compact_session(
        _llm(fake),
        session,
        max_context_tokens=1_000_000,
        keep_tokens=48_000,
        trigger="auto",
        skip_low_yield=True,
    )
    assert result is None
    assert fake.requests == []


def test_compaction_reasoning_effort_prefers_lightest_supported_level() -> None:
    """摘要思考强度按 off→none→minimal→low 优先降级，且只选择模型支持的档位。"""
    from xsgent.model_catalog import ModelLimits, compaction_reasoning_effort

    settings = Settings(api_key=SecretStr("k"), model="demo")
    original = settings.model_copy()

    # 用 monkeypatch 覆盖 model_limits 更直接
    from xsgent import model_catalog

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            model_catalog,
            "model_limits",
            lambda _s, _m: ModelLimits(
                context_window=1_000_000,
                max_output_tokens=None,
                reasoning_levels=("none", "low", "high"),
            ),
        )
        assert compaction_reasoning_effort(settings, "demo", "high") == "none"

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            model_catalog,
            "model_limits",
            lambda _s, _m: ModelLimits(
                context_window=1_000_000,
                max_output_tokens=None,
                reasoning_levels=("low", "high"),
            ),
        )
        assert compaction_reasoning_effort(original, "demo", "high") == "low"


async def test_cancelled_partial_compaction_keeps_history(tmp_path: Path) -> None:
    session = _store_session(tmp_path)
    _append_basic(session)
    before = list(session.messages)
    entered, settled = asyncio.Event(), asyncio.Event()

    class CancelSummary(FakeSummaryLLM):
        async def stream_turn(self, messages, tools=None):
            yield TextDelta("partial synthetic summary")
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                settled.set()

    task = asyncio.create_task(
        compact_session(_llm(CancelSummary()), session, max_context_tokens=1000, force=True)
    )
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert settled.is_set()
    assert session.messages == before
    assert session.compaction_count == 0
    assert session.usage == TokenUsage()


async def test_compaction_missing_terminal_event_fails_closed(tmp_path: Path) -> None:
    session = _store_session(tmp_path)
    _append_basic(session)
    before = list(session.messages)

    class Unterminated(FakeSummaryLLM):
        async def stream_turn(self, messages, tools=None):
            yield TextDelta("partial synthetic summary")

    with pytest.raises(CompactionError, match="未正常结束"):
        await compact_session(_llm(Unterminated()), session, max_context_tokens=1000, force=True)
    assert session.messages == before
    assert session.compaction_count == 0


async def test_compaction_truncated_terminal_usage_recorded_without_checkpoint(
    tmp_path: Path,
) -> None:
    session = _store_session(tmp_path)
    _append_basic(session)
    before = list(session.messages)
    used = TokenUsage(prompt_tokens=10, completion_tokens=3, total_tokens=13)

    class Truncated(FakeSummaryLLM):
        async def stream_turn(self, messages, tools=None):
            yield TextDelta("partial synthetic summary")
            yield TurnComplete(
                AssistantTurn(content="partial synthetic summary"),
                usage=used,
                finish_reason="length",
            )

    with pytest.raises(CompactionError, match="未完整结束"):
        await compact_session(_llm(Truncated()), session, max_context_tokens=1000, force=True)
    assert session.messages == before
    assert session.compaction_count == 0
    assert session.usage == used
    calls = [ev for ev in _events(session) if ev.get("type") == "llm/call"]
    assert calls[-1]["status"] == "error" and calls[-1]["finish_reason"] == "length"
