"""交互式提问（ask_user）Phase 1 测试：服务、工具校验、Agent 回路与遥测结算。"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import click
import pytest
from _runtime_factories import make_agent
from pydantic import ValidationError

from xsgent.agent.approval import ApprovalService
from xsgent.agent.ask import (
    MAX_CUSTOM_CHARS,
    AskOption,
    AskOutcome,
    AskRequest,
    AskResponder,
    AskResponse,
    AskService,
    normalize_response,
    terminal_ask_responder,
)
from xsgent.agent.ask_tool import (
    ASK_CANCELLED_RESULT,
    ASK_SKIPPED_RESULT,
    ASK_TOOL_DESCRIPTION,
    ASK_TOOL_NAME,
    ASK_UNAVAILABLE_RESULT,
    AskUserArgs,
    ask_tool_schema,
    build_ask_options,
    format_ask_result,
)
from xsgent.agent.loop import Agent
from xsgent.agent.session import Session, SessionError, SessionStore
from xsgent.agent.settlement import ToolBatchSettlement, ToolCallState
from xsgent.agent.telemetry import (
    ReasonCode,
    ToolExecMeta,
    ToolStatus,
    TurnAccumulator,
)
from xsgent.agent.tools import build_default_registry
from xsgent.llm import (
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)
from xsgent.status import (
    StatusActivity,
    StatusPhase,
    StatusTracker,
    activity_for_phase,
    activity_frames,
    activity_label,
    activity_static_glyph,
    phase_label,
    status_glyph,
    status_label,
)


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
    return cast(LLM, scripted)


def _turn(
    text: str = "",
    tool_calls: list[ToolCall] | None = None,
    *,
    usage: TokenUsage | None = None,
) -> list[StreamEvent]:
    """造一轮模型回复：文本（可选）+ 工具调用（可选）+ 用量（可选）。"""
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


def _session(tmp_path: Path, *, depth: int = 0) -> Session:
    """带临时存储的会话，方便检查审计与遥测事件。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.depth = depth
    return session


def _events(session: Session) -> list[dict[str, Any]]:
    """读取会话文件里的全部事件。"""
    assert session.path is not None
    return [
        json.loads(line)
        for line in session.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _options() -> tuple[AskOption, ...]:
    return (
        AskOption("o1", "沿用 MySQL", "改动最小", recommended=True),
        AskOption("o2", "迁移到 SQLite", "支持并发写"),
        AskOption("o3", "拆成按项目分文件", "便于共享"),
    )


def _request(options: tuple[AskOption, ...] | None = None, **kwargs: Any) -> AskRequest:
    return AskRequest(
        request_id="ask_test",
        session_id="s",
        options=options if options is not None else _options(),
        **kwargs,
    )


def _ask_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "question": "要把配置存储换成哪种方案？",
        "header": "配置存储",
        "options": [
            {
                "label": "沿用 ~/.xsgent/settings.json",
                "description": "改动最小，兼容现有用户",
                "recommended": True,
            },
            {"label": "迁移到 SQLite", "description": "支持多进程并发写"},
            {"label": "拆成按项目分文件", "description": "便于仓库内共享项目配置"},
        ],
    }
    args.update(overrides)
    return args


def _make_agent(
    tmp_path: Path,
    scripted: ScriptedLLM,
    session: Session,
    *,
    ask: AskService | None,
    on_status: Any = None,
    on_activity: Any = None,
) -> Agent:
    kwargs: dict[str, Any] = {}
    if on_status is not None:
        kwargs["on_status"] = on_status
    if on_activity is not None:
        kwargs["on_activity"] = on_activity
    return make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        ask_service=ask,
        **kwargs,
    )


# ---- AskService ------------------------------------------------------------


async def test_request_outside_turn_is_unavailable_without_events(tmp_path: Path) -> None:
    """回合没有打开时不询问、不写审计事件，直接返回 unavailable。"""
    session = _session(tmp_path)
    called: list[AskRequest] = []

    async def responder(request: AskRequest) -> AskResponse | None:
        called.append(request)
        return AskResponse(AskOutcome.SKIPPED)

    service = AskService(session, [responder])
    response = await service.request(_request())

    assert response.outcome is AskOutcome.UNAVAILABLE
    assert called == []
    assert not any(event.get("type", "").startswith("ask/") for event in _events(session))


async def test_responder_chain_passes_none_and_stops_on_answer(tmp_path: Path) -> None:
    """返回 None 的应答者不负责，继续询问下一个；第一个给出结果的占位。"""
    session = _session(tmp_path)
    seen: list[str] = []

    async def first(request: AskRequest) -> AskResponse | None:
        seen.append("first")
        return None

    async def second(request: AskRequest) -> AskResponse | None:
        seen.append("second")
        return AskResponse(AskOutcome.ANSWERED, option_id="o2")

    async def third(request: AskRequest) -> AskResponse | None:
        seen.append("third")
        return AskResponse(AskOutcome.SKIPPED)

    service = AskService(session, [first, second, third])
    service.begin_turn()
    response = await service.request(_request())

    assert response == AskResponse(AskOutcome.ANSWERED, option_id="o2")
    assert seen == ["first", "second"]


@pytest.mark.parametrize("failure", ["exception", "invalid_type", "invalid_option"])
async def test_responder_failure_is_unavailable(tmp_path: Path, failure: str) -> None:
    """应答者抛异常、返回非 AskResponse 或非法选项时 fail-closed 为 unavailable。"""
    session = _session(tmp_path)
    later_called: list[str] = []

    async def broken(request: AskRequest) -> Any:
        if failure == "exception":
            raise RuntimeError("boom")
        if failure == "invalid_type":
            return "answered"
        return AskResponse(AskOutcome.ANSWERED, option_id="o9")

    async def later(request: AskRequest) -> AskResponse:
        later_called.append("later")
        return AskResponse(AskOutcome.SKIPPED)

    service = AskService(session, [broken, later])
    service.begin_turn()
    response = await service.request(_request())

    assert response.outcome is AskOutcome.UNAVAILABLE
    assert later_called == []


async def test_answered_audit_pair_and_recommended_taken(tmp_path: Path) -> None:
    """ANSWERED 写配对的 asked/decided 审计，并记录是否采纳推荐项。"""
    session = _session(tmp_path)

    async def responder(request: AskRequest) -> AskResponse:
        return AskResponse(AskOutcome.ANSWERED, option_id="o1")

    service = AskService(session, [responder])
    service.begin_turn()
    request = service.create_request(
        call_id="c1",
        agent="main",
        header="配置存储",
        question="选哪个？",
        options=_options(),
    )
    response = await service.request(request)

    assert response == AskResponse(AskOutcome.ANSWERED, option_id="o1")
    events = _events(session)
    asked = [e for e in events if e["type"] == "ask/asked"]
    decided = [e for e in events if e["type"] == "ask/decided"]
    assert len(asked) == len(decided) == 1
    assert asked[0]["request_id"] == decided[0]["request_id"] == request.request_id
    assert asked[0]["call_id"] == "c1"
    assert asked[0]["agent"] == "main"
    assert asked[0]["header"] == "配置存储"
    assert asked[0]["question"] == "选哪个？"
    assert asked[0]["recommended_id"] == "o1"
    assert [item["id"] for item in asked[0]["options"]] == ["o1", "o2", "o3"]
    assert asked[0]["options"][0]["recommended"] is True
    assert decided[0]["outcome"] == "answered"
    assert decided[0]["option_id"] == "o1"
    assert decided[0]["is_custom"] is False
    assert decided[0]["recommended_taken"] is True
    assert isinstance(decided[0]["wait_ms"], int) and decided[0]["wait_ms"] >= 0
    # 审计事件不进入模型 transcript
    assert session.messages == []


async def test_non_recommended_choice_audited_as_not_taken(tmp_path: Path) -> None:
    """选中非推荐项时 recommended_taken 为 false。"""
    session = _session(tmp_path)

    async def responder(request: AskRequest) -> AskResponse:
        return AskResponse(AskOutcome.ANSWERED, option_id="o2")

    service = AskService(session, [responder])
    service.begin_turn()
    await service.request(_request())

    decided = [e for e in _events(session) if e["type"] == "ask/decided"]
    assert decided[-1]["option_id"] == "o2"
    assert decided[-1]["recommended_taken"] is False


async def test_normalize_custom_trims_truncates_and_rejects_invalid(tmp_path: Path) -> None:
    """CUSTOM 去空白并截断；空文本、未允许自定义或非法结果返回 None。"""
    request = _request()
    normalized = normalize_response(request, AskResponse(AskOutcome.CUSTOM, text="  hello  "))
    assert normalized == AskResponse(AskOutcome.CUSTOM, text="hello")

    long_text = "x" * (MAX_CUSTOM_CHARS + 20)
    normalized = normalize_response(request, AskResponse(AskOutcome.CUSTOM, text=long_text))
    assert normalized is not None
    assert normalized.text == "x" * MAX_CUSTOM_CHARS

    assert normalize_response(request, AskResponse(AskOutcome.CUSTOM, text="   ")) is None
    assert normalize_response(_request(), "not-a-response") is None
    assert (
        normalize_response(
            _request(allow_custom=False), AskResponse(AskOutcome.CUSTOM, text="hi")
        )
        is None
    )
    assert (
        normalize_response(_request(), AskResponse(AskOutcome.ANSWERED, option_id="o1"))
        == AskResponse(AskOutcome.ANSWERED, option_id="o1")
    )
    assert normalize_response(_request(), AskResponse(AskOutcome.ANSWERED, option_id="bad")) is None
    assert (
        normalize_response(_request(allow_skip=False), AskResponse(AskOutcome.SKIPPED)) is None
    )


async def test_skipped_audited(tmp_path: Path) -> None:
    """SKIPPED 原样返回并在审计里标记 skipped。"""
    session = _session(tmp_path)

    async def responder(request: AskRequest) -> AskResponse:
        return AskResponse(AskOutcome.SKIPPED)

    service = AskService(session, [responder])
    service.begin_turn()
    response = await service.request(_request())

    assert response.outcome is AskOutcome.SKIPPED
    decided = [e for e in _events(session) if e["type"] == "ask/decided"]
    assert decided[-1]["outcome"] == "skipped"
    assert decided[-1]["option_id"] is None
    assert decided[-1]["is_custom"] is False
    assert decided[-1]["recommended_taken"] is False


async def test_asked_audit_failure_does_not_block_dispatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """ask/asked 写失败只记日志，仍正常分发并写 decided。"""
    session = _session(tmp_path)
    original = session.append_audit_event

    def fail_asked(event: dict[str, Any]) -> None:
        if event.get("type") == "ask/asked":
            raise SessionError("disk full")
        original(event)

    monkeypatch.setattr(session, "append_audit_event", fail_asked)

    async def responder(request: AskRequest) -> AskResponse:
        return AskResponse(AskOutcome.ANSWERED, option_id="o2")

    service = AskService(session, [responder])
    service.begin_turn()
    response = await service.request(_request())

    assert response.outcome is AskOutcome.ANSWERED
    decided = [e for e in _events(session) if e["type"] == "ask/decided"]
    assert decided[-1]["outcome"] == "answered"


async def test_cancellation_writes_decided_cancelled(tmp_path: Path) -> None:
    """等待应答者时任务被取消：写 decided(cancelled) 后继续传播取消。"""
    session = _session(tmp_path)
    started = asyncio.Event()

    async def blocking(request: AskRequest) -> AskResponse:
        started.set()
        await asyncio.Event().wait()
        return AskResponse(AskOutcome.SKIPPED)

    service = AskService(session, [blocking])
    service.begin_turn()
    request = service.create_request(question="等我", options=_options())
    task = asyncio.create_task(service.request(request))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    decided = [e for e in _events(session) if e["type"] == "ask/decided"]
    assert decided[-1]["request_id"] == request.request_id
    assert decided[-1]["outcome"] == "cancelled"


async def test_child_shares_responders_and_dispatch_lock(tmp_path: Path) -> None:
    """child 为子会话创建独立回合窗口，但共用应答者与分发锁。"""
    session = _session(tmp_path)
    child_session = _session(tmp_path, depth=1)
    seen: list[str] = []

    async def responder(request: AskRequest) -> AskResponse:
        seen.append(request.session_id)
        return AskResponse(AskOutcome.SKIPPED)

    parent = AskService(session, [responder])
    child = parent.child(child_session)
    assert child._dispatch_lock is parent._dispatch_lock  # pyright: ignore[reportPrivateUsage]

    child.begin_turn()
    await child.request(child.create_request(question="子会话"))
    assert seen == [child_session.id]

    # 父服务没有打开回合，仍独自不可用
    assert (await parent.request(parent.create_request(question="父会话"))).outcome is (
        AskOutcome.UNAVAILABLE
    )


async def test_terminal_ask_responder_maps_inputs(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """终端应答者把编号/回车推荐/o 自定义/s 跳过映射成对应结果，中断走取消。"""
    prompts: list[str] = []

    def make_responder(script: list[Any]) -> tuple[AskResponder, AskRequest]:
        answers = iter(script)

        def fake_prompt(text: str, *args: Any, **kwargs: Any) -> Any:
            prompts.append(text)
            value = next(answers)
            if isinstance(value, BaseException):
                raise value
            return value

        monkeypatch.setattr(click, "prompt", fake_prompt)
        monkeypatch.setattr(click, "echo", lambda *args, **kwargs: None)
        return terminal_ask_responder(), _request()

    responder, request = make_responder(["2"])
    assert await responder(request) == AskResponse(AskOutcome.ANSWERED, option_id="o2")

    responder, request = make_responder([""])
    assert await responder(request) == AskResponse(AskOutcome.ANSWERED, option_id="o1")

    responder, request = make_responder(["o", "  用 SQLite  "])
    assert await responder(request) == AskResponse(AskOutcome.CUSTOM, text="用 SQLite")

    responder, request = make_responder(["s"])
    assert await responder(request) == AskResponse(AskOutcome.SKIPPED)

    responder, request = make_responder(["bad", "3"])
    assert await responder(request) == AskResponse(AskOutcome.ANSWERED, option_id="o3")

    responder, request = make_responder([KeyboardInterrupt()])
    cancelled = await responder(request)
    assert cancelled is not None and cancelled.outcome is AskOutcome.CANCELLED

    # click.prompt 捕获 Ctrl+C 后会 raise click.Abort() from None，__context__ 为 KeyboardInterrupt
    def fake_ctrl_c_prompt(text: str, *args: Any, **kwargs: Any) -> Any:
        try:
            raise KeyboardInterrupt()
        except KeyboardInterrupt:
            raise click.Abort() from None

    monkeypatch.setattr(click, "prompt", fake_ctrl_c_prompt)
    ctrl_c = await terminal_ask_responder()(_request())
    assert ctrl_c is not None and ctrl_c.outcome is AskOutcome.CANCELLED

    responder, request = make_responder([click.Abort()])
    aborted = await responder(request)
    assert aborted is not None and aborted.outcome is AskOutcome.UNAVAILABLE
    assert prompts


# ---- ask_tool 参数校验、schema 与结果文本 ----------------------------------


def _as_validation_error(payload: dict[str, Any]) -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        AskUserArgs.model_validate(payload)
    return exc_info.value


def test_ask_user_args_rejects_option_count_outside_3_to_4() -> None:
    """2 个或 5 个选项都校验失败。"""
    base = _ask_args()
    two = dict(base, options=base["options"][:2])
    five = dict(
        base,
        options=[
            *base["options"],
            {"label": "第四个选项"},
            {"label": "第五个选项"},
        ],
    )
    _as_validation_error(two)
    _as_validation_error(five)


def test_ask_user_args_rejects_multiple_recommended_and_duplicate_labels() -> None:
    """两个推荐项或 casefold 后重复的 label 都失败。"""
    base = _ask_args()
    options = copy.deepcopy(base["options"])
    options[1]["recommended"] = True
    exc = _as_validation_error(dict(base, options=options))
    assert "至多一个选项可以标为推荐项" in str(exc)

    duplicate = copy.deepcopy(base["options"])
    duplicate[1]["label"] = duplicate[0]["label"].upper()
    exc = _as_validation_error(dict(base, options=duplicate))
    assert "选项标签不能重复" in str(exc)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("question", "   "),
        ("question", "长" * 501),
        ("header", "标" * 13),
        ("options", [{"label": "  "}, {"label": "B"}, {"label": "C"}]),
        ("options", [{"label": "长" * 41}, {"label": "B"}, {"label": "C"}]),
        (
            "options",
            [
                {"label": "A", "description": "说" * 201},
                {"label": "B"},
                {"label": "C"},
            ],
        ),
    ],
)
def test_ask_user_args_rejects_overlong_or_empty_fields(
    field: str, value: Any
) -> None:
    """question/header/label/description 为空或超长时校验失败。"""
    _as_validation_error(_ask_args(**{field: value}))


def test_ask_tool_schema_and_build_ask_options() -> None:
    """schema 使用 ask_user 名称/描述/参数模型，选项 id 由宿主按序生成 o1..o4。"""
    schema = ask_tool_schema()
    function = cast(dict[str, Any], schema["function"])
    assert function["name"] == ASK_TOOL_NAME == "ask_user"
    assert function["description"] == ASK_TOOL_DESCRIPTION
    assert function["parameters"] == AskUserArgs.model_json_schema()

    args = AskUserArgs.model_validate(_ask_args())
    options = build_ask_options(args)
    assert [option.id for option in options] == ["o1", "o2", "o3"]
    assert options[0].label == "沿用 ~/.xsgent/settings.json"
    assert options[0].description == "改动最小，兼容现有用户"
    assert options[0].recommended is True
    assert options[1].recommended is False


def test_format_ask_result_variants() -> None:
    """五种结果按固定格式返回：推荐前缀、描述换行、自定义、跳过、不可用与取消。"""
    request = _request(
        (
            AskOption("o1", "沿用", "改动最小", recommended=True),
            AskOption("o2", "迁移"),
            AskOption("o3", "拆分", "便于共享"),
        )
    )

    assert (
        format_ask_result(request, AskResponse(AskOutcome.ANSWERED, option_id="o1"))
        == "用户选择了推荐项：沿用\n改动最小"
    )
    assert (
        format_ask_result(request, AskResponse(AskOutcome.ANSWERED, option_id="o2"))
        == "用户选择了：迁移"
    )
    assert (
        format_ask_result(request, AskResponse(AskOutcome.ANSWERED, option_id="o3"))
        == "用户选择了：拆分\n便于共享"
    )
    assert (
        format_ask_result(request, AskResponse(AskOutcome.CUSTOM, text="用 SQLite"))
        == "用户选择了自定义回答：用 SQLite"
    )
    assert format_ask_result(request, AskResponse(AskOutcome.SKIPPED)) == ASK_SKIPPED_RESULT
    assert format_ask_result(request, AskResponse(AskOutcome.UNAVAILABLE)) == (
        ASK_UNAVAILABLE_RESULT
    )
    assert format_ask_result(request, AskResponse(AskOutcome.CANCELLED)) == ASK_CANCELLED_RESULT


# ---- Agent 回路集成 --------------------------------------------------------


async def test_agent_ask_user_answers_and_continues_same_turn(tmp_path: Path) -> None:
    """模型调用 ask_user，用户选中 o2；结果作为工具结果回传并继续产出最终回答。"""
    call = ToolCall(
        id="c1",
        name=ASK_TOOL_NAME,
        arguments=json.dumps(_ask_args(), ensure_ascii=False),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="按你的选择继续。")])
    session = _session(tmp_path)
    requests: list[AskRequest] = []

    async def responder(request: AskRequest) -> AskResponse:
        requests.append(request)
        return AskResponse(AskOutcome.ANSWERED, option_id="o2")

    statuses: list[tuple[StatusPhase, str]] = []
    agent = _make_agent(
        tmp_path,
        scripted,
        session,
        ask=AskService(session, [responder]),
        on_status=lambda phase, detail: statuses.append((phase, detail)),
    )

    answer = await agent.run(session, "帮我定方案")

    assert answer == "按你的选择继续。"
    assert len(requests) == 1
    request = requests[0]
    assert request.call_id == "c1"
    assert request.header == "配置存储"
    assert request.question == "要把配置存储换成哪种方案？"
    assert [option.id for option in request.options] == ["o1", "o2", "o3"]
    assert [option.recommended for option in request.options] == [True, False, False]

    # 首轮 tools schema 含 ask_user；第二轮请求里 tool 结果为选中文本
    tool_names = [tool["function"]["name"] for tool in scripted.requests[0]["tools"]]
    assert ASK_TOOL_NAME in tool_names
    tool_messages = [m for m in scripted.requests[1]["messages"] if m["role"] == "tool"]
    assert tool_messages[-1]["content"] == "用户选择了：迁移到 SQLite\n支持多进程并发写"

    # 审计配对且推荐采纳标记正确
    events = _events(session)
    asked = [e for e in events if e["type"] == "ask/asked"]
    decided = [e for e in events if e["type"] == "ask/decided"]
    assert asked[-1]["request_id"] == decided[-1]["request_id"] == request.request_id
    assert asked[-1]["recommended_id"] == "o1"
    assert decided[-1]["outcome"] == "answered"
    assert decided[-1]["option_id"] == "o2"
    assert decided[-1]["recommended_taken"] is False

    # 状态回调出现等待回答
    assert (StatusPhase.AWAITING_USER, ASK_TOOL_NAME) in statuses


async def test_agent_ask_user_skip_and_unavailable_results(tmp_path: Path) -> None:
    """跳过返回跳过提示；没有任何应答者时返回不可用提示。"""
    call = ToolCall(
        id="c1",
        name=ASK_TOOL_NAME,
        arguments=json.dumps(_ask_args(), ensure_ascii=False),
    )

    async def skipper(request: AskRequest) -> AskResponse:
        return AskResponse(AskOutcome.SKIPPED)

    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="我按默认继续。")])
    session = _session(tmp_path)
    agent = _make_agent(tmp_path, scripted, session, ask=AskService(session, [skipper]))
    assert await agent.run(session, "问我") == "我按默认继续。"
    tool_messages = [m for m in session.messages if m["role"] == "tool"]
    assert tool_messages[-1]["content"] == ASK_SKIPPED_RESULT

    scripted2 = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="自行决定。")])
    session2 = _session(tmp_path)
    agent2 = _make_agent(tmp_path, scripted2, session2, ask=AskService(session2, []))
    assert await agent2.run(session2, "问我") == "自行决定。"
    tool_messages2 = [m for m in session2.messages if m["role"] == "tool"]
    assert tool_messages2[-1]["content"] == ASK_UNAVAILABLE_RESULT


async def test_agent_subagent_cannot_see_or_call_ask_user(tmp_path: Path) -> None:
    """depth>0 的子会话看不到 ask_user schema，强行调用返回子代理拒绝文本。"""
    session = _session(tmp_path, depth=1)
    main_session = _session(tmp_path / "main")
    scripted = ScriptedLLM([_turn(text="不会真正请求")])

    async def responder(request: AskRequest) -> AskResponse:
        raise AssertionError("子代理不应该触发提问")

    agent = _make_agent(tmp_path, scripted, session, ask=AskService(session, [responder]))
    child_tools = [tool["function"]["name"] for tool in agent._turn_tools(session)]
    assert ASK_TOOL_NAME not in child_tools
    main_tools = [tool["function"]["name"] for tool in agent._turn_tools(main_session)]
    assert ASK_TOOL_NAME in main_tools

    call = ToolCall(
        id="c1",
        name=ASK_TOOL_NAME,
        arguments=json.dumps(_ask_args(), ensure_ascii=False),
    )
    result = await agent._execute_tool(call, session)
    assert result == "错误：子代理不能向用户提问"


async def test_agent_ask_limit_three_per_turn(tmp_path: Path) -> None:
    """同一回合第 4 次调用 ask_user 不再弹窗，返回上限错误文本。"""
    calls = [
        ToolCall(
            id=f"c{index}",
            name=ASK_TOOL_NAME,
            arguments=json.dumps(_ask_args(question=f"第 {index} 个问题？"), ensure_ascii=False),
        )
        for index in range(1, 5)
    ]
    scripted = ScriptedLLM([_turn(tool_calls=[call]) for call in calls] + [_turn(text="继续。")])
    session = _session(tmp_path)
    asked: list[AskRequest] = []

    async def responder(request: AskRequest) -> AskResponse:
        asked.append(request)
        return AskResponse(AskOutcome.SKIPPED)

    agent = _make_agent(tmp_path, scripted, session, ask=AskService(session, [responder]))
    assert await agent.run(session, "连续提问") == "继续。"

    assert len(asked) == 3
    results = [str(m["content"]) for m in session.messages if m["role"] == "tool"]
    assert results[:3] == [ASK_SKIPPED_RESULT] * 3
    assert "上限" in results[3]
    asked_events = [e for e in _events(session) if e["type"] == "ask/asked"]
    assert len(asked_events) == 3


async def test_ask_bridge_reserves_count_before_wait_and_does_not_refund_cancel(
    tmp_path: Path,
) -> None:
    """PR-2: count ownership stays with Agent, including queued/cancelled requests."""
    session = _session(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def responder(request: AskRequest) -> AskResponse:
        del request
        started.set()
        await release.wait()
        return AskResponse(AskOutcome.SKIPPED)

    service = AskService(session, [responder])
    service.begin_turn()
    agent = _make_agent(tmp_path, ScriptedLLM([]), session, ask=service)

    def call(index: int) -> ToolCall:
        return ToolCall(f"ask{index}", ASK_TOOL_NAME, json.dumps(_ask_args()))

    tasks = [
        asyncio.create_task(agent._run_ask_user_tool(call(index), session))
        for index in range(1, 4)
    ]
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        # All three calls reserve synchronously before the dispatch lock.
        await asyncio.sleep(0)
        assert agent._asks_in_turn == 3
        assert "上限" in await agent._run_ask_user_tool(call(4), session)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert agent._asks_in_turn == 3
        assert "上限" in await agent._run_ask_user_tool(call(5), session)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        service.end_turn()
        await agent.aclose()


async def test_agent_ask_cancellation_settles_pending_as_aborted(tmp_path: Path) -> None:
    """等待回答时取消回合：写 cancelled 审计，批次结算把 ask_pending 记为 aborted。"""
    call = ToolCall(
        id="c1",
        name=ASK_TOOL_NAME,
        arguments=json.dumps(_ask_args(), ensure_ascii=False),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call])])
    session = _session(tmp_path)
    started = asyncio.Event()

    async def blocking(request: AskRequest) -> AskResponse:
        started.set()
        await asyncio.Event().wait()
        return AskResponse(AskOutcome.SKIPPED)

    agent = _make_agent(tmp_path, scripted, session, ask=AskService(session, [blocking]))
    task = asyncio.create_task(agent.run(session, "问我"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    events = _events(session)
    decided = [e for e in events if e["type"] == "ask/decided"]
    assert decided[-1]["outcome"] == "cancelled"
    settled = [e for e in events if e["type"] == "tool/batch_settled"]
    assert settled
    assert "c1" in settled[-1]["aborted_call_ids"]
    assert settled[-1]["by_state"].get("aborted") == 1


async def test_agent_ask_wait_ms_recorded_and_excluded_from_exec(tmp_path: Path) -> None:
    """等待回答的耗时记入 ask_wait_ms，并从工具 exec_ms 与回合 active 中扣除。"""
    call = ToolCall(
        id="c1",
        name=ASK_TOOL_NAME,
        arguments=json.dumps(_ask_args(), ensure_ascii=False),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="好了。")])
    session = _session(tmp_path)

    async def slow(request: AskRequest) -> AskResponse:
        await asyncio.sleep(0.03)
        return AskResponse(AskOutcome.ANSWERED, option_id="o1")

    agent = _make_agent(tmp_path, scripted, session, ask=AskService(session, [slow]))
    assert await agent.run(session, "等我想想") == "好了。"

    events = _events(session)
    tool_event = next(e for e in events if e["type"] == "tool/executed")
    assert tool_event["ask_wait_ms"] >= 20
    assert tool_event["exec_ms"] + tool_event["ask_wait_ms"] <= tool_event["duration_ms"] + 5
    assert tool_event["status"] == ToolStatus.OK.value
    assert tool_event["reason_code"] == ReasonCode.OK.value

    turn_event = next(e for e in events if e["type"] == "turn/completed")
    assert turn_event["counts"]["asks_asked"] == 1
    assert turn_event["timing_ms"]["ask_wait"] >= 20
    assert turn_event["timing_ms"]["tool_wall"] <= turn_event["timing_ms"]["active"]
    assert turn_event["timing_ms"]["tool_wall"] < turn_event["timing_ms"]["ask_wait"]
    assert turn_event["timing_ms"]["active"] == max(
        0,
        turn_event["timing_ms"]["wall"]
        - turn_event["timing_ms"]["approval_wait"]
        - turn_event["timing_ms"]["ask_wait"],
    )


# ---- 遥测、结算与状态纯函数 ------------------------------------------------


def test_turn_accumulator_ask_wait_and_counts() -> None:
    """timing_dict 同时扣除审批与提问等待，counts_dict 包含 asks_asked。"""
    acc = TurnAccumulator(
        turn_id="t",
        trigger="user",
        agent="main",
        model=None,
        reasoning_effort=None,
    )
    acc.approval_wait_ms = 100
    acc.ask_wait_ms = 200
    acc.asks_asked = 2

    timing = acc.timing_dict(wall_ms=1000)
    assert timing["approval_wait"] == 100
    assert timing["ask_wait"] == 200
    assert timing["active"] == 700
    assert acc.counts_dict()["asks_asked"] == 2

    capped = TurnAccumulator(
        turn_id="t2",
        trigger="user",
        agent="main",
        model=None,
        reasoning_effort=None,
    )
    capped.approval_wait_ms = 100
    capped.ask_wait_ms = 500
    capped_timing = capped.timing_dict(wall_ms=250)
    assert capped_timing["ask_wait"] == 150
    assert capped_timing["active"] == 0


def test_reason_codes_and_meta_ask_wait_exist() -> None:
    """新增 ReasonCode 与 ToolExecMeta.ask_wait_ms 字段可用。"""
    assert ReasonCode.ASK_SKIPPED.value == "ASK_SKIPPED"
    assert ReasonCode.ASK_CANCELLED.value == "ASK_CANCELLED"
    assert ReasonCode.ASK_UNAVAILABLE.value == "ASK_UNAVAILABLE"
    assert ReasonCode.ASK_LIMIT.value == "ASK_LIMIT"
    meta = ToolExecMeta()
    assert meta.ask_wait_ms == 0


def test_settlement_ask_pending_settles_as_aborted() -> None:
    """未完成的 ask_pending 在取消结算中记为 aborted。"""
    call = ToolCall(id="c1", name=ASK_TOOL_NAME, arguments="{}")
    settlement = ToolBatchSettlement([call])
    settlement.mark_ask_pending(0)
    settled = settlement.settle_cancelled()
    assert settled[0][2] is ToolCallState.ABORTED
    assert settlement.summary()["aborted_call_ids"] == ["c1"]


def test_status_awaiting_user_labels_glyph_and_pause() -> None:
    """等待回答阶段标签、图标、映射齐全，并像审批一样冻结计时。"""

    class Clock:
        def __init__(self) -> None:
            self.value = 0.0

        def __call__(self) -> float:
            return self.value

    clock = Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    clock.value += 1
    tracker.enter(StatusPhase.AWAITING_USER, ASK_TOOL_NAME)
    snapshot = tracker.snapshot()
    assert snapshot.paused is True
    assert snapshot.phase is StatusPhase.AWAITING_USER
    assert snapshot.turn_elapsed == 1.0
    assert status_label(snapshot) == f"等待回答 {ASK_TOOL_NAME}"
    assert phase_label(StatusPhase.AWAITING_USER, ASK_TOOL_NAME) == (
        f"等待回答 {ASK_TOOL_NAME}"
    )
    assert activity_label(StatusActivity.AWAITING_USER, ASK_TOOL_NAME) == (
        f"等待回答 {ASK_TOOL_NAME}"
    )
    assert activity_for_phase(StatusPhase.AWAITING_USER) is StatusActivity.AWAITING_USER
    assert activity_frames(StatusActivity.AWAITING_USER) == ("❓",)
    assert activity_static_glyph(StatusActivity.AWAITING_USER) == "❓"
    assert status_glyph(snapshot, 0) == "❓"
    assert status_glyph(snapshot, 0, unicode=False) == "|"

    clock.value += 30
    assert tracker.snapshot().turn_elapsed == 1.0  # 等待回答期间不计时
    tracker.enter(StatusPhase.TOOL_RUNNING, ASK_TOOL_NAME)
    resumed = tracker.snapshot()
    assert resumed.paused is False
    clock.value += 1
    assert tracker.snapshot().turn_elapsed == 2.0
