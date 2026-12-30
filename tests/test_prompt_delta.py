"""设计 0020：冻结系统提示词后，项目指令与人设变更只追加到历史末尾。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent

from xsgent.agent import loop
from xsgent.agent.approval import ApprovalService
from xsgent.agent.instruction_cleaning import InstructionCleaning
from xsgent.agent.loop import Agent
from xsgent.agent.session import Session, SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TurnComplete
from xsgent.project_context import instruction_candidate_paths, stat_instruction_files


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.messages = copy.deepcopy(messages)
        yield TurnComplete(AssistantTurn("ok"))


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(home))
    root = tmp_path / "ws"
    root.mkdir()
    return root


async def _turn(
    ws: Path, session: Session, cleaning: InstructionCleaning | None = None
) -> list[dict[str, Any]]:
    # 与应用一致，每回合重建 Agent，只有 Session 能跨回合保留内存指纹。
    recorder = _Recorder()
    agent = make_agent(
        llm=cast(LLM, recorder),
        registry=build_default_registry(ws),
        approval_service=ApprovalService(session),
        instruction_cleaning=cleaning,
    )
    try:
        await agent.run(session, "继续")
    finally:
        await agent.aclose()
    assert recorder.messages[-1]["content"] == "继续"
    return recorder.messages


def _events(store: SessionStore, session: Session, kind: str) -> list[dict[str, Any]]:
    lines = store.path_for(session.id).read_text(encoding="utf-8").splitlines()
    return [event for line in lines if (event := json.loads(line))["type"] == kind]


async def test_incremental_diff_uses_last_notification_after_replay(ws: Path) -> None:
    store = SessionStore(ws.parent / "sessions")
    session = store.create(ws)
    rules, soul = ws / "AGENTS.md", ws.parent / "home" / "SOUL.md"
    base = "".join(f"固定条款 {i}\n" for i in range(80))
    for path in (rules, soul):
        path.write_text(base + "原内容", encoding="utf-8")
    first = await _turn(ws, session)
    assert not any("已更新]" in m["content"] for m in first[1:])
    for kind in ("instructions", "persona"):
        (frozen,) = _events(store, session, f"session/{kind}")
        assert frozen["sha256"] == hashlib.sha256(frozen["note"].encode()).hexdigest()
    for path in (rules, soul):
        path.write_text(base + "第一次修改", encoding="utf-8")
    second = await _turn(ws, session)
    assert second[0] == first[0]
    assert second[-3]["content"].startswith("[系统通知] [项目指令已更新]")
    assert second[-2]["content"].startswith("[系统通知] [人设已更新]")
    for msg in second[-3:-1]:
        assert msg["role"] == "user"
        assert "```diff\n--- previous\n+++ current" in msg["content"]
        assert "-原内容\n+第一次修改" in msg["content"]
    for kind in ("instructions", "persona"):
        (notice,) = _events(store, session, f"turn/{kind}_notice")
        (record,) = _events(store, session, f"session/{kind}_notified")
        assert notice["mode"] == "diff"
        assert notice["sha256"] == hashlib.sha256(record["note"].encode()).hexdigest()
        assert base in record["note"]

    restored = SessionStore(ws.parent / "sessions").load(session.id)
    third = await _turn(ws, restored)
    assert third[0] == first[0]
    assert sum("已更新]" in m["content"] for m in third[1:]) == 2
    for path in (rules, soul):
        path.write_text(base + "又改了一次内容", encoding="utf-8")
    fourth = await _turn(ws, restored)
    assert fourth[0] == first[0]
    for msg in fourth[-3:-1]:
        assert "-第一次修改\n+又改了一次内容" in msg["content"]


@pytest.mark.parametrize("git", [False, True])
async def test_create_and_remove_instructions_and_persona(ws: Path, git: bool) -> None:
    if git:
        (ws / ".git").mkdir()
    store = SessionStore(ws.parent / "sessions")
    session = store.create(ws)
    rules, profile = ws / "AGENTS.md", ws.parent / "home" / "USER.md"
    first = await _turn(ws, session)
    if not git:
        assert session.instructions_snapshot == (str(ws), "")
    assert session.persona_snapshot == ""
    rules.write_text("新增项目指令", encoding="utf-8")
    profile.write_text("用户偏好", encoding="utf-8")
    second = await _turn(ws, session)
    assert second[0] == first[0]
    assert "新增项目指令" in second[-3]["content"]
    assert "用户偏好" in second[-2]["content"]
    rules.unlink()
    profile.write_text("   ", encoding="utf-8")
    third = await _turn(ws, session)
    assert third[0] == first[0]
    assert all("已移除或清空" in msg["content"] for msg in third[-3:-1])
    assert session.notified_instructions_text == session.notified_persona_text == ""
    await _turn(ws, store.load(session.id))
    for kind in ("instructions", "persona"):
        events = _events(store, session, f"turn/{kind}_notice")
        assert [event["mode"] for event in events] == ["full", "cleared"]


async def test_fingerprints_skip_render_and_cleaning_and_touch_is_idempotent(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(ws.parent / "sessions")
    session = store.create(ws)
    cleaning = InstructionCleaning(threshold=500, model="test")
    rules, soul = ws / "XSGENT.md", ws.parent / "home" / "SOUL.md"
    for path in (rules, soul):
        path.write_text("不改正文", encoding="utf-8")
    await _turn(ws, session, cleaning)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("文件未变时不应重新清洗或读取正文")

    with monkeypatch.context() as patch:
        from xsgent.agent import prompt_assembly
        patch.setattr(prompt_assembly, "_project_note", unexpected)
        patch.setattr(loop, "persona_prompt_note", unexpected)
        patch.setattr(Agent, "_prepare_instructions", unexpected)
        await _turn(ws, session, cleaning)
    for path in (rules, soul):
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
    await _turn(ws, session, cleaning)
    assert not _events(store, session, "session/instructions_notified")
    assert not _events(store, session, "session/persona_notified")
    rules.write_text("新" * 1800, encoding="utf-8")
    calls = []

    async def prepare(agent: Agent, current: Session) -> None:
        calls.append(current.id)

    monkeypatch.setattr(Agent, "_prepare_instructions", prepare)
    messages = await _turn(ws, session, cleaning)
    assert calls == [session.id]
    assert "新" * 1800 in messages[-2]["content"]
    assert _events(store, session, "turn/instructions_notice")[0]["mode"] == "full"


@pytest.mark.parametrize("compact", [True, False])
async def test_reset_rebuilds_frozen_baseline_without_delta(ws: Path, compact: bool) -> None:
    store = SessionStore(ws.parent / "sessions")
    session = store.create(ws)
    await _turn(ws, session)
    (ws / "AGENTS.md").write_text("项目规则", encoding="utf-8")
    (ws.parent / "home" / "SOUL.md").write_text("新语气", encoding="utf-8")
    await _turn(ws, session)
    if compact:
        session.set_compaction("摘要", boundary=1, trigger="manual", replaced_messages=1)
    else:
        session.clear_prompt_snapshots(reason="manual")
    restored = store.load(session.id)
    for current in (session, restored):
        assert current.instructions_snapshot is current.persona_snapshot is None
        assert current.notified_instructions_hash is current.notified_persona_hash is None
        assert current.notified_instructions_text is current.notified_persona_text is None
        assert current.instructions_fp is current.persona_fp is None
    messages = await _turn(ws, restored)
    assert "项目规则" in messages[0]["content"]
    assert "新语气" in messages[0]["content"]
    for kind in ("instructions", "persona"):
        assert len(_events(store, session, f"session/{kind}_notified")) == 1


async def test_pre_delta_logs_restore_baseline_from_note(ws: Path) -> None:
    store = SessionStore(ws.parent / "sessions")
    session = store.create(ws)
    for kind in ("instructions", "persona"):
        session.record_telemetry(f"session/{kind}", {"workspace": str(ws), "note": ""})
    restored = store.load(session.id)
    empty = hashlib.sha256(b"").hexdigest()
    assert restored.notified_instructions_hash == restored.notified_persona_hash == empty
    await _turn(ws, restored)
    assert not _events(store, session, "session/instructions_notified")
    assert not _events(store, session, "session/persona_notified")


@pytest.mark.parametrize("depth,remote", [(1, None), (0, "ssh://host")])
async def test_child_and_remote_skip_monitoring(
    ws: Path, monkeypatch: pytest.MonkeyPatch, depth: int, remote: str | None
) -> None:
    session = SessionStore(ws.parent / "sessions").create(ws, depth=depth, remote=remote)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("子代理和远端工作区不应检查文件指纹")

    monkeypatch.setattr(loop, "stat_instruction_files", unexpected)
    monkeypatch.setattr(loop, "stat_persona_files", unexpected)
    first = await _turn(ws, session)
    (ws / "AGENTS.md").write_text("新规则", encoding="utf-8")
    second = await _turn(ws, session)
    assert first[0] == second[0]
    assert not any("已更新]" in m["content"] for m in second[1:])


async def test_deletion_keeps_global_rules_without_requesting_bootstrap(ws: Path) -> None:
    (ws / ".git").mkdir()
    (ws.parent / "home" / "AGENTS.md").write_text("全局规则", encoding="utf-8")
    rules = ws / "XSGENT.md"
    rules.write_text("仅仓库内生效", encoding="utf-8")
    session = SessionStore(ws.parent / "sessions").create(ws)
    await _turn(ws, session)
    rules.unlink()
    await _turn(ws, session)
    assert session.notified_instructions_text is not None
    assert "全局规则" in session.notified_instructions_text
    assert "仅仓库内生效" not in session.notified_instructions_text
    assert "# AGENTS.md first" not in session.notified_instructions_text


def test_candidate_order_in_nested_workspace(ws: Path) -> None:
    home = ws.parent / "home"
    (ws / ".git").mkdir()
    sub = ws / "pkg"
    sub.mkdir()
    paths = [
        home / "AGENTS.md",
        ws / "AGENTS.md",
        ws / "XSGENT.md",
        sub / "AGENTS.md",
        sub / "XSGENT.md",
    ]
    assert instruction_candidate_paths(sub) == paths
    assert not stat_instruction_files(sub).entries
    for path in paths:
        path.touch()
    assert [entry[0] for entry in stat_instruction_files(sub).entries] == list(map(str, paths))
