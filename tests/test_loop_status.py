"""Agent 活动状态与每步模型用量事件的单元测试（不访问网络）。"""

from __future__ import annotations

import copy  # 深拷贝请求快照
import json  # 构造工具参数
from collections.abc import AsyncIterator  # 假 LLM 的返回类型
from pathlib import Path  # 临时工作目录类型
from typing import Any, cast  # Any=任意类型；cast=类型检查器断言

from _runtime_factories import make_agent

from xsgent.agent.approval import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalService,
)
from xsgent.agent.context import estimate_tokens  # 与下行估算对照
from xsgent.agent.permissions import PermissionState  # 默认权限
from xsgent.agent.session import Session  # 内存会话
from xsgent.agent.tools import build_default_registry  # 工具注册表
from xsgent.llm import (  # 流式事件与数据结构
    LLM,
    AssistantTurn,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)
from xsgent.status import StatusActivity, StatusPhase  # 任务活动与阶段


class ScriptedLLM:
    """按剧本依次返回预设事件序列的假 LLM；记录每次请求。"""

    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
        events = self._turns.pop(0)
        for event in events:
            yield event


def _llm(scripted: ScriptedLLM) -> LLM:
    """把假 LLM 转成 LLM 类型：只在类型检查时生效。"""
    return cast(LLM, scripted)


def _session(tmp_path: Path) -> Session:
    """造一个只存在于内存里的测试会话。"""
    return Session(
        id="test-session",
        created_at="2026-12-20T00:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState(),
    )


def _forbidden_service(session: Session) -> ApprovalService:
    """造一个不该被询问的审批服务：一旦被调用就测试失败。"""

    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        raise AssertionError("不应该触发审批")

    return ApprovalService(session, [respond])


class _FakeRenderer:
    """模拟实现了可选协议的渲染器，验证 Agent 对 on_status 宿主对象的自动探测。"""

    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def status(self, phase: StatusPhase, detail: str = "") -> None:
        self.events.append(("status", phase, detail))

    def activity(self, activity: StatusActivity, detail: str = "") -> None:
        self.events.append(("activity", activity, detail))

    def step_start(self, tokens_up: int = 0, *, estimated: bool = True) -> None:
        self.events.append(("step_start", tokens_up, estimated))

    def step_update(self, tokens_down: int = 0, *, estimated: bool = True) -> None:
        self.events.append(("step_update", tokens_down, estimated))

    def step_usage(self, usage: TokenUsage, elapsed: float) -> None:
        self.events.append(("step_usage", usage, elapsed))


async def test_model_step_emits_start_update_and_usage(tmp_path: Path) -> None:
    """一次模型请求依次触发思考活动、上行估算、流式下行估算与真实用量回调。"""
    usage = TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120)
    scripted = ScriptedLLM(
        [
            [
                ReasoningDelta("想"),
                TextDelta("hello"),
                TextDelta(" world"),
                TurnComplete(AssistantTurn(content="hello world"), usage=usage),
            ]
        ]
    )
    activities: list[tuple[StatusActivity, str]] = []
    starts: list[tuple[int, bool]] = []
    updates: list[tuple[int, bool]] = []
    usages: list[tuple[TokenUsage, float]] = []
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        on_activity=lambda activity, detail: activities.append((activity, detail)),
        on_step_start=lambda tokens_up, estimated: starts.append((tokens_up, estimated)),
        on_step_update=lambda tokens_down, estimated: updates.append((tokens_down, estimated)),
        on_step_usage=lambda usage, elapsed: usages.append((usage, elapsed)),
    )

    answer = await agent.run(session, "打个招呼")

    assert answer == "hello world"
    # 请求前：思考活动 + 估算上行 token（>0 且标记为估算）
    assert (StatusActivity.THINKING, "") in activities
    assert len(starts) == 1
    assert starts[0][0] > 0
    assert starts[0][1] is True
    # 首个正文增量到达后切到“生成中”
    assert activities.index((StatusActivity.THINKING, "")) < activities.index(
        (StatusActivity.RESPONDING, "")
    )
    # 流式期间：下行估算随字符累计递增，最终与 estimate_tokens 的启发式一致
    assert [value for value, _ in updates] == sorted(value for value, _ in updates)
    assert updates[-1][0] == estimate_tokens("想hello world")
    assert all(estimated is True for _, estimated in updates)
    # 结束后：真实用量与本步耗时（>=0）
    assert len(usages) == 1
    assert usages[0][0] == usage
    assert usages[0][1] >= 0.0


async def test_tool_call_emits_activity_from_arguments(tmp_path: Path) -> None:
    """工具调用前发出按工具名与参数生成的活动（read_file → 阅读中 + 相对路径）。"""
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    call = ToolCall(id="c1", name="read_file", arguments=json.dumps({"path": "a.txt"}))
    scripted = ScriptedLLM(
        [
            [
                TurnComplete(
                    AssistantTurn(content="", tool_calls=[call]),
                    usage=TokenUsage(prompt_tokens=10, completion_tokens=2, total_tokens=12),
                )
            ],
            [TurnComplete(AssistantTurn(content="读完了"), usage=None)],
        ]
    )
    activities: list[tuple[StatusActivity, str]] = []
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        on_activity=lambda activity, detail: activities.append((activity, detail)),
    )

    assert await agent.run(session, "读 a.txt") == "读完了"

    assert (StatusActivity.READING, "a.txt") in activities
    # 工具结束后回到思考，等待下一次模型请求
    assert activities[-1] == (StatusActivity.THINKING, "")


async def test_activity_and_step_callbacks_auto_bound_from_on_status_host(tmp_path: Path) -> None:
    """只传 on_status 时，Agent 自动探测宿主渲染器的 activity/step_* 可选方法。"""
    usage = TokenUsage(prompt_tokens=30, completion_tokens=5, total_tokens=35)
    scripted = ScriptedLLM(
        [
            [
                TextDelta("ok"),
                TurnComplete(AssistantTurn(content="ok"), usage=usage),
            ]
        ]
    )
    renderer = _FakeRenderer()
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        on_status=renderer.status,
    )

    assert await agent.run(session, "短回答") == "ok"

    kinds = [event[0] for event in renderer.events]
    assert "activity" in kinds
    assert "step_start" in kinds
    assert "step_update" in kinds
    assert "step_usage" in kinds
    # 渲染器的 step_start 带关键字参数 estimated=True，适配后应正常调用
    start_event = next(event for event in renderer.events if event[0] == "step_start")
    assert start_event[1] > 0
    assert start_event[2] is True


async def test_environment_survives_agent_and_session_reload(tmp_path: Path) -> None:
    from xsgent.agent.session import SessionStore

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    scripted = ScriptedLLM([[TurnComplete(AssistantTurn("ok"))] for _ in range(2)])
    for _ in range(2):
        agent = make_agent(
            llm=_llm(scripted),
            registry=build_default_registry(tmp_path),
            approval_service=_forbidden_service(session),
        )
        await agent.run(session, "测试环境")
        session = store.load(session.id)
        assert session.environment_snapshot and str(tmp_path) in session.environment_snapshot[1]
    assert scripted.requests[0]["messages"][0] == scripted.requests[1]["messages"][0]
    assert store.path_for(session.id).read_text().count('"session/environment"') == 1
    from xsgent.agent.loop import compose_system_prompt

    other = tmp_path / "other"
    other.mkdir()
    preview = compose_system_prompt(session, build_default_registry(other))
    assert f"Workspace root: {other}" in preview
    assert session.environment_snapshot and session.environment_snapshot[0] == str(tmp_path)
