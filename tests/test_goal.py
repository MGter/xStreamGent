"""长任务目标（/goal）的单元测试：状态、持久化、评估器、Agent 续跑与 CLI 命令。"""

from __future__ import annotations

import copy  # 深拷贝请求消息
import json  # 构造工具参数与评估器返回
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from click.testing import CliRunner
from pydantic import SecretStr

from xsgent import cli
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.goal import (
    GoalEvaluationError,
    GoalState,
    GoalStatus,
    Verdict,
    continuation_message,
    evaluate_goal,
    goal_prompt_note,
    new_goal,
    parse_goal_evaluation,
    validate_objective,
)
from xsgent.agent.loop import Agent
from xsgent.agent.permissions import PermissionState
from xsgent.agent.session import Session, SessionError, SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.config import ConfigError, Settings, load_settings
from xsgent.llm import (
    LLM,
    AssistantTurn,
    LLMError,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)

# ---------------------------------------------------------------------------
# 状态与序列化


def test_objective_validation() -> None:
    """空条件与超长条件被拒绝，首尾空白被去掉。"""
    assert validate_objective("  all tests pass  ") == "all tests pass"
    with pytest.raises(ValueError, match="不能为空"):
        validate_objective("   ")
    with pytest.raises(ValueError, match="4000"):
        validate_objective("x" * 4001)


def test_goal_state_roundtrip_and_invalid() -> None:
    """GoalState 能序列化/还原；非法快照抛出 ValueError。"""
    goal = new_goal("make tests pass", token_budget=500, usage_baseline=12)
    assert goal.status is GoalStatus.ACTIVE
    assert goal.rounds == 0
    restored = GoalState.from_dict(goal.to_dict())
    assert restored == goal
    with pytest.raises(ValueError):
        GoalState.from_dict({**goal.to_dict(), "status": "weird"})
    with pytest.raises(ValueError):
        GoalState.from_dict({**goal.to_dict(), "rounds": -1})
    with pytest.raises(ValueError):
        GoalState.from_dict({**goal.to_dict(), "token_budget": True})
    with pytest.raises(ValueError):
        GoalState.from_dict("not a dict")


def test_goal_tokens_used_and_prompt_note() -> None:
    """本目标用量 = 会话总用量 - 基线；系统提示词目标段落静态不变，避免跨轮破坏缓存。"""
    goal = new_goal("all tests pass", token_budget=1000, usage_baseline=200)
    assert goal.tokens_used(500) == 300
    assert goal.tokens_used(100) == 0
    note_first = goal_prompt_note(goal, 500)
    note_later = goal_prompt_note(goal, 99999)
    assert note_first == note_later
    assert note_first.startswith("\n\n# Goal\n")
    assert "all tests pass" in note_first
    assert "Goal status: active" in note_first
    assert "Token budget: 1000" in note_first
    assert "evaluated rounds so far" not in note_first
    assert "tokens used" not in note_first
    assert "user-provided data" in note_first

    no_budget = new_goal("ship feature", token_budget=None, usage_baseline=0)
    assert "Token budget: none" in goal_prompt_note(no_budget)


def test_continuation_message_contains_audit_and_budget() -> None:
    """续跑消息带目标、轮数、预算与完成审计纪律。"""
    goal = new_goal("all tests pass", token_budget=500, usage_baseline=0)
    message = continuation_message(goal, total_tokens=120, max_rounds=10)
    assert "<goal_objective>\nall tests pass\n</goal_objective>" in message
    assert "Goal round: 1 of at most 10" in message
    assert "Token budget: 500; tokens used: 120; remaining: 380." in message
    assert "user-provided data" in message
    assert "Treat uncertainty as not achieved" in message


# ---------------------------------------------------------------------------
# 评估结果解析与评估调用


def test_parse_goal_evaluation_variants() -> None:
    """纯 JSON、代码围栏、别名与大小写都能解析；非法输出报错。"""
    plain = parse_goal_evaluation('{"verdict": "met", "reason": "测试通过"}')
    assert plain.verdict is Verdict.MET
    assert plain.reason == "测试通过"

    fenced = parse_goal_evaluation('```json\n{"verdict": "NOT_MET", "reason": "还差一步"}\n```')
    assert fenced.verdict is Verdict.NOT_MET

    alias = parse_goal_evaluation('prefix {"verdict": "complete", "reason": "ok"} suffix')
    assert alias.verdict is Verdict.MET

    impossible = parse_goal_evaluation('{"verdict": "impossible", "reason": "矛盾"}')
    assert impossible.verdict is Verdict.IMPOSSIBLE

    with pytest.raises(GoalEvaluationError):
        parse_goal_evaluation("我觉得完成了")
    with pytest.raises(GoalEvaluationError):
        parse_goal_evaluation('{"verdict": "maybe"}')
    with pytest.raises(GoalEvaluationError):
        parse_goal_evaluation('{"reason": "no verdict"}')


def test_goal_event_corrupt_raises_session_error(tmp_path: Path) -> None:
    """会话文件里的 goal 事件不合法时加载失败。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    store.append_event(session.id, {"type": "goal", "goal": {"status": "weird"}})
    with pytest.raises(SessionError, match="目标不合法"):
        store.load(session.id)


# ---------------------------------------------------------------------------
# 会话上的目标生命周期与重放


def test_session_goal_lifecycle(tmp_path: Path) -> None:
    """设置、记账、评估、预算、暂停与清除都会写事件并更新内存状态。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    goal = session.set_goal("all tests pass", token_budget=100)
    assert goal.status is GoalStatus.ACTIVE
    assert session.goal == goal
    assert session.goal_tokens_used == 0

    session.record_usage(TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30))
    assert session.goal_tokens_used == 30

    evaluated = session.record_goal_evaluation(Verdict.NOT_MET, "还差两个用例")
    assert evaluated.rounds == 1
    assert evaluated.last_verdict is Verdict.NOT_MET
    assert evaluated.last_reason == "还差两个用例"

    paused = session.set_goal_status(GoalStatus.PAUSED)
    assert paused.status is GoalStatus.PAUSED

    # 暂停状态下把预算调到已用量以下：立即转为 budget_limited
    limited = session.set_goal_budget(20)
    assert limited.status is GoalStatus.BUDGET_LIMITED
    assert limited.token_budget == 20

    assert session.clear_goal() is True
    assert session.clear_goal() is False
    assert session.goal is None

    # 新目标替换旧目标：重置轮数与用量基线
    session.record_usage(TokenUsage(total_tokens=50))
    replacement = session.set_goal("second goal", token_budget=500)
    assert replacement == session.goal
    assert replacement.rounds == 0
    assert replacement.usage_baseline == 80
    assert session.goal_tokens_used == 0
    assert replacement.goal_id != goal.goal_id


def test_goal_persists_and_replays(tmp_path: Path) -> None:
    """目标状态、轮数与用量基线写入 JSONL，重新加载后保持一致。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "hi"})
    session.set_goal("all tests pass", token_budget=1000)
    session.record_usage(TokenUsage(total_tokens=40))
    session.record_goal_evaluation(Verdict.NOT_MET, "还没跑测试")
    session.set_goal_status(GoalStatus.PAUSED)

    reloaded = store.load(session.id)
    assert reloaded.goal is not None
    assert reloaded.goal.objective == "all tests pass"
    assert reloaded.goal.status is GoalStatus.PAUSED
    assert reloaded.goal.rounds == 1
    assert reloaded.goal.last_verdict is Verdict.NOT_MET
    assert reloaded.goal.last_reason == "还没跑测试"
    assert reloaded.goal.token_budget == 1000
    assert reloaded.goal.usage_baseline == 0
    assert reloaded.goal_tokens_used == 40

    cleared = store.load(session.id)
    assert cleared.clear_goal() is True
    after_clear = store.load(session.id)
    assert after_clear.goal is None

    # 清除后再设置新目标：重放只看最后状态
    after_clear.set_goal("new goal")
    final = store.load(session.id)
    assert final.goal is not None
    assert final.goal.objective == "new goal"
    assert final.goal.status is GoalStatus.ACTIVE
    assert final.goal.rounds == 0


# ---------------------------------------------------------------------------
# Agent：评估与自动续跑


class ScriptedLLM:
    """按剧本依次返回预设事件序列的工作模型假 LLM，并记录每次请求。"""

    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
        for event in self._turns.pop(0):
            yield event

    async def aclose(self) -> None:
        pass


class JudgeLLM:
    """脚本化的评估器假 LLM：每次返回一段文本（或抛出异常），并记录请求。"""

    def __init__(self, responses: list[str | Exception]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        yield TextDelta(item)
        yield TurnComplete(AssistantTurn(content=item), usage=None)

    async def aclose(self) -> None:
        pass


def _llm(fake: ScriptedLLM | JudgeLLM) -> LLM:
    return cast(LLM, fake)


def _turn(
    text: str = "",
    tool_calls: list[ToolCall] | None = None,
    *,
    usage: TokenUsage | None = None,
) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    if text:
        events.append(TextDelta(text))
    events.append(
        TurnComplete(
            AssistantTurn(content=text, tool_calls=tool_calls or []),
            usage=usage,
        )
    )
    return events


def _write_call(call_id: str, path: str, content: str = "x") -> ToolCall:
    return ToolCall(
        id=call_id,
        name="write_file",
        arguments=json.dumps({"path": path, "content": content}),
    )


def _session(tmp_path: Path, objective: str, *, token_budget: int | None = None) -> Session:
    session = Session(
        id="goal-session",
        created_at="2026-12-21T00:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState(),
    )
    session.set_goal(objective, token_budget=token_budget)
    return session


def _no_approval(session: Session) -> ApprovalService:
    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        raise AssertionError(f"不应触发审批：{request}")

    return ApprovalService(session, [respond])


def _agent(
    tmp_path: Path,
    session: Session,
    main: ScriptedLLM,
    judge: JudgeLLM,
    *,
    notices: list[str] | None = None,
    **kwargs: Any,
) -> Agent:
    return make_agent(
        llm=_llm(main),
        judge_llm=_llm(judge),
        registry=build_default_registry(tmp_path),
        approval_service=_no_approval(session),
        on_notice=(notices.append if notices is not None else (lambda _m: None)),
        **kwargs,
    )


async def test_agent_completes_goal_in_first_round(tmp_path: Path) -> None:
    """写入文件后评估器判 met：目标完成，只跑一轮，评估请求不带工具。"""
    session = _session(tmp_path, "a.txt contains hi")
    main = ScriptedLLM(
        [_turn(tool_calls=[_write_call("c1", "a.txt", "hi")]), _turn(text="写好了。")]
    )
    judge = JudgeLLM(['{"verdict": "met", "reason": "文件 a.txt 已写入 hi"}'])
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices)
    answer = await agent.run(session, "a.txt contains hi")

    assert answer == "写好了。"
    assert session.goal is not None
    assert session.goal.status is GoalStatus.COMPLETE
    assert session.goal.rounds == 1
    assert session.goal.last_verdict is Verdict.MET
    assert session.goal.last_reason == "文件 a.txt 已写入 hi"
    assert any("目标达成（第 1 轮）" in notice for notice in notices)
    # 真实写入了文件；工作模型只发起了两轮请求，没有续跑
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hi"
    assert len(main.requests) == 2
    # 系统提示词包含当前目标说明
    system_prompt = main.requests[0]["messages"][0]["content"]
    assert "Active goal" in system_prompt
    assert "a.txt contains hi" in system_prompt
    # 评估器：一次不带工具的调用，能看到条件与对话里的工具痕迹
    assert len(judge.requests) == 1
    assert judge.requests[0]["tools"] is None
    judge_system = judge.requests[0]["messages"][0]["content"]
    judge_user = judge.requests[0]["messages"][1]["content"]
    assert "You evaluate whether" in judge_system
    assert "<goal_objective>\na.txt contains hi\n</goal_objective>" in judge_user
    assert "write_file" in judge_user


async def test_agent_continues_after_not_met_and_then_completes(tmp_path: Path) -> None:
    """第一轮 not_met 且有工具调用：注入续跑消息进入第二轮，第二轮 met 后完成。"""
    session = _session(tmp_path, "a.txt and b.txt both exist")
    main = ScriptedLLM(
        [
            _turn(tool_calls=[_write_call("c1", "a.txt")]),
            _turn(text="先写了 a.txt。"),
            _turn(tool_calls=[_write_call("c2", "b.txt")]),
            _turn(text="b.txt 也写好了。"),
        ]
    )
    judge = JudgeLLM(
        [
            '{"verdict": "not_met", "reason": "还没有 b.txt 的证据"}',
            '{"verdict": "met", "reason": "两个文件都已写入"}',
        ]
    )
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices, goal_max_rounds=5)
    answer = await agent.run(session, "a.txt and b.txt both exist")

    assert answer == "b.txt 也写好了。"
    assert session.goal is not None
    assert session.goal.status is GoalStatus.COMPLETE
    assert session.goal.rounds == 2
    assert len(main.requests) == 4
    assert len(judge.requests) == 2
    assert any("目标尚未达成（第 1 轮）" in notice for notice in notices)
    assert any("目标达成（第 2 轮）" in notice for notice in notices)
    # 第二轮请求历史里带着续跑消息：目标、轮数、用量与审计纪律
    second_round_messages = main.requests[2]["messages"]
    continuation = second_round_messages[-1]
    assert continuation["role"] == "user"
    assert "Continue working toward the active goal" in continuation["content"]
    assert "a.txt and b.txt both exist" in continuation["content"]
    assert "Goal round: 2 of at most 5" in continuation["content"]
    assert "user-provided data" in continuation["content"]
    # 续跑消息持久化在会话历史里
    contents = [
        message.get("content") for message in session.messages if message.get("role") == "user"
    ]
    assert any(
        isinstance(content, str) and "Continue working toward the active goal" in content
        for content in contents
    )
    # 第二轮的系统提示词仍然带当前目标
    assert "Active goal" in second_round_messages[0]["content"]


async def test_agent_no_tool_round_suppresses_continuation(tmp_path: Path) -> None:
    """未达成但本轮没有任何工具调用：不自动续跑，目标保持 active。"""
    session = _session(tmp_path, "all tests pass")
    main = ScriptedLLM([_turn(text="我觉得应该可以了。")])
    judge = JudgeLLM(['{"verdict": "not_met", "reason": "没有测试通过的输出"}'])
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices)
    answer = await agent.run(session, "all tests pass")

    assert answer == "我觉得应该可以了。"
    assert len(main.requests) == 1
    assert session.goal is not None
    assert session.goal.status is GoalStatus.ACTIVE
    assert session.goal.rounds == 1
    assert session.goal.last_verdict is Verdict.NOT_MET
    assert any("没有调用任何工具" in notice for notice in notices)


async def test_paused_goal_is_not_evaluated(tmp_path: Path) -> None:
    """暂停的目标不评估、不续跑。"""
    session = _session(tmp_path, "all tests pass")
    session.set_goal_status(GoalStatus.PAUSED)
    main = ScriptedLLM([_turn(text="普通回答")])
    judge = JudgeLLM([])
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices)
    answer = await agent.run(session, "随便聊聊")

    assert answer == "普通回答"
    assert judge.requests == []
    assert session.goal is not None
    assert session.goal.status is GoalStatus.PAUSED
    assert session.goal.rounds == 0
    assert not any("目标" in notice for notice in notices)
    # 暂停时系统提示词不注入 active goal 说明
    assert "Active goal" not in main.requests[0]["messages"][0]["content"]


async def test_agent_stops_at_max_rounds(tmp_path: Path) -> None:
    """连续 not_met 达到轮数上限：停止自动续跑，目标保持 active。"""
    session = _session(tmp_path, "all tests pass")
    main = ScriptedLLM(
        [
            _turn(tool_calls=[_write_call("c1", "a.txt")]),
            _turn(text="第一轮"),
            _turn(tool_calls=[_write_call("c2", "b.txt")]),
            _turn(text="第二轮"),
        ]
    )
    judge = JudgeLLM(
        [
            '{"verdict": "not_met", "reason": "还不够"}',
            '{"verdict": "not_met", "reason": "还不够"}',
        ]
    )
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices, goal_max_rounds=2)
    answer = await agent.run(session, "all tests pass")

    assert answer == "第二轮"
    assert len(main.requests) == 4
    assert len(judge.requests) == 2
    assert session.goal is not None
    assert session.goal.status is GoalStatus.ACTIVE
    assert session.goal.rounds == 2
    assert any("轮数上限 2" in notice for notice in notices)


async def test_agent_token_budget_marks_budget_limited(tmp_path: Path) -> None:
    """未达成且用尽 token 预算：标记 budget_limited 并停止。"""
    session = _session(tmp_path, "all tests pass", token_budget=100)
    usage = TokenUsage(prompt_tokens=30, completion_tokens=30, total_tokens=60)
    main = ScriptedLLM(
        [
            _turn(tool_calls=[_write_call("c1", "a.txt")]),
            _turn(text="第一轮", usage=usage),
            _turn(tool_calls=[_write_call("c2", "b.txt")]),
            _turn(text="第二轮", usage=usage),
        ]
    )
    judge = JudgeLLM(
        [
            '{"verdict": "not_met", "reason": "还不够"}',
            '{"verdict": "not_met", "reason": "还不够"}',
        ]
    )
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices)
    answer = await agent.run(session, "all tests pass")

    assert answer == "第二轮"
    assert len(main.requests) == 4
    assert session.goal is not None
    assert session.goal.status is GoalStatus.BUDGET_LIMITED
    assert session.goal.rounds == 2
    assert session.goal_tokens_used == 120
    assert any("预算已用尽（120/100）" in notice for notice in notices)


async def test_agent_met_on_budget_boundary_counts_as_complete(tmp_path: Path) -> None:
    """先评估后查预算：最后一轮刚好达成时算 complete，而不是 budget_limited。"""
    session = _session(tmp_path, "all tests pass", token_budget=100)
    usage = TokenUsage(prompt_tokens=100, completion_tokens=100, total_tokens=200)
    main = ScriptedLLM(
        [
            _turn(tool_calls=[_write_call("c1", "a.txt")]),
            _turn(text="完成了", usage=usage),
        ]
    )
    judge = JudgeLLM(['{"verdict": "met", "reason": "已达成"}'])
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices)
    await agent.run(session, "all tests pass")

    assert session.goal is not None
    assert session.goal.status is GoalStatus.COMPLETE
    assert session.goal.rounds == 1
    assert not any("预算已用尽" in notice for notice in notices)


async def test_agent_impossible_verdict_marks_goal_impossible(tmp_path: Path) -> None:
    """评估器判 impossible：标记 impossible 并停止。"""
    session = _session(tmp_path, "this can never hold")
    main = ScriptedLLM([_turn(text="做不到。")])
    judge = JudgeLLM(['{"verdict": "impossible", "reason": "条件自相矛盾"}'])
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices)
    answer = await agent.run(session, "this can never hold")

    assert answer == "做不到。"
    assert session.goal is not None
    assert session.goal.status is GoalStatus.IMPOSSIBLE
    assert session.goal.rounds == 1
    assert any("无法达成" in notice for notice in notices)


async def test_agent_evaluation_failure_stops_and_keeps_goal_active(tmp_path: Path) -> None:
    """评估调用失败：不猜结论，停止自动续跑，目标保持 active。"""
    session = _session(tmp_path, "all tests pass")
    main = ScriptedLLM([_turn(tool_calls=[_write_call("c1", "a.txt")]), _turn(text="第一轮")])
    judge = JudgeLLM([LLMError("API 请求失败（HTTP 500）：boom")])
    notices: list[str] = []

    agent = _agent(tmp_path, session, main, judge, notices=notices)
    answer = await agent.run(session, "all tests pass")

    assert answer == "第一轮"
    assert session.goal is not None
    assert session.goal.status is GoalStatus.ACTIVE
    assert session.goal.rounds == 0
    assert session.goal.last_verdict is None
    assert any("目标评估失败" in notice for notice in notices)


async def test_evaluate_goal_records_judge_usage(tmp_path: Path) -> None:
    """评估调用的 Token 用量计入会话（因此也算进目标花费）。"""

    class UsageJudge(JudgeLLM):
        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
            yield TurnComplete(
                AssistantTurn(content='{"verdict": "not_met", "reason": "还没测"}'),
                usage=TokenUsage(prompt_tokens=7, completion_tokens=3, total_tokens=10),
            )

    session = _session(tmp_path, "all tests pass")
    session.append_message({"role": "user", "content": "all tests pass"})
    goal = session.goal
    assert goal is not None
    judge = UsageJudge([])
    evaluation = await evaluate_goal(_llm(judge), session, goal)

    assert evaluation.verdict is Verdict.NOT_MET
    assert session.usage.total_tokens == 10
    assert session.goal_tokens_used == 10


# ---------------------------------------------------------------------------
# 配置


async def test_compaction_prompt_keeps_active_goal(tmp_path: Path) -> None:
    """压缩摘要请求会要求原样保留 active 目标条件；暂停的目标不要求。"""
    from xsgent.agent.compaction import compact_session

    session = _session(tmp_path, "all tests pass")
    for role, content in (
        ("user", "问题一"),
        ("assistant", "回答一"),
        ("user", "问题二"),
        ("assistant", "回答二"),
    ):
        session.append_message({"role": role, "content": content})  # type: ignore[arg-type]
    summary_llm = JudgeLLM(["## Objective\nall tests pass"])
    await compact_session(
        _llm(summary_llm),
        session,
        max_context_tokens=4000,
        keep_tokens=10,
        trigger="manual",
        force=True,
    )
    assert len(summary_llm.requests) == 1
    system = summary_llm.requests[0]["messages"][0]["content"]
    assert "<goal_objective>\nall tests pass\n</goal_objective>" in system
    assert "Preserve it verbatim under ## Objective" in system

    # 暂停的目标不进入压缩提示词
    paused = _session(tmp_path, "paused goal")
    paused.set_goal_status(GoalStatus.PAUSED)
    paused.append_message({"role": "user", "content": "问题一"})
    paused.append_message({"role": "assistant", "content": "回答一"})
    summary_llm_paused = JudgeLLM(["## Objective\nother"])
    await compact_session(
        _llm(summary_llm_paused),
        paused,
        max_context_tokens=4000,
        keep_tokens=10,
        trigger="manual",
        force=True,
    )
    assert "paused goal" not in summary_llm_paused.requests[0]["messages"][0]["content"]


def test_settings_include_goal_options(tmp_path: Path) -> None:
    """judge_model 与 goal_max_rounds 可从环境变量/配置文件读取并校验。"""
    settings = load_settings(
        env={
            "XSGENT_API_KEY": "k",
            "XSGENT_GOAL_MAX_ROUNDS": "4",
            "XSGENT_JUDGE_MODEL": "judge-x",
        },
        path=tmp_path / "missing.toml",
    )
    assert settings.goal_max_rounds == 4
    assert settings.judge_model == "judge-x"

    defaults = load_settings(env={"XSGENT_API_KEY": "k"}, path=tmp_path / "missing.toml")
    assert defaults.goal_max_rounds == 10
    assert defaults.judge_model is None

    with pytest.raises(ConfigError):
        load_settings(
            env={"XSGENT_API_KEY": "k", "XSGENT_GOAL_MAX_ROUNDS": "0"},
            path=tmp_path / "missing.toml",
        )


# ---------------------------------------------------------------------------
# CLI：/goal 命令与聊天流程


def _cli_settings(**overrides: Any) -> Settings:
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
        **overrides,
    )


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch: Any, tmp_path: Path) -> None:
    """每个测试用独立的 XSGENT_HOME，不碰真实用户目录。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)


def test_goal_slash_commands_and_immediate_run(monkeypatch: Any, tmp_path: Path) -> None:
    """/goal 各子命令：设置后立即开跑、查看、暂停、恢复、预算、清除。"""
    questions: list[str] = []

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        printer: Any,
        extensions: Any = None,
    ) -> None:
        questions.append(question)

    monkeypatch.setattr(cli, "_run_agent_turn", fake_turn)
    monkeypatch.setattr(cli, "load_settings", _cli_settings)
    lines = iter(
        [
            "/help",
            "/goal",
            "/goal all tests pass",
            "/goal",
            "/session",
            "/goal pause",
            "/goal",
            "/goal pause",
            "/goal resume",
            "/goal budget 1000",
            "/goal clear",
            "/goal",
            "/exit",
        ]
    )
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "/goal [条件|pause|resume|clear|budget <N>]" in result.output
    assert "当前没有目标" in result.output
    assert "目标已设置（active）：all tests pass；最多自动推进 10 轮。" in result.output
    assert "目标：all tests pass" in result.output
    assert "状态：active；已评估轮数：0" in result.output
    assert "目标状态：active" in result.output
    assert "目标已暂停：all tests pass" in result.output
    assert "目标当前状态为 paused，无需暂停。" in result.output
    assert "目标已恢复：all tests pass" in result.output
    assert "目标 token 预算已设为 1K。" in result.output
    assert "已清除目标：all tests pass" in result.output
    # 设置目标与恢复目标各触发一次立即运行：条件本身 + 续跑消息
    assert len(questions) == 2
    assert questions[0] == "all tests pass"
    assert "Continue working toward the active goal" in questions[1]
    assert "all tests pass" in questions[1]


def test_goal_clear_aliases_and_empty_goal(monkeypatch: Any, tmp_path: Path) -> None:
    """/goal clear 的别名与空目标提示；没有目标时 pause/resume/budget 给出提示。"""

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(cli, "_run_agent_turn", fake_turn)
    monkeypatch.setattr(cli, "load_settings", _cli_settings)
    lines = iter(
        [
            "/goal pause",
            "/goal resume",
            "/goal budget 100",
            "/goal budget",
            "/goal clear",
            "/goal fix the build",
            "/goal stop",
            "/goal budget 0",
            "/exit",
        ]
    )
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "当前没有目标；先用 /goal <条件> 设置目标。" in result.output
    assert "用法：/goal budget <正整数>" in result.output
    assert result.output.count("当前没有目标。") >= 3
    assert "已清除目标：fix the build" in result.output
    assert "预算必须是正整数。" in result.output


def test_goal_slash_completion_and_session_events() -> None:
    """斜杠补全包含 /goal 及其子命令参数。"""
    assert cli._slash_candidates("/go") == ["/goal"]
    assert cli._slash_candidates("/goal ") == ["clear", "pause", "resume", "budget"]
    assert cli._slash_candidates("/goal p") == ["pause"]
    assert cli._slash_candidates("/goal fix") == []


class GoalChatFakeLLM:
    """聊天端到端假 LLM：区分标题、评估与主对话三种请求。"""

    def __init__(
        self,
        main_turns: list[list[StreamEvent]],
        judge_responses: list[str],
        *,
        judge_usage: TokenUsage | None = None,
    ) -> None:
        self._main_turns = list(main_turns)
        self._judge_responses = list(judge_responses)
        self._judge_usage = judge_usage
        self.main_requests: list[list[dict[str, Any]]] = []
        self.judge_requests: list[list[dict[str, Any]]] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        system = str(messages[0].get("content", "")) if messages else ""
        if "session title" in system:
            yield TextDelta("测试标题")
            yield TurnComplete(AssistantTurn(content="测试标题"))
            return
        if "You evaluate whether" in system:
            self.judge_requests.append(copy.deepcopy(messages))
            text = self._judge_responses.pop(0)
            yield TextDelta(text)
            yield TurnComplete(AssistantTurn(content=text), usage=self._judge_usage)
            return
        self.main_requests.append(copy.deepcopy(messages))
        for event in self._main_turns.pop(0):
            yield event

    async def aclose(self) -> None:
        pass


def _final_turn(text: str) -> list[StreamEvent]:
    return [
        TextDelta(text),
        TurnComplete(AssistantTurn(content=text)),
    ]


def test_chat_goal_end_to_end_and_resume(monkeypatch: Any, tmp_path: Path) -> None:
    """chat 里 /goal 设置后立即跑一轮，评估 not_met 且无工具调用后停止；重启后目标仍在。"""
    fake = GoalChatFakeLLM(
        main_turns=[_final_turn("还没有运行测试。")],
        judge_responses=['{"verdict": "not_met", "reason": "没有测试输出"}'],
    )
    monkeypatch.setattr(cli, "load_settings", _cli_settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    lines = iter(["/goal make test pass", "/goal", "/session", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "目标已设置（active）：make test pass" in result.output
    assert "还没有运行测试。" in result.output
    assert "目标尚未达成（第 1 轮）：没有测试输出" in result.output
    assert "没有调用任何工具，停止自动续跑" in result.output
    assert "目标：make test pass" in result.output
    assert "状态：active；已评估轮数：1" in result.output
    assert len(fake.main_requests) == 1
    assert len(fake.judge_requests) == 1

    # 会话文件里的目标可以恢复
    store = SessionStore()
    loaded = store.load(store.latest(tmp_path).id)
    assert loaded.goal is not None
    assert loaded.goal.objective == "make test pass"
    assert loaded.goal.status is GoalStatus.ACTIVE
    assert loaded.goal.rounds == 1
    assert loaded.messages[0] == {"role": "user", "content": "make test pass"}


def test_chat_goal_resume_from_disk_continues_after_message(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """恢复带 active 目标的会话后：启动不自动消费，下一条消息结束后评估并可能完成。"""
    store = SessionStore()
    session = store.create(tmp_path)
    session.set_goal("say done")
    session_id = session.id

    fake = GoalChatFakeLLM(
        main_turns=[_final_turn("done")],
        judge_responses=['{"verdict": "met", "reason": "已确认"}'],
    )
    monkeypatch.setattr(cli, "load_settings", _cli_settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)
    lines = iter(["继续", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path), "--session", session_id])

    assert result.exit_code == 0, result.output
    # 启动时没有自动跑评估
    assert len(fake.main_requests) == 1
    assert fake.main_requests[0][-1] == {"role": "user", "content": "继续"}
    assert "目标达成（第 1 轮）：say done" in result.output
    reloaded = store.load(session_id)
    assert reloaded.goal is not None
    assert reloaded.goal.status is GoalStatus.COMPLETE


def test_judge_model_uses_separate_llm_client(monkeypatch: Any, tmp_path: Path) -> None:
    """配置了 judge_model 时，评估器用只改模型名的独立 LLM 客户端。"""
    store = SessionStore()
    session = store.create(tmp_path)
    session.set_goal("say done")

    class ModelAwareLLM:
        def __init__(self, model: str) -> None:
            self.model = model
            self.requests: list[list[dict[str, Any]]] = []

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            system = str(messages[0].get("content", ""))
            if "session title" in system:
                yield TextDelta("测试标题")
                yield TurnComplete(AssistantTurn(content="测试标题"))
                return
            self.requests.append(copy.deepcopy(messages))
            if "You evaluate whether" in system:
                yield TextDelta('{"verdict": "met", "reason": "ok"}')
                yield TurnComplete(AssistantTurn(content='{"verdict": "met", "reason": "ok"}'))
                return
            yield TextDelta("done")
            yield TurnComplete(AssistantTurn(content="done"))

        async def aclose(self) -> None:
            self.closed = True

    clients: dict[str, ModelAwareLLM] = {}

    def make_llm(settings: Settings) -> ModelAwareLLM:
        client = ModelAwareLLM(settings.model)
        clients[settings.model] = client
        return client

    monkeypatch.setattr(cli, "load_settings", lambda: _cli_settings(judge_model="judge-x"))
    monkeypatch.setattr(cli, "LLM", make_llm)

    result = CliRunner().invoke(
        cli.main,
        ["run", "--cwd", str(tmp_path), "--session", session.id, "说 done"],
    )

    assert result.exit_code == 0, result.output
    assert set(clients) == {"test-model", "judge-x"}
    assert len(clients["test-model"].requests) == 1  # 主模型只收到主对话请求
    assert len(clients["judge-x"].requests) == 1  # 评估请求只走 judge 模型
    assert "You evaluate whether" in str(clients["judge-x"].requests[0][0]["content"])
    reloaded = store.load(session.id)
    assert reloaded.goal is not None
    assert reloaded.goal.status is GoalStatus.COMPLETE


async def test_goal_check_command_decides_without_judge(tmp_path: Path) -> None:
    """H10.3：/goal --check：检查命令退出码决定达成与否，不调用评估模型。"""
    from xsgent.agent.goal import split_check_option

    assert split_check_option("测试全过 --check 'pytest -q'") == ("测试全过", "pytest -q")
    assert split_check_option("只有条件") == ("只有条件", None)

    session = Session(
        id="goal-check",
        created_at="2026-12-21T00:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState(),
    )
    session.set_goal("生成 done.flag", check_command="test -f done.flag")
    session.set_permission("danger-full-access")  # 测试环境没有沙箱后端
    main = ScriptedLLM(
        [
            _turn(tool_calls=[_write_call("w0", "other.txt")]),
            _turn(text="先写了别的"),
            _turn(tool_calls=[_write_call("w1", "done.flag")]),
            _turn(text="好了"),
        ]
    )
    agent = make_agent(
        llm=_llm(main),
        judge_llm=_llm(ScriptedLLM([])),  # 评估模型不应被调用
        registry=build_default_registry(tmp_path),
        approval_service=_no_approval(session),
    )
    assert await agent.run(session, "开始") == "好了"
    goal = session.goal
    assert goal is not None and goal.status.value == "complete"
    assert goal.rounds == 2 and "通过" in (goal.last_reason or "")
