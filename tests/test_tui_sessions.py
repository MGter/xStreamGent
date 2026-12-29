"""TUI 会话管理、并发门控与问答弹窗测试。"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from _tui_helpers import (
    _approval_turn,
    _ask_turn,
    _gated_turn,
    _make_app,
    _plain,
    _sample_ask_request,
    _settings,
    _until,
    _wait_for_ask_screen,
    _wait_for_screen,
    _wait_idle,
)
from pydantic import SecretStr
from textual import events
from textual.widgets import Button, Input, OptionList, SelectionList, Static, TabbedContent

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import AskOutcome, AskResponse
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session, SessionStore
from xsgent.config import Settings
from xsgent.llm import TokenUsage
from xsgent.tui import app as tui_app
from xsgent.tui import explorer as explorer_module
from xsgent.tui.app import XsgentApp
from xsgent.tui.preferences import (
    load_tui_settings,
)
from xsgent.tui.provider_settings import ProvidersEditor
from xsgent.tui.screens import (
    ApprovalScreen,
    AskScreen,
    MessageMenu,
    SettingsScreen,
)
from xsgent.tui.widgets import (
    AssistantMessage,
    PromptInput,
    SystemLine,
    ToolResultBlock,
    UserMessage,
    WelcomeBanner,
)


async def test_input_queues_while_current_session_runs(monkeypatch: Any, tmp_path: Path) -> None:
    """当前会话在跑时继续输入：普通消息默认进入暂存区（不自动插话，本轮正常结束后自动提交）；
    在暂存区点 ↑ 可立即直接插入，✎ 可在结束前放回编辑；Ctrl+C 中断保留暂存内容不自动发送。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    gates = {"one": asyncio.Event(), "two": asyncio.Event(), "three": asyncio.Event()}
    log: list[str] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _gated_turn(gates, log))

    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        for text in ("one", "edit-me", "two"):
            prompt.value = text
            await pilot.press("enter")
            await pilot.pause()
        view = app._view  # pyright: ignore[reportPrivateUsage]
        assert [item.text for item in view.staged] == ["edit-me", "two"]
        assert not view.interjections and not view.queue and log == ["start:one"]
        staged_bar = app.query_one(tui_app.StagedBar)
        assert staged_bar.display

        # 运行中可把第一条放回输入框编辑（模拟 ✎ 按钮），剩余「two」留在暂存区
        staged_bar.post_message(tui_app.StagedBar.Triggered(view.staged[0].id, "take"))
        await pilot.pause()
        assert [item.text for item in view.staged] == ["two"] and prompt.value == "edit-me"
        prompt.value = ""

        # 本轮正常结束：暂存区「two」自动提交执行
        gates["one"].set()
        await _until(pilot, lambda: "start:two" in log)
        assert not view.staged
        gates["two"].set()
        await _until(pilot, lambda: "end:two" in log and not app._busy)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()

        # 运行中：暂存一条并点 ↑ 直接插入，再暂存一条后按 Ctrl+C 中断（保留暂存不自动发送）
        prompt.value = "three"
        await pilot.press("enter")
        await _until(pilot, lambda: "start:three" in log)
        prompt.value = "inject-me"
        await pilot.press("enter")
        await pilot.pause()
        staged_bar.post_message(tui_app.StagedBar.Triggered(view.staged[0].id, "inject"))
        await pilot.pause()
        assert list(view.interjections) == ["inject-me"] and not view.staged

        prompt.value = "keep-me"
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("ctrl+c")
        await _until(pilot, lambda: not app._busy)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause(0.1)
        assert not view.queue and not view.interjections
        assert [item.text for item in view.staged] == ["keep-me"]


async def test_background_approval_waits_for_user(monkeypatch: Any, tmp_path: Path) -> None:
    """后台会话需要审批时不打断当前会话；切过去才弹窗，结果交回后台回合。"""
    app, first = _make_app(monkeypatch, tmp_path)
    outcomes: list[ApprovalOutcome] = []
    approval_turn = _approval_turn(outcomes)
    gate = asyncio.Event()

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        await gate.wait()  # 等用户切走以后再请求审批
        await approval_turn(*args, **kwargs)

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "write"
        await pilot.press("enter")
        await pilot.pause()
        await app.new_session()
        await pilot.pause()
        gate.set()
        view = app._views[first.id]  # pyright: ignore[reportPrivateUsage]
        await _until(pilot, lambda: bool(view.approvals))
        assert not isinstance(app.screen, ApprovalScreen)  # 不打断当前会话
        badge = view.badge()
        assert badge is not None and "待审批" in badge[0]

        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        screen = await _wait_for_screen(app, pilot)
        assert screen is app.screen
        await pilot.press("y")
        await _until(pilot, lambda: not app.any_task_running)
        assert outcomes == [ApprovalOutcome.ALLOWED_ONCE] and not view.approvals


async def test_operations_are_logged_with_session_ids(monkeypatch: Any, tmp_path: Path) -> None:
    """提交、任务开始/结束、切换、改名都写进日志，并带上会话 id，方便按会话排查。"""
    from xsgent.logs import load_log_config, setup_logging

    app, first = _make_app(monkeypatch, tmp_path)
    setup_logging(load_log_config(env={}))
    gates: dict[str, asyncio.Event] = {}
    log_calls: list[str] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _gated_turn(gates, log_calls))
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "hello"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await app.new_session()
        second = app.session
        await pilot.press("alt+s")
        await pilot.pause()
        listing = app.query_one("#sessions", OptionList)
        listing.highlighted = listing.get_option_index(first.id)
        await pilot.press("r")
        app.screen.query_one(Input).value = "新名字"
        await pilot.press("enter")
        await pilot.pause()

    text = (tmp_path / "xsgent-home" / "logs" / "xsgent.log").read_text(encoding="utf8")
    assert f"提交输入 session={first.id} 提问 5字" in text
    assert f"任务开始 session={first.id}" in text
    assert f"任务结束 session={first.id} 状态=done" in text
    assert f"切换会话 {first.id} → {second.id}" in text
    assert f"会话改名 session={first.id}" in text and "'新名字'" in text
    assert "动作 explore('sessions')" in text
    assert "hello" not in text.split("提交输入", 1)[1].split("\n", 1)[0]  # info 级不记全文


async def test_settings_model_dropdown_fetches_list(monkeypatch: Any, tmp_path: Path) -> None:
    """设置页从 /models 获取模型：下拉选择写入输入框；获取失败时提示手动输入。"""
    from conftest import FakeModelsClient
    from textual.widgets import Select

    from xsgent import model_catalog

    calls: list[str] = []

    def make(
        settings: Settings, base_url: str, proxy: str | None, **kwargs: Any
    ) -> FakeModelsClient:
        calls.append(base_url)
        return FakeModelsClient(None if "broken" in base_url else ["model-x", "test-model"])

    monkeypatch.setattr(model_catalog, "_client", make)
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("alt+p")
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        pick = screen.query_one("#model-pick", Select)
        await _until(pilot, lambda: len(pick._options) > 2)  # pyright: ignore[reportPrivateUsage]
        assert calls == ["http://test.example/v1"]
        assert pick.value == "test-model"  # 当前模型在列表里时自动选中
        assert "2 个可选模型" in _plain(screen.query_one("#models-status", Static))

        pick.value = "model-x"
        await pilot.pause()
        assert screen.query_one("#model", Input).value == "model-x"
        judge = screen.query_one("#judge-pick", Select)
        judge.value = "test-model"
        await pilot.pause()
        assert screen.query_one("#judge-model", Input).value == "test-model"

        screen.query_one("#base-url", Input).value = "http://broken.test/v1"
        await pilot.click("#refresh-models")
        await _until(
            pilot, lambda: "获取模型列表失败" in _plain(screen.query_one("#models-status", Static))
        )
        await pilot.press("ctrl+s")
        await pilot.pause()
        saved = load_tui_settings(_settings())
        assert saved.model == "model-x" and saved.judge_model == "test-model"


async def test_settings_identity_tab_saves_globally(monkeypatch: Any, tmp_path: Path) -> None:
    """身份页：名字写入 identity.json 并作用于当前会话与欢迎卡片；人设写入 SOUL.md / USER.md。"""
    from textual.widgets import TextArea

    from xsgent import persona

    app, session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        assert "欢迎使用 xSgent" in _plain(app.query_one(WelcomeBanner))
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-identity"
        await pilot.pause()
        screen.query_one("#user-name", Input).value = "MGter"
        screen.query_one("#soul", TextArea).text = "Be terse."
        screen.query_one("#user-md", TextArea).text = "Prefers Chinese."
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsScreen)

        assert persona.load_identity() == {"user_name": "MGter", "agent_name": "xSgent"}
        assert persona.read_text(persona.soul_path()) == "Be terse.\n"
        assert persona.read_text(persona.user_profile_path()) == "Prefers Chinese.\n"
        assert session.user_name == "MGter"
        assert "你好，MGter" in _plain(app.query_one(WelcomeBanner))

        await app.new_session()  # 新会话沿用全局名称
        await pilot.pause()
        assert app._session.user_name == "MGter"


async def test_name_command_saves_globally(monkeypatch: Any, tmp_path: Path) -> None:
    """/name 保存全局默认，不重启也作用于之后的新会话。"""
    from xsgent import persona

    app, session = _make_app(monkeypatch, tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one(PromptInput).value = "/name user MGter"
        await pilot.press("enter")
        for _ in range(50):
            await pilot.pause(0.02)
            if app._settings.user_name == "MGter":
                break
        assert session.user_name == "MGter"
        assert persona.load_identity() == {"user_name": "MGter"}
        await app.new_session()
        await pilot.pause()
        assert app._session.id != session.id
        assert app._session.user_name == "MGter"


async def test_message_context_menu_copy_quote_and_fork(monkeypatch: Any, tmp_path: Path) -> None:
    """右键消息：复制、引用到输入框；从助手回复/用户提问处分支出新会话。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    store = SessionStore()
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "第一问"})
    session.append_message({"role": "assistant", "content": "第一答"})
    session.append_message({"role": "user", "content": "第二问"})
    session.append_message({"role": "assistant", "content": "第二答"})
    app = XsgentApp(settings=_settings(), root=tmp_path, store=store, session=session, resumed=True)
    copied: list[str] = []
    monkeypatch.delenv("TMUX", raising=False)  # 走 OSC 52 分支，别碰真实 tmux
    monkeypatch.setattr(app, "copy_to_clipboard", copied.append)

    async def choose(widget: Any, action: str) -> None:
        await pilot.click(widget, button=3)
        await pilot.pause()
        assert isinstance(app.screen, MessageMenu)
        menu = app.screen.query_one(OptionList)
        menu.highlighted = menu.get_option_index(action)
        await pilot.press("enter")
        await pilot.pause()

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        first_answer = next(iter(app.query(AssistantMessage)))
        await choose(first_answer, "copy")
        assert copied == ["第一答"]
        await choose(first_answer, "quote")
        assert app.query_one(PromptInput).value == "「第一答」 "
        app.query_one(PromptInput).value = ""

        await choose(first_answer, "fork")
        await _until(pilot, lambda: app.session.id != session.id)
        fork = app.session
        assert [m["content"] for m in fork.messages] == ["第一问", "第一答"]  # type: ignore[typeddict-item]
        assert len(session.messages) == 4  # 原会话不受影响
        view_scroll = app._view.scroll  # pyright: ignore[reportPrivateUsage]
        assert view_scroll is not None
        assert [w.text for w in view_scroll.query(AssistantMessage)] == ["第一答"]

        await app._activate_session(session, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        second_question = next(w for w in app.query(UserMessage) if w.text == "第二问")
        await choose(second_question, "fork")
        await _until(pilot, lambda: app.session.id not in (session.id, fork.id))
        assert [m["content"] for m in app.session.messages] == ["第一问", "第一答"]  # type: ignore[typeddict-item]
        assert app.query_one(PromptInput).value == "第二问"


async def test_message_menu_left_click_fallbacks(monkeypatch: Any, tmp_path: Path) -> None:
    """右键被终端截走时的兜底：单击助手名称行、双击任意消息都能弹出菜单。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    store = SessionStore()
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "问题"})
    session.append_message({"role": "assistant", "content": "回答"})
    app = XsgentApp(settings=_settings(), root=tmp_path, store=store, session=session, resumed=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        answer = app.query_one(AssistantMessage)
        await pilot.click(answer.query_one(".assistant-name"))
        await pilot.pause()
        assert isinstance(app.screen, MessageMenu) and app.screen.kind == "assistant"
        await pilot.press("escape")
        await pilot.pause()

        question = app.query_one(UserMessage)
        await pilot.click(question)  # 单击用户消息不弹菜单
        await pilot.pause()
        assert not isinstance(app.screen, MessageMenu)
        await pilot.click(question, times=2)
        await pilot.pause()
        assert isinstance(app.screen, MessageMenu) and app.screen.kind == "user"


def test_copy_inside_tmux_uses_buffer_not_osc52(monkeypatch: Any, tmp_path: Path) -> None:
    """tmux 里复制写 tmux 缓冲区，不发 OSC 52（外层终端不认会黑屏）。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    monkeypatch.setenv("TMUX", "/tmp/fake,1,0")
    monkeypatch.setattr(tui_app.shutil, "which", lambda name: "/usr/bin/tmux")
    calls: list[tuple[list[str], bytes]] = []

    def fake_run(args: list[str], **kwargs: Any) -> Any:
        calls.append((args, kwargs["input"]))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(tui_app.subprocess, "run", fake_run)
    osc: list[str] = []
    monkeypatch.setattr(app, "copy_to_clipboard", osc.append)
    message = app._copy_text("回答")  # pyright: ignore[reportPrivateUsage]
    assert calls == [(["/usr/bin/tmux", "load-buffer", "-"], "回答".encode())]
    assert osc == [] and app.clipboard == "回答" and "tmux" in message


async def test_next_question_suggestions(monkeypatch: Any, tmp_path: Path) -> None:
    """回答结束后生成下一问建议：Tab 循环填入、点击填入；设置里关掉后不再生成。"""
    from textual.widgets import Select, Switch

    from xsgent.agent import suggest
    from xsgent.tui.widgets import SuggestionBar

    app, _ = _make_app(monkeypatch, tmp_path)
    calls: list[str] = []

    async def fake_turn(settings: Settings, question: str, *args: Any, **kwargs: Any) -> None:
        args[2].finish()

    async def fake_suggest(settings: Settings, session: Session) -> list[str]:
        calls.append(session.id)
        return ["跑测试", "写文档", "提交代码"]

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)
    monkeypatch.setattr(suggest, "suggest_followups", fake_suggest)
    async with app.run_test(size=(110, 34)) as pilot:
        bar = app.query_one(SuggestionBar)
        prompt = app.query_one("#prompt", PromptInput)
        assert not bar.display
        prompt.value = "/help"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert calls == [] and not bar.display  # 斜杠命令不生成建议

        prompt.value = "hi"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await _until(pilot, lambda: bar.suggestions == ["跑测试", "写文档", "提交代码"])
        assert bar.display and "写文档" in _plain(bar)
        await pilot.press("tab")
        assert prompt.value == "跑测试"
        await pilot.press("tab")
        assert prompt.value == "写文档"
        prompt.value = ""
        await pilot.click(SuggestionBar, offset=(10, 2))
        assert prompt.value == "提交代码"

        await pilot.press("enter")  # 提交后旧建议立即清掉
        await pilot.pause()
        await _wait_idle(app, pilot)
        await _until(pilot, lambda: len(calls) == 2 and bar.display)

        await pilot.press("alt+p")
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-chat"
        await pilot.pause()
        switch = screen.query_one("#suggest-next", Switch)
        assert switch.value
        count = screen.query_one("#suggest-count", Select)
        assert count.value == "3"
        count.value = "5"
        switch.value = False
        await pilot.press("ctrl+s")
        await pilot.pause()
        saved = load_tui_settings(_settings())
        assert not saved.suggest_next and saved.suggest_count == 5
        assert not bar.display
        prompt.value = "again"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert len(calls) == 2 and not bar.display


def test_editor_command_prefers_visual_then_editor(monkeypatch: Any) -> None:
    monkeypatch.setattr(explorer_module.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("VISUAL", "nvim -u NONE")
    monkeypatch.setenv("EDITOR", "nano")
    assert explorer_module._editor_command() == ["nvim", "-u", "NONE"]  # pyright: ignore[reportPrivateUsage]
    monkeypatch.delenv("VISUAL")
    assert explorer_module._editor_command() == ["nano"]  # pyright: ignore[reportPrivateUsage]
    monkeypatch.delenv("EDITOR")
    assert explorer_module._editor_command() == ["vim"]  # pyright: ignore[reportPrivateUsage]


async def test_new_session_mounts_folded_system_prompt(monkeypatch: Any, tmp_path: Path) -> None:
    """新会话开头有一条折叠的系统提示词，点击后展开全文。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause(0.3)
        lines = [w for w in app.query(SystemLine) if "系统提示词（" in _plain(w)]
        assert len(lines) == 1
        line = lines[0]
        assert "You are" not in _plain(line)  # 默认折叠，只显示首行
        line.on_click(cast(Any, SimpleNamespace(stop=lambda: None)))
        await pilot.pause()
        assert "You are" in _plain(line)


async def test_resumed_session_has_no_prompt_block(monkeypatch: Any, tmp_path: Path) -> None:
    app, _session = _make_app(monkeypatch, tmp_path, resumed=True)
    async with app.run_test(size=(160, 50)) as pilot:
        await pilot.pause(0.3)
        assert not [w for w in app.query(SystemLine) if "系统提示词（" in _plain(w)]


async def test_settings_feature_tabs_save_experts_hooks_skills(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """设置页的专家 / Skills / Hooks 分页：编辑后 Ctrl+S 写入各自的文件。"""
    from textual.widgets import Switch

    from xsgent.extensions import features as feat
    from xsgent.tui.feature_settings import ExpertsEditor, HooksEditor

    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(140, 44)) as pilot:
        await pilot.click("#settings")
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        tabs = screen.query_one(TabbedContent)

        tabs.active = "tab-experts"
        await pilot.pause()
        experts = screen.query_one(ExpertsEditor)
        assert any(item.name == "av-expert" for item in experts.items)
        screen.query_one("#expert-add", Button).press()
        await pilot.pause()
        screen.query_one("#expert-name", Input).value = "dsp"
        screen.query_one("#expert-title", Input).value = "DSP 专家"
        skills_box = screen.query_one("#expert-skills", SelectionList)
        assert skills_box.selected == []  # 新专家还没选 skill
        screen.query_one("#expert-skill-filter", Input).value = "ffm"  # 筛选后只剩 ffmpeg
        await pilot.pause()
        assert skills_box.option_count == 1
        skills_box.select("ffmpeg")
        screen.query_one("#expert-skill-filter", Input).value = "cpp"  # 换个筛选词，已选的不丢
        await pilot.pause()

        tabs.active = "tab-hooks"
        await pilot.pause()
        screen.query_one("#hook-add", Button).press()
        await pilot.pause()
        screen.query_one("#hook-command", Input).value = "true"
        screen.query_one("#hook-matcher", Input).value = "run_command"
        assert screen.query_one(HooksEditor).items

        tabs.active = "tab-skills"
        await pilot.pause()
        names = [skill.name for skill in feat.discover_skills(tmp_path)]
        screen.query_one(f"#skill-{names.index('cpp-build')}", Switch).value = False

        await pilot.press("ctrl+s")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsScreen)

    experts = feat.load_experts()
    assert experts["dsp"].title == "DSP 专家" and experts["dsp"].skills == ("ffmpeg",)
    hooks = feat.load_hooks()
    assert hooks[0].command == "true" and hooks[0].matcher == "run_command"
    assert "cpp-build" not in [s.name for s in feat.load_features(tmp_path).skills]


async def test_blank_session_is_deleted_when_switching_away(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """新建会话后什么都没输入就切走：会话文件删除、列表里消失；留了草稿的保留。"""
    app, first = _make_app(monkeypatch, tmp_path)
    first.append_message({"role": "user", "content": "hi"})
    store = app._store  # pyright: ignore[reportPrivateUsage]
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        await app.new_session()
        blank = app.session
        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        assert not store.path_for(blank.id).exists()
        assert blank.id not in app._views  # pyright: ignore[reportPrivateUsage]
        assert store.path_for(first.id).exists()

        await app.new_session()
        drafted = app.session
        app.query_one("#prompt", PromptInput).value = "还没发出去的话"
        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        assert store.path_for(drafted.id).exists()


async def test_welcome_banner_is_pinned_above_transcript(monkeypatch: Any, tmp_path: Path) -> None:
    """会话状态卡固定在对话区顶部（不在滚动区里），切换会话时就地刷新为新会话。"""
    app, first = _make_app(monkeypatch, tmp_path)
    first.append_message({"role": "user", "content": "hi"})
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        banner = app.query_one(WelcomeBanner)
        assert banner.parent is app.query_one("#chat")
        assert not list(app.query_one("#transcript").query(WelcomeBanner))
        assert banner.region.height == 1 and first.id in _plain(banner)  # 有对话时收成一行
        await app.new_session()
        await pilot.pause()
        assert banner.region.height > 1
        assert app.query_one(WelcomeBanner) is banner
        assert app.session.id in _plain(banner)


async def test_prompt_accepts_multiline_paste_and_grows_to_five_lines(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """输入框：粘贴多行原样保留，Ctrl+J 换行，Enter 整段发送；高度随内容增长、最多 5 行。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    sent: list[str] = []

    async def fake_turn(
        settings: Settings, question: str, registry: Any, session: Session, renderer: Any, **_: Any
    ) -> None:
        sent.append(question)
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.focus()
        assert prompt.size.height == 1
        app.post_message(events.Paste("第一行\n第二行"))  # 同真实粘贴：先到 App 再转给焦点
        await pilot.pause()
        assert prompt.value == "第一行\n第二行" and prompt.size.height == 2
        await pilot.press("ctrl+j", "x")
        await pilot.pause()
        assert prompt.value == "第一行\n第二行\nx"
        prompt.value = "\n".join(str(i) for i in range(9))
        await pilot.pause()
        assert prompt.size.height == 5  # 超过 5 行在框内滚动
        prompt.value = "第一行\n第二行"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        assert sent == ["第一行\n第二行"] and prompt.value == ""

        # 行尾一个反斜杠再回车是续行（所有终端都能用）；成对的反斜杠照常发送
        prompt.value = "续行\\"
        await pilot.press("enter")
        await pilot.pause()
        assert prompt.value == "续行\n" and len(sent) == 1
        await pilot.press("a", "alt+enter", "b")  # 终端发 ESC CR 时现在认成 alt+enter
        await pilot.pause()
        assert prompt.value == "续行\na\nb"
        await prompt._on_key(events.Key("shift+\r", None))  # xterm modifyOtherKeys 的 Shift+Enter
        assert prompt.value == "续行\na\nb\n"
        prompt.value = "路径 C:\\\\"
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        assert sent[-1] == "路径 C:\\\\" and prompt.value == ""


async def test_prompt_arrows_move_between_lines_before_browsing_history(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """多行输入时 ↑/↓ 先在行间移动光标，到了第一行/最后一行才切换历史。"""
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.focus()
        prompt.remember("旧问题")
        prompt.value = "a\nb"
        await pilot.press("up")
        assert prompt.value == "a\nb" and prompt.cursor_location[0] == 0
        await pilot.press("up")
        assert prompt.value == "旧问题"
        await pilot.press("down")
        assert prompt.value == "a\nb"


async def test_panel_close_button_hides_panel(monkeypatch: Any, tmp_path: Path) -> None:
    """每个打开的面板右上角有 ✕，点击即关闭该面板；面板关闭后 ✕ 也隐藏。"""
    from xsgent.tui.widgets import PanelCloseButton

    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await pilot.press("alt+e")
        files = app.query_one("#files")
        button = next(b for b in app.query(PanelCloseButton) if b.panel == "files")
        await _until(pilot, lambda: button.display and button.region.width == 3)
        assert button.region.y == files.region.y  # 压在面板顶边框上
        assert button.region.right == files.region.right - 2
        await pilot.click(offset=(button.region.x + 1, button.region.y))
        await pilot.pause()
        assert not files.display
        await _until(pilot, lambda: not button.display)
        chat_button = next(b for b in app.query(PanelCloseButton) if b.panel == "chat")
        assert chat_button.display  # 对话面板仍开着，它的 ✕ 还在


async def test_external_write_is_synced_and_explained(monkeypatch: Any, tmp_path: Path) -> None:
    """别处（Web / 另一个 TUI）往当前会话写了消息：TUI 同步、重画对话区并说明是谁改的。"""
    app, session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        other = app._store.load(session.id)  # pyright: ignore[reportPrivateUsage]
        other.append_message({"role": "user", "content": "网页上问的"})
        await app._check_external()  # pyright: ignore[reportPrivateUsage]
        await _wait_idle(app, pilot)
        await pilot.pause()
        assert [m.get("content") for m in session.messages] == ["网页上问的"]
        assert any("网页上问的" in _plain(w) for w in app.query(UserMessage))
        notes = [_plain(w) for w in app.query(SystemLine)]
        assert any("别处有更新" in n and "追加了 1 条消息" in n for n in notes)


async def test_scrolled_up_transcript_is_not_dragged_down(monkeypatch: Any, tmp_path: Path) -> None:
    """往上翻看时新消息不把视图拽回底部，底部出现“回到最新”并计数；Ctrl+End 回到最新。"""
    from xsgent.tui.widgets import JumpToLatest, TranscriptScroll

    app, _session = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        scroll = app.query_one(TranscriptScroll)
        for index in range(40):
            await app.mount_message(SystemLine(f"第 {index} 行"))
        bar = app.query_one(JumpToLatest)
        # scroll_to_end schedules an after-refresh callback. A single pause
        # need not finish layout under parallel CI load; await the condition.
        await _until(pilot, lambda: scroll.is_vertical_scroll_end and not bar.display)
        assert scroll.is_vertical_scroll_end and not bar.display

        scroll.scroll_home(animate=False)
        await _until(pilot, lambda: scroll.scroll_y == 0 and not scroll.following)
        await app.mount_message(SystemLine("新来的"))
        await app.mount_message(SystemLine("又一条"))
        await pilot.pause()
        assert scroll.scroll_y == 0
        assert bar.display and bar.unseen == 2

        await pilot.press("ctrl+end")
        await _until(pilot, lambda: scroll.is_vertical_scroll_end and not bar.display)
        assert scroll.is_vertical_scroll_end and not bar.display


async def test_settings_provider_tab_adds_ui_source_without_leaking_key(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """模型来源页新增界面来源并保存：只写 providers.json 的 ui 来源，密钥不出现在界面文本。"""
    from textual.widgets import Select, TabbedContent

    from xsgent import model_catalog
    from xsgent.app import providers as provider_service
    from xsgent.config import load_saved_providers

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        tabs = screen.query_one(TabbedContent)
        tabs.active = "tab-providers"
        await pilot.pause()
        add = screen.query_one("#provider-add", Button)
        add.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(add)
        await pilot.pause()
        screen.query_one("#provider-id", Input).value = "relay"
        screen.query_one("#provider-name", Input).value = "中转"
        screen.query_one("#provider-api", Select).value = "openai-chat"
        screen.query_one("#provider-base-url", Input).value = "https://relay.example/v1"
        screen.query_one("#provider-key", Input).value = "ui-secret-key"
        await pilot.pause()
        visible = "\n".join(_plain(w) for w in screen.query(Static))
        assert "ui-secret-key" not in visible
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        saved = load_tui_settings(_settings())
        assert [p.id for p in saved.providers] == ["relay"]
        relay = saved.providers[0]
        assert relay.api == "openai-chat" and relay.base_url == "https://relay.example/v1"
        assert relay.api_key is not None and relay.api_key.get_secret_value() == "ui-secret-key"
        on_disk = load_saved_providers()
        assert [p.id for p in on_disk] == ["relay"]
        assert "ui-secret-key" in (tmp_path / "xsgent-home" / "providers.json").read_text()
        assert "ui-secret-key" not in (tmp_path / "xsgent-home" / "tui-settings.json").read_text()
        assert provider_service.provider_rows(saved)[1]["id"] == "relay"


async def test_settings_provider_blank_key_keeps_saved_and_config_source_readonly(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """已有密钥留空沿用；config.toml 来源只读，不被覆盖也不写入 providers.json。"""
    from textual.widgets import Select, Static

    from xsgent import model_catalog
    from xsgent.config import ProviderConfig, load_saved_providers, save_providers

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    app, _ = _make_app(monkeypatch, tmp_path)
    base = _settings().model_copy(
        update={
            "providers": (
                ProviderConfig(
                    id="filed",
                    api="openai-chat",
                    base_url="https://filed.example/v1",
                    api_key=SecretStr("filed-key"),
                    source="config",
                ),
            )
        }
    )
    provider_service = __import__("xsgent.app.providers", fromlist=["providers"])
    managed = provider_service.parse_providers(
        [
            {
                "id": "relay",
                "name": "",
                "api": "openai-chat",
                "baseUrl": "https://relay.example/v1",
                "apiKey": "old-secret",
                "apiKeyEnv": "",
                "models": "",
                "maxTokens": "",
                "enabled": True,
            }
        ],
        base.providers,
    )
    save_providers(managed)
    app._base_settings = provider_service.apply_providers(base, managed)  # pyright: ignore[reportPrivateUsage]
    app._settings = app._base_settings  # pyright: ignore[reportPrivateUsage]
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one("#providers-editor", ProvidersEditor).reset(app._base_settings)  # pyright: ignore[reportPrivateUsage]
        await pilot.pause()
        # merge_providers 把 config.toml 来源排在前面：filed（config）在 0，relay（ui）在 1
        listing = screen.query_one("#provider-list", OptionList)
        labels = [str(option.prompt) for option in listing.options]
        listing.highlighted = next(i for i, label in enumerate(labels) if "relay" in label)
        await pilot.pause()
        assert screen.query_one("#provider-key", Input).value == ""
        hint = _plain(screen.query_one("#provider-key-hint", Static))
        assert "已保存" in hint or "留空" in hint
        screen.query_one("#provider-name", Input).value = "改过的中转"
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        saved = load_tui_settings(app._base_settings)  # pyright: ignore[reportPrivateUsage]
        relay = next(p for p in saved.providers if p.id == "relay")
        assert relay.name == "改过的中转"
        assert relay.api_key is not None and relay.api_key.get_secret_value() == "old-secret"
        filed = next(p for p in saved.providers if p.id == "filed")
        assert filed.source == "config" and filed.base_url == "https://filed.example/v1"
        on_disk = load_saved_providers()
        assert [p.id for p in on_disk] == ["relay"]
        assert (
            on_disk[0].api_key is not None and on_disk[0].api_key.get_secret_value() == "old-secret"
        )
        assert "filed" not in (tmp_path / "xsgent-home" / "providers.json").read_text()
        _ = Select


async def test_settings_reasoning_effort_saves_and_shows_in_status(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """思考强度选 high/auto 保存：写入设置文件并在状态栏模型文本带档位。"""
    from textual.widgets import Select, Static

    from xsgent import model_catalog

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        effort = screen.query_one("#reasoning-effort", Select)
        effort.value = "high"
        await pilot.pause()
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        saved = load_tui_settings(_settings())
        assert saved.reasoning_effort == "high"
        status = app.query_one("#status", Static)
        assert "· high" in _plain(status)
        # auto 表示不指定档位
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        effort = screen.query_one("#reasoning-effort", Select)
        effort.value = "auto"
        await pilot.pause()
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        assert load_tui_settings(_settings()).reasoning_effort is None
        assert "· high" not in _plain(app.query_one("#status", Static))


async def test_settings_provider_test_button_shows_steps(monkeypatch: Any, tmp_path: Path) -> None:
    """测试按钮后台调用 test_provider，界面显示汇总与每步结果，不访问网络。"""
    from textual.widgets import Select, Static

    from xsgent import model_catalog
    from xsgent.app import providers as provider_service

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    called: list[Any] = []

    async def fake_test(settings: Settings, provider: Any, model: str | None = None) -> Any:
        called.append((provider.id, provider.base_url, model))
        return provider_service.ProviderTest(
            ok=True,
            summary="测试通过：接口与对话均可用",
            steps=("✓ 列出模型：1 个", "✓ 对话：12 ms"),
            models=1,
            latency_ms=12,
            model="test-model",
        )

    monkeypatch.setattr(provider_service, "test_provider", fake_test)
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-providers"
        await pilot.pause()
        add = screen.query_one("#provider-add", Button)
        add.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(add)
        await pilot.pause()
        screen.query_one("#provider-id", Input).value = "relay"
        screen.query_one("#provider-api", Select).value = "openai-chat"
        screen.query_one("#provider-base-url", Input).value = "https://relay.example/v1"
        test_button = screen.query_one("#provider-test", Button)
        test_button.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(test_button)
        await _until(
            pilot,
            lambda: "测试通过" in _plain(screen.query_one("#provider-result", Static)),
        )
        text = _plain(screen.query_one("#provider-result", Static))
        assert "✓ 列出模型" in text and "对话" in text
        assert called == [("relay", "https://relay.example/v1", None)]
        assert screen.query_one("#default-test", Button).label == "测试默认来源"


async def test_settings_invalid_provider_id_notifies_and_writes_nothing(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """非法来源 id 保存时提示错误，且不落盘。"""
    from textual.widgets import Select

    from xsgent import model_catalog

    monkeypatch.setattr(
        model_catalog,
        "_client",
        lambda settings, base_url, proxy: __import__("conftest").FakeModelsClient(["test-model"]),
    )
    app, _ = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.press("alt+p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        screen.query_one(TabbedContent).active = "tab-providers"
        await pilot.pause()
        add = screen.query_one("#provider-add", Button)
        add.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(add)
        await pilot.pause()
        screen.query_one("#provider-id", Input).value = "Bad ID"
        screen.query_one("#provider-api", Select).value = "openai-chat"
        screen.query_one("#provider-base-url", Input).value = "https://relay.example/v1"
        save = screen.query_one("#save", Button)
        save.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click(save)
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        home = tmp_path / "xsgent-home"
        assert not (home / "providers.json").exists()
        assert not (home / "tui-settings.json").exists()


async def test_metrics_panel_displays_usage_speed_and_cache(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Alt+M 打开统计面板，实时展示用量构成、缓存命中率、tok/s 走势与底部状态栏摘要。"""
    from xsgent.tui.widgets import MetricsPanel

    app, session = _make_app(monkeypatch, tmp_path)
    session.record_usage(
        TokenUsage(
            prompt_tokens=4000,
            completion_tokens=400,
            total_tokens=4400,
            cached_tokens=3200,
            reasoning_tokens=100,
        ),
        duration_ms=4500,
        ttft_ms=500,
        generation_ms=4000,
        model="test-model",
    )
    session.record_usage(
        TokenUsage(
            prompt_tokens=6000,
            completion_tokens=600,
            total_tokens=6600,
            cached_tokens=5100,
        ),
        duration_ms=6400,
        ttft_ms=400,
        generation_ms=6000,
        model="test-model",
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        status_text = _plain(app.query_one("#status", Static))
        assert "缓存 83%" in status_text
        assert "100 tok/s" in status_text

        panel = app.query_one(MetricsPanel)
        assert not panel.display
        await pilot.press("alt+m")
        await pilot.pause()
        assert panel.display and panel.has_focus
        body_text = _plain(panel.query_one("#metrics-body", Static))
        assert "用量 · tok/s · 缓存可视化" in body_text
        assert "83.0%" in body_text
        assert "100 tok/s" in body_text
        assert "走势" in body_text

        await pilot.press("alt+m")
        await pilot.pause()
        assert not panel.display


async def test_ask_screen_recommended_default_enter_and_tool_details(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """AskScreen 默认高亮推荐项，按 Enter 提交；提问工具行折叠摘要与展开详情标出已选项。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    responses: list[AskResponse] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _ask_turn(responses, recommended_index=1))

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "定方案"
        await pilot.press("enter")

        screen = await _wait_for_ask_screen(app, pilot)
        assert "要把配置存储换成哪种方案" in _plain(screen.query_one("#ask-question", Static))
        picker = screen.query_one("#ask-options", OptionList)
        assert picker.highlighted == 1  # 默认高亮推荐项（第二项）
        assert "✦ 推荐" in _plain(screen.query_one("#ask-desc", Static))

        await pilot.press("enter")
        await _wait_idle(app, pilot)
        await pilot.pause()

        assert responses == [AskResponse(AskOutcome.ANSWERED, option_id="o2")]
        blocks = list(app.query(ToolResultBlock))
        assert len(blocks) == 1
        summary = _plain(blocks[0])
        assert "❓" in summary and "配置存储" in summary
        assert "已选择：迁移 SQLite（推荐）" in summary

        # 展开查看详情：包含完整题面、选项、推荐与 ✓ 选中标记
        blocks[0]._expanded = True  # pyright: ignore[reportPrivateUsage]
        blocks[0]._refresh_view()  # pyright: ignore[reportPrivateUsage]
        detail = _plain(blocks[0])
        assert "要把配置存储换成哪种方案" in detail
        assert "✓ 2. 迁移 SQLite" in detail
        assert "✦ 推荐" in detail


async def test_ask_screen_number_shortcut_and_custom_empty_enter(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """数字键直接提交；聚焦自定义输入时，空回车保持弹窗、输入含数字的自定义文本正常提交。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    responses: list[AskResponse] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _ask_turn(responses, recommended_index=0))

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        # 第一轮：按数字键 3 直接选中第 3 项
        app.query_one("#prompt", PromptInput).value = "第一问"
        await pilot.press("enter")
        await _wait_for_ask_screen(app, pilot)
        await pilot.press("3")
        await _wait_idle(app, pilot)
        assert responses[-1] == AskResponse(AskOutcome.ANSWERED, option_id="o3")

        # 第二轮：按 o 聚焦自定义输入，空回车不误提交选项，输入 "方案2" 后回车提交 CUSTOM
        app.query_one("#prompt", PromptInput).value = "第二问"
        await pilot.press("enter")
        screen = await _wait_for_ask_screen(app, pilot)
        await pilot.press("o")
        await pilot.pause()
        custom = screen.query_one("#ask-custom", Input)
        assert custom.has_focus

        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen  # 空回车保持弹窗，不穿透提交预设选项

        await pilot.press("1", "2", "3", "enter")
        await _wait_idle(app, pilot)
        assert responses[-1] == AskResponse(AskOutcome.CUSTOM, text="123")


async def test_ask_screen_escape_skips_and_interrupt_closes_screen(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Esc 返回 SKIPPED；运行中 Ctrl+C 取消回合自动关闭当前 AskScreen（含后台切回弹出路径）。"""
    app, first = _make_app(monkeypatch, tmp_path)
    responses: list[AskResponse] = []
    monkeypatch.setattr(tui_app, "_run_agent_turn", _ask_turn(responses))

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.query_one("#prompt", PromptInput).value = "可跳过"
        await pilot.press("enter")
        await _wait_for_ask_screen(app, pilot)
        await pilot.press("escape")
        await _wait_idle(app, pilot)
        assert responses == [AskResponse(AskOutcome.SKIPPED)]

        # 后台会话发起提问 -> 切回弹窗 -> Ctrl+C 中断回合，弹窗自动关闭且 view.asks 清空
        gate = asyncio.Event()
        monkeypatch.setattr(tui_app, "_run_agent_turn", _ask_turn(responses, gate=gate))
        app.query_one("#prompt", PromptInput).value = "后台中断"
        await pilot.press("enter")
        await pilot.pause()
        await app.new_session()
        await pilot.pause()
        gate.set()
        view = app._views[first.id]  # pyright: ignore[reportPrivateUsage]
        await _until(pilot, lambda: bool(view.asks))
        badge = view.badge()
        assert badge is not None and "待回答" in badge[0]

        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await _wait_for_ask_screen(app, pilot)
        await pilot.press("ctrl+c")
        await _until(pilot, lambda: not isinstance(app.screen, AskScreen))
        await _until(pilot, lambda: not view.running and not view.asks)


async def test_background_approval_has_priority_over_ask(monkeypatch: Any, tmp_path: Path) -> None:
    """同一会话同时挂起审批与提问时，先弹审批、处理完后再弹提问。"""
    app, first = _make_app(monkeypatch, tmp_path)
    outcomes: list[ApprovalOutcome] = []
    responses: list[AskResponse] = []
    gate = asyncio.Event()

    async def combo_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        attachments: Any = (),
        responders: Any = None,
        ask_responders: Any = None,
        extensions: Any = None,
        take_interjections: Any = None,
    ) -> None:
        del settings, question, registry, attachments, extensions, take_interjections
        assert responders and ask_responders
        await gate.wait()
        apr_req = ApprovalRequest(
            request_id="apr_prio",
            session_id=session.id,
            tool_name="write_file",
            call_id="c_apr",
            reason="写文件",
            display_reason="写文件",
            requested_mode=SandboxMode.DANGER_FULL_ACCESS,
        )
        _, ask_req = _sample_ask_request(session.id)
        apr_task = asyncio.create_task(responders[0](apr_req))
        ask_task = asyncio.create_task(ask_responders[0](ask_req))
        outcomes.append(await apr_task)
        responses.append(await ask_task)
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", combo_turn)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.query_one("#prompt", PromptInput).value = "并发审批和提问"
        await pilot.press("enter")
        await pilot.pause()
        await app.new_session()
        await pilot.pause()
        gate.set()
        view = app._views[first.id]  # pyright: ignore[reportPrivateUsage]
        await _until(pilot, lambda: bool(view.approvals) and bool(view.asks))
        badge = view.badge()
        assert badge is not None and "待审批" in badge[0]

        await app._activate_session(first, resumed=True)  # pyright: ignore[reportPrivateUsage]
        await _wait_for_screen(app, pilot)  # 审批先弹
        await pilot.press("y")
        await _wait_for_ask_screen(app, pilot)  # 审批关闭后再弹提问
        await pilot.press("1")
        await _until(pilot, lambda: not app.any_task_running)
        assert outcomes == [ApprovalOutcome.ALLOWED_ONCE]
        assert responses == [AskResponse(AskOutcome.ANSWERED, option_id="o1")]


async def test_suggest_late_tui_result_cannot_replace_new_worker(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Actual TUI prompt and worker lifecycle, including cancellation-resistant result."""
    from xsgent.agent import suggest
    from xsgent.tui.widgets import SuggestionBar

    app, _ = _make_app(monkeypatch, tmp_path)
    started: asyncio.Queue[tuple[asyncio.Event, asyncio.Event, int]] = asyncio.Queue()
    calls = 0

    async def fake_turn(settings: Settings, question: str, *args: Any, **kwargs: Any) -> None:
        args[2].finish()

    async def fake_suggest(settings: Settings, session: Session) -> list[str]:
        nonlocal calls
        calls += 1
        call = calls
        release, finished = asyncio.Event(), asyncio.Event()
        await started.put((release, finished, call))
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        finally:
            finished.set()
        return [f"response-{call}"]

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)
    monkeypatch.setattr(suggest, "suggest_followups", fake_suggest)
    async with app.run_test(size=(110, 34)) as pilot:
        prompt = app.query_one("#prompt", PromptInput)
        bar = app.query_one(SuggestionBar)
        prompt.value = "first"
        await pilot.press("enter")
        await _until(pilot, lambda: not started.empty())
        r1, f1, _ = started.get_nowait()
        prompt.value = "second"
        await pilot.press("enter")
        await _until(pilot, lambda: not started.empty())
        r2, f2, _ = started.get_nowait()
        r1.set()
        await asyncio.wait_for(f1.wait(), 3)
        await pilot.pause()
        assert app._view.suggest_worker is not None
        assert "response-1" not in bar.suggestions
        r2.set()
        await asyncio.wait_for(f2.wait(), 3)
        await _until(pilot, lambda: bar.suggestions == ["response-2"])
