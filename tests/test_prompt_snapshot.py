"""ADR 0032：会话级系统提示词冻结快照与增量提醒机制测试。"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from pydantic import SecretStr

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.loop import Agent, compose_system_prompt
from xsgent.agent.permissions import PermissionState
from xsgent.agent.session import Session, SessionStore
from xsgent.agent.stats import prompt_sections
from xsgent.agent.tools import build_default_registry
from xsgent.app import commands, turns
from xsgent.app.view.slash_menu import build_slash_menu_items
from xsgent.config import Settings
from xsgent.llm import (
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)
from xsgent.prompt import permission_prompt_text


class _ScriptedLLM:
    """记录每次请求 messages/tools 深拷贝的假模型。"""

    def __init__(self, responses: list[list[StreamEvent]]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.model_name = "test-model"
        self.api_kind = "chat"

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools) if tools is not None else None,
            }
        )
        events = self._responses.pop(0) if self._responses else [TurnComplete(AssistantTurn("ok"))]
        for event in events:
            yield event

    async def aclose(self) -> None:
        return None


def _llm(scripted: _ScriptedLLM) -> LLM:
    return cast(LLM, scripted)


def _deny_service(session: Session) -> ApprovalService:
    async def deny(request: ApprovalRequest) -> ApprovalOutcome:
        del request
        return ApprovalOutcome.REJECTED

    return ApprovalService(session, responders=[deny])


def _settings() -> Settings:
    return Settings(
        api_key=SecretStr("sk-test"),
        base_url="http://127.0.0.1:9/v1",
        model="test-model",
    )


def _set_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XSGENT_HOME", str(home))


def _msg_texts(session: Session, needle: str) -> list[str]:
    found: list[str] = []
    for message in session.messages:
        content = message.get("content")
        if isinstance(content, str) and needle in content:
            found.append(content)
    return found


# ---------------------------------------------------------------------------
# 1. 首轮冻结 + 跨轮 / 跨重启字节一致（含空快照与跳过 _prepare_instructions）
# ---------------------------------------------------------------------------


async def test_prompt_snapshots_freeze_across_edits_and_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首轮冻结指令/人设/环境/权限后，修改磁盘文件与跨 store.load() 均保持 messages[0] 字节一致。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _set_home(monkeypatch, home)

    (ws / "AGENTS.md").write_text("rules v1", encoding="utf-8")
    (home / "SOUL.md").write_text("soul v1", encoding="utf-8")
    (home / "USER.md").write_text("user v1", encoding="utf-8")

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    scripted = _ScriptedLLM(
        [
            [TurnComplete(AssistantTurn("r1"))],
            [TurnComplete(AssistantTurn("r2"))],
        ]
    )
    prepare_calls = 0

    async def _counting_prepare(self: Agent, sess: Session) -> None:
        nonlocal prepare_calls
        del sess
        prepare_calls += 1

    monkeypatch.setattr(Agent, "_prepare_instructions", _counting_prepare)

    agent1 = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(session),
    )
    await agent1.run(session, "first")
    first_sys = scripted.requests[0]["messages"][0]["content"]
    assert "rules v1" in first_sys
    assert "soul v1" in first_sys
    assert "user v1" in first_sys
    assert prepare_calls == 1

    # 磁盘文件全部改写并重新加载会话
    (ws / "AGENTS.md").write_text("rules v2 changed", encoding="utf-8")
    (home / "SOUL.md").write_text("soul v2 changed", encoding="utf-8")
    (home / "USER.md").write_text("user v2 changed", encoding="utf-8")
    reloaded = store.load(session.id)
    assert reloaded.instructions_snapshot is not None
    assert reloaded.persona_snapshot is not None
    assert reloaded.permission_prompt_snapshot is not None
    assert reloaded.notified_permission == ("workspace-write", "ask")

    agent2 = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(reloaded),
    )
    await agent2.run(reloaded, "second")
    second_sys = scripted.requests[1]["messages"][0]["content"]
    assert second_sys == first_sys
    assert "rules v2" not in second_sys
    assert "soul v2" not in second_sys
    assert "user v2" not in second_sys
    assert prepare_calls == 1

    log_text = store.path_for(session.id).read_text(encoding="utf-8")
    for event_type in (
        '"session/environment"',
        '"session/instructions"',
        '"session/persona"',
        '"session/permission_snapshot"',
    ):
        assert log_text.count(event_type) == 1
    assert log_text.count('"session/permission_notified"') == 0


async def test_incomplete_permission_snapshot_does_not_emit_spurious_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧/不完整的 session/permission_snapshot 缺 sandbox/approval 时，重放后不误发权限通知。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _set_home(monkeypatch, home)

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    store.append_event(
        session.id,
        {"type": "session/permission_snapshot", "note": "frozen permission body"},
        token=session.writer_token,
    )
    reloaded = store.load(session.id)
    assert reloaded.permission_prompt_snapshot == "frozen permission body"
    assert reloaded.notified_permission is None

    scripted = _ScriptedLLM([[TurnComplete(AssistantTurn("ok"))]])
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(reloaded),
    )
    await agent.run(reloaded, "hello")
    assert not _msg_texts(reloaded, "[系统权限变更]")


async def test_empty_snapshots_distinguish_frozen_empty_from_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无文件启动首轮冻结空串，中途新建 AGENTS.md / SOUL.md 不破坏缓存。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _set_home(monkeypatch, home)

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    scripted = _ScriptedLLM(
        [
            [TurnComplete(AssistantTurn("r1"))],
            [TurnComplete(AssistantTurn("r2"))],
        ]
    )
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(session),
    )
    await agent.run(session, "first")
    first_sys = scripted.requests[0]["messages"][0]["content"]
    assert session.persona_snapshot == ""
    assert session.instructions_snapshot == (str(ws), "")
    (ws / "AGENTS.md").write_text("newly created rules", encoding="utf-8")
    (home / "SOUL.md").write_text("newly created soul", encoding="utf-8")

    reloaded = store.load(session.id)
    assert reloaded.persona_snapshot == ""
    assert reloaded.instructions_snapshot == (str(ws), "")
    agent2 = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(reloaded),
    )
    await agent2.run(reloaded, "second")
    second_sys = scripted.requests[1]["messages"][0]["content"]
    assert second_sys == first_sys
    assert "newly created rules" not in second_sys
    assert "newly created soul" not in second_sys


# ---------------------------------------------------------------------------
# 2. 只读预览不污染会话快照
# ---------------------------------------------------------------------------


def test_readonly_preview_reflects_live_changes_without_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首轮前 compose_system_prompt 实时读取且不写入任何快照字段或 JSONL 事件。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    _set_home(monkeypatch, home)

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    registry = build_default_registry(ws)

    preview1 = compose_system_prompt(session, registry)
    assert "AGENTS.md first" in preview1
    assert session.environment_snapshot is None
    assert session.instructions_snapshot is None
    assert session.persona_snapshot is None
    assert session.permission_prompt_snapshot is None
    assert session.notified_permission is None

    (ws / "AGENTS.md").write_text("live preview rule", encoding="utf-8")
    (home / "SOUL.md").write_text("live preview soul", encoding="utf-8")
    preview2 = compose_system_prompt(session, registry)
    assert "live preview rule" in preview2
    assert "live preview soul" in preview2
    assert "session/instructions" not in store.path_for(session.id).read_text(encoding="utf-8")
    assert "session/persona" not in store.path_for(session.id).read_text(encoding="utf-8")
    assert "session/permission_snapshot" not in store.path_for(session.id).read_text(
        encoding="utf-8"
    )

    # 跨工作区预览不覆盖已冻结快照
    session.environment_snapshot = (str(ws), "\n\n# Environment\n- frozen-ws")
    session.instructions_snapshot = (str(ws), "\n\n# Project instructions\n- frozen-inst")
    other = tmp_path / "other"
    other.mkdir()
    (other / "AGENTS.md").write_text("other rule", encoding="utf-8")
    other_preview = compose_system_prompt(session, build_default_registry(other))
    assert "other rule" in other_preview
    assert f"Workspace root: {other}" in other_preview
    assert session.instructions_snapshot == (str(ws), "\n\n# Project instructions\n- frozen-inst")
    assert session.environment_snapshot == (str(ws), "\n\n# Environment\n- frozen-ws")


# ---------------------------------------------------------------------------
# 3. 多轮 /goal 自动续跑期间 messages[0] 字节不变
# ---------------------------------------------------------------------------


async def test_goal_multi_round_keeps_system_prompt_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多轮 /goal 续跑时 goal.rounds 与 total_tokens 增长，messages[0] 仍 100% 字节一致。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _set_home(monkeypatch, home)

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    session.set_goal("make feature pass", token_budget=50_000)

    main_llm = _ScriptedLLM(
        [
            [
                TurnComplete(
                    AssistantTurn(
                        "",
                        tool_calls=[ToolCall("c1", "list_dir", json.dumps({"path": "."}))],
                    ),
                    usage=TokenUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
                )
            ],
            [
                TurnComplete(
                    AssistantTurn("round 1 done"),
                    usage=TokenUsage(prompt_tokens=200, completion_tokens=50, total_tokens=250),
                )
            ],
            [
                TurnComplete(
                    AssistantTurn("round 2 done"),
                    usage=TokenUsage(prompt_tokens=500, completion_tokens=100, total_tokens=600),
                )
            ],
        ]
    )
    judge_llm = _ScriptedLLM(
        [
            [
                TextDelta('{"verdict":"not_met","reason":"need round 2"}'),
                TurnComplete(
                    AssistantTurn('{"verdict":"not_met","reason":"need round 2"}'),
                    usage=TokenUsage(prompt_tokens=80, completion_tokens=20, total_tokens=100),
                ),
            ],
            [
                TextDelta('{"verdict":"met","reason":"all done"}'),
                TurnComplete(
                    AssistantTurn('{"verdict":"met","reason":"all done"}'),
                    usage=TokenUsage(prompt_tokens=80, completion_tokens=20, total_tokens=100),
                ),
            ],
        ]
    )
    agent = make_agent(
        llm=_llm(main_llm),
        judge_llm=_llm(judge_llm),
        registry=build_default_registry(ws),
        approval_service=_deny_service(session),
        goal_max_rounds=5,
    )
    answer = await agent.run(session, "start goal")
    assert answer == "round 2 done"
    assert session.goal is not None and session.goal.rounds == 2
    assert session.usage.total_tokens == 1200

    prompts = [req["messages"][0]["content"] for req in main_llm.requests]
    assert len(prompts) == 3
    assert prompts[0] == prompts[1] == prompts[2]
    assert "Goal" in [title for title, _ in prompt_sections(prompts[0])]
    assert "evaluated rounds so far" not in prompts[0]
    assert "tokens used" not in prompts[0]

    # 动态轮次与预算仍由 continuation_message 在末尾用户消息提供
    round2_user = main_llm.requests[2]["messages"][-1]["content"]
    assert "Goal round: 2 of at most 5" in round2_user
    assert "tokens used: 500" in round2_user


# ---------------------------------------------------------------------------
# 4. 权限切换零前缀破坏 + 幂等增量通知 + READ_ONLY 运行时强拦截 + 插话去重
# ---------------------------------------------------------------------------


async def test_permission_switch_keeps_prefix_and_appends_idempotent_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """主会话切换 read-only ↔ workspace-write 时 messages[0] 与 tools 字节不变，末尾幂等通知。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _set_home(monkeypatch, home)

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    scripted = _ScriptedLLM([[TurnComplete(AssistantTurn(f"r{i}"))] for i in range(4)])

    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(session),
    )
    await agent.run(session, "turn 1")
    sys1 = scripted.requests[0]["messages"][0]["content"]
    tools1 = json.dumps(scripted.requests[0]["tools"], sort_keys=True)

    # 切到 read-only 并跑 turn 2
    session.set_permission("read-only")
    await agent.run(session, "turn 2")
    sys2 = scripted.requests[1]["messages"][0]["content"]
    tools2 = json.dumps(scripted.requests[1]["tools"], sort_keys=True)
    assert sys2 == sys1
    assert tools2 == tools1

    expected_ro = permission_prompt_text(session.permission, None, shell=True)
    notices_after_t2 = _msg_texts(session, "[系统通知] [系统权限变更]")
    assert len(notices_after_t2) == 1
    assert expected_ro in notices_after_t2[0]
    assert '"turn/permission_notice"' in store.path_for(session.id).read_text(encoding="utf-8")

    # 不切换再跑 turn 3：不重复追加
    await agent.run(session, "turn 3")
    notices_after_t3 = _msg_texts(session, "[系统通知] [系统权限变更]")
    assert len(notices_after_t3) == 1

    # 切回 workspace-write 并跑 turn 4
    session.set_permission("workspace-write")
    await agent.run(session, "turn 4")
    assert scripted.requests[3]["messages"][0]["content"] == sys1
    assert json.dumps(scripted.requests[3]["tools"], sort_keys=True) == tools1
    notices_after_t4 = _msg_texts(session, "[系统通知] [系统权限变更]")
    assert len(notices_after_t4) == 2
    expected_ww = permission_prompt_text(session.permission, None, shell=True)
    assert expected_ww in notices_after_t4[1]


async def test_read_only_runtime_branch_permissions_and_stable_schema(tmp_path: Path) -> None:
    """§4.5 + ADR 0032：READ_ONLY 下 Trunk 工具 Schema 不变，允许非 worktree 分支控制，拦写操作。"""
    main_ro = Session(
        id="main-ro",
        created_at="2026-12-25T10:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState.from_preset("read-only"),
        depth=0,
    )
    main_ww = Session(
        id="main-ww",
        created_at="2026-12-25T10:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState.from_preset("workspace-write"),
        depth=0,
    )
    child_session = Session(
        id="child-ro",
        created_at="2026-12-25T10:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState.from_preset("read-only"),
        depth=1,
    )
    agent = make_agent(
        llm=_llm(_ScriptedLLM([])),
        registry=build_default_registry(tmp_path),
        approval_service=_deny_service(main_ro),
    )
    ro_schemas = agent._turn_tools(main_ro)
    ww_schemas = agent._turn_tools(main_ww)
    assert json.dumps(ro_schemas, sort_keys=True) == json.dumps(ww_schemas, sort_keys=True)

    main_tools = {t["function"]["name"] for t in ro_schemas}
    assert {
        "branch_spawn",
        "branch_list",
        "branch_logs",
        "branch_send",
        "branch_wait",
        "branch_stop",
        "signal_emit",
        "facts_read",
        "worktree_apply",
        "worktree_rm",
    } <= main_tools

    child_tools = {t["function"]["name"] for t in agent._turn_tools(child_session)}
    assert "branch_spawn" not in child_tools
    assert "branch_send" not in child_tools
    assert "branch_stop" not in child_tools
    assert {"signal_emit", "facts_read"} <= child_tools

    # READ_ONLY 允许 branch_send / branch_stop / branch_spawn(isolation="none")
    send_res = await agent._run_branch_tool(
        ToolCall("c1", "branch_send", json.dumps({"branch_id": "missing", "text": "hi"})),
        main_ro,
    )
    stop_res = await agent._run_branch_tool(
        ToolCall("c2", "branch_stop", json.dumps({"branch_id": "missing"})),
        main_ro,
    )
    assert not send_res.startswith("错误：只读模式")
    assert "BRANCH_NOT_FOUND" in send_res
    assert not stop_res.startswith("错误：只读模式")
    assert "BRANCH_NOT_FOUND" in stop_res

    # READ_ONLY 强拦截 branch_spawn(isolation="worktree")、worktree_apply、worktree_rm
    wt_spawn_err = await agent._run_branch_tool(
        ToolCall(
            "c3",
            "branch_spawn",
            json.dumps(
                {
                    "description": "wt test",
                    "prompt": "edit",
                    "isolation": "worktree",
                }
            ),
        ),
        main_ro,
    )
    wt_apply_err = await agent._run_worktree_tool(
        ToolCall("c4", "worktree_apply", json.dumps({"worktree_id": "wt-1", "check_only": False})),
        main_ro,
    )
    wt_rm_err = await agent._run_worktree_tool(
        ToolCall("c5", "worktree_rm", json.dumps({"worktree_id": "wt-1"})),
        main_ro,
    )
    assert wt_spawn_err.startswith("错误：只读模式")
    assert wt_apply_err.startswith("错误：只读模式")
    assert wt_rm_err.startswith("错误：只读模式")
    await agent.aclose()


async def test_web_permission_interjection_prevents_duplicate_next_turn_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回合中通过系统权限插话通报后，下一回合不再重复追加 [系统通知] [系统权限变更]。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _set_home(monkeypatch, home)

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    queue: list[str] = []

    def take() -> list[str]:
        items = list(queue)
        queue.clear()
        return items

    scripted = _ScriptedLLM(
        [
            [
                TurnComplete(
                    AssistantTurn(
                        "",
                        tool_calls=[ToolCall("c1", "list_dir", json.dumps({"path": "."}))],
                    )
                )
            ],
            [TurnComplete(AssistantTurn("done t1"))],
            [TurnComplete(AssistantTurn("done t2"))],
        ]
    )
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(session),
        take_interjections=take,
    )
    # 回合 1 首步执行工具后模拟 Web 切换权限并注入系统权限插话
    orig_execute = agent._execute_tool_with_meta

    async def _execute_and_switch(call: Any, sess: Session, *args: Any, **kwargs: Any) -> Any:
        res = await orig_execute(call, sess, *args, **kwargs)
        sess.set_permission("read-only")
        queue.append("[系统权限变更] 我已把本会话权限切换为 read-only，立即生效；")
        return res

    monkeypatch.setattr(agent, "_execute_tool_with_meta", _execute_and_switch)
    await agent.run(session, "turn 1")
    assert session.notified_permission == ("read-only", "ask")

    await agent.run(session, "turn 2")
    assert len(_msg_texts(session, "[系统权限变更]")) == 1


# ---------------------------------------------------------------------------
# 5. 压缩与 /prompt reload 刷新快照 + 跨重启重放一致
# ---------------------------------------------------------------------------


async def test_manual_compaction_and_prompt_reload_refresh_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """手动压缩与 /prompt reload 均清空 5 项快照，跨重启重放一致且下轮刷新基线。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _set_home(monkeypatch, home)
    (ws / "AGENTS.md").write_text("rules v1", encoding="utf-8")
    (home / "SOUL.md").write_text("soul v1", encoding="utf-8")

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    scripted = _ScriptedLLM([[TurnComplete(AssistantTurn(f"r{i}"))] for i in range(3)])
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(session),
    )
    await agent.run(session, "turn 1")
    assert "rules v1" in scripted.requests[0]["messages"][0]["content"]

    # 改磁盘 + 切权限 + 手动压缩 -> 快照全清
    (ws / "AGENTS.md").write_text("rules v2", encoding="utf-8")
    (home / "SOUL.md").write_text("soul v2", encoding="utf-8")
    session.set_permission("read-only")
    session.set_compaction("summary", boundary=1, trigger="manual", replaced_messages=1)
    for field_name in (
        "environment_snapshot",
        "instructions_snapshot",
        "persona_snapshot",
        "permission_prompt_snapshot",
        "notified_permission",
    ):
        assert getattr(session, field_name) is None

    reloaded = store.load(session.id)
    for field_name in (
        "environment_snapshot",
        "instructions_snapshot",
        "persona_snapshot",
        "permission_prompt_snapshot",
        "notified_permission",
    ):
        assert getattr(reloaded, field_name) is None

    agent2 = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(reloaded),
    )
    await agent2.run(reloaded, "turn 2")
    sys2 = scripted.requests[1]["messages"][0]["content"]
    assert "rules v2" in sys2 and "soul v2" in sys2
    assert "sandbox=read-only" in sys2
    # 压缩后刷新基线，不应发出多余的权限变更通知
    assert not _msg_texts(reloaded, "[系统权限变更]")

    # 通过 /prompt reload 清空快照
    (ws / "AGENTS.md").write_text("rules v3", encoding="utf-8")
    (home / "SOUL.md").write_text("soul v3", encoding="utf-8")
    reloaded.set_permission("workspace-write")

    infos: list[str] = []

    class _Printer:
        def info(self, msg: str, **kwargs: Any) -> None:
            del kwargs
            infos.append(msg)

        def error(self, msg: str, **kwargs: Any) -> None:
            del kwargs
            infos.append(msg)

        def warning(self, msg: str, **kwargs: Any) -> None:
            del kwargs
            infos.append(msg)

        def notice(self, msg: str, **kwargs: Any) -> None:
            del kwargs
            infos.append(msg)

    reloaded, keep_going = await turns.handle_slash_command(
        "/prompt reload",
        settings=_settings(),
        session=reloaded,
        store=store,
        root=ws,
        renderer=cast(Any, _Printer()),
        provider=None,
    )
    assert keep_going is True
    assert any("清空" in line for line in infos)
    assert reloaded.instructions_snapshot is None
    assert '"session/prompt_snapshots_cleared"' in store.path_for(reloaded.id).read_text(
        encoding="utf-8"
    )

    # 跨重启验证清空事件重放正确
    after_reload = store.load(reloaded.id)
    assert after_reload.instructions_snapshot is None
    assert after_reload.persona_snapshot is None
    assert after_reload.permission_prompt_snapshot is None
    assert after_reload.notified_permission is None

    agent3 = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(ws),
        approval_service=_deny_service(after_reload),
    )
    await agent3.run(after_reload, "turn 3")
    sys3 = scripted.requests[2]["messages"][0]["content"]
    assert "rules v3" in sys3 and "soul v3" in sys3
    assert "sandbox=workspace-write" in sys3

    # 命令补全与未知子参数提示
    assert commands.candidates("/prompt ") == ["reload"]
    menu = build_slash_menu_items("/prompt ", _settings(), after_reload)
    assert any(item[1] == "reload" for item in menu)
    infos.clear()
    await turns.handle_slash_command(
        "/prompt bogus",
        settings=_settings(),
        session=after_reload,
        store=store,
        root=ws,
        renderer=cast(Any, _Printer()),
        provider=None,
    )
    assert any("用法" in line for line in infos)


async def test_in_turn_auto_compaction_refreshes_snapshots_and_preserves_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回合内自动压缩完成后立即刷新 4 份快照、保留 output_schema 与 swarm_note 并重发快照。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _set_home(monkeypatch, home)
    (ws / "AGENTS.md").write_text("rules v1", encoding="utf-8")

    store = SessionStore(tmp_path / "sessions")
    session = store.create(ws)
    # 预填多条较长消息，确保触发自动压缩
    for i in range(6):
        session.append_message({"role": "user", "content": f"u{i} " + ("x" * 200)})
        session.append_message({"role": "assistant", "content": f"a{i} " + ("y" * 200)})

    # 压缩摘要模型返回固定摘要
    compact_llm = _ScriptedLLM([[TurnComplete(AssistantTurn("compacted summary"))]])
    main_llm = _ScriptedLLM(
        [
            [
                TurnComplete(
                    AssistantTurn(
                        "",
                        tool_calls=[ToolCall("c1", "list_dir", json.dumps({"path": "."}))],
                    )
                )
            ],
            [TurnComplete(AssistantTurn('{"ok": true}'))],
        ]
    )
    prepare_calls = 0

    async def _counting_prepare(self: Agent, sess: Session) -> None:
        nonlocal prepare_calls
        del sess
        prepare_calls += 1

    monkeypatch.setattr(Agent, "_prepare_instructions", _counting_prepare)

    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    agent = make_agent(
        llm=_llm(main_llm),
        compact_llm=_llm(compact_llm),
        registry=build_default_registry(ws),
        approval_service=_deny_service(session),
        max_context_tokens=1500,
        compact_keep_tokens=200,
        output_schema=schema,
    )
    # 先用大上下文限制跑第一步？直接让它在第 2 步前自动压缩：
    # 用 monkeypatch 让 needs_auto_compaction 只在第 2 次调用返回 True，同时修改磁盘 AGENTS.md
    import xsgent.agent.round_phases as round_mod

    checks = 0

    def _compact_on_second(*args: Any, **kwargs: Any) -> bool:
        nonlocal checks
        checks += 1
        if checks == 2:
            (ws / "AGENTS.md").write_text("rules v2 after compact", encoding="utf-8")
            return True
        return False

    monkeypatch.setattr(round_mod, "needs_auto_compaction", _compact_on_second)
    await agent.run(session, "do work")

    assert len(main_llm.requests) == 2
    sys_before = main_llm.requests[0]["messages"][0]["content"]
    sys_after = main_llm.requests[1]["messages"][0]["content"]
    assert "rules v1" in sys_before
    assert "rules v2 after compact" in sys_after
    assert "# Structured output" in sys_after
    assert prepare_calls == 2
    assert store.path_for(session.id).read_text(encoding="utf-8").count('"context/snapshot"') >= 2
