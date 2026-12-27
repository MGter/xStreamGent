"""TUI 斜杠命令接线（命令表、/config /theme /copy、提示词命令）与上下文 Tab 补全。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from pydantic import SecretStr
from rich.console import Console
from textual.widgets import Static

from xsgent.agent.session import Session, SessionStore
from xsgent.app import commands
from xsgent.app.commands import CompletionContext
from xsgent.config import Settings
from xsgent.tui import app as tui_app
from xsgent.tui.app import XsgentApp
from xsgent.tui.preferences import load_theme
from xsgent.tui.screens import SettingsScreen
from xsgent.tui.theme import THEMES
from xsgent.tui.widgets import PromptInput, SystemLine, build_slash_menu_items


def _settings() -> Settings:
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


def _make_app(monkeypatch: Any, tmp_path: Path) -> tuple[XsgentApp, Session]:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    store = SessionStore()
    session = store.create(tmp_path)
    app = XsgentApp(
        settings=_settings(),
        root=tmp_path,
        store=store,
        session=session,
        provider=None,
    )
    return app, session


def _plain(widget: Static) -> str:
    console = Console(width=120, force_terminal=False, color_system=None)
    with console.capture() as capture:
        console.print(cast(Any, widget.content))
    return capture.get()


async def _wait_idle(app: XsgentApp, pilot: Any, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.02)):
        await pilot.pause(0.02)
        if not app._busy:  # pyright: ignore[reportPrivateUsage]
            return
    raise AssertionError("TUI 回合在超时前没有结束")


async def _submit(app: XsgentApp, pilot: Any, text: str) -> None:
    prompt = app.query_one("#prompt", PromptInput)
    prompt.value = text
    prompt.cursor_position = len(text)
    await pilot.press("enter")
    await _wait_idle(app, pilot)
    await pilot.pause()


def _lines(app: XsgentApp) -> list[str]:
    # 多行 SystemLine 默认折叠成摘要，这里取完整原文
    return [cast(Any, widget)._message for widget in app.query(SystemLine)]


def test_slash_menu_lists_skill_candidates(tmp_path: Path, monkeypatch: Any) -> None:
    """斜杠菜单与 `/<skill 名>` 分发同源：列出当前工作区已启用的 skill 与说明。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    for name, desc in (("grill-me", "追问打磨计划"), ("grilling", "逐轮追问")):
        skill_dir = tmp_path / ".xsgent" / "skills" / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\nbody\n", encoding="utf-8"
        )
    session = Session(id="s1", created_at="2026-01-01T00:00:00+08:00", cwd=str(tmp_path))
    ctx = CompletionContext(root=tmp_path)

    items = build_slash_menu_items("/gr", _settings(), session, context=ctx)
    assert [(value, desc) for value, _, desc in items] == [
        ("/grill-me", "追问打磨计划"),
        ("/grilling", "逐轮追问"),
    ]
    assert commands.candidates("/gr", ctx) == ["/grill-me", "/grilling"]
    all_values = {
        value for value, _, _ in build_slash_menu_items("/", _settings(), session, context=ctx)
    }
    assert {"/grill-me", "/grilling"} <= all_values

    # 与命令表同名时命令优先，不出现重名 skill 条目
    clash = tmp_path / ".xsgent" / "skills" / "plan"
    clash.mkdir(parents=True)
    (clash / "SKILL.md").write_text(
        "---\nname: plan\ndescription: 冲突\n---\nbody\n", encoding="utf-8"
    )
    plan_items = build_slash_menu_items("/plan", _settings(), session, context=ctx)
    assert [value for value, _, _ in plan_items] == ["/plan"]


async def test_skill_completion_and_execution_share_priority(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from xsgent.app.turns import skill_command
    from xsgent.extensions.features import Skill, save_disabled_skills
    from xsgent.extensions.loader import LoadedExtensions
    from xsgent.extensions.runtime import ExtensionRuntime

    app, _ = _make_app(monkeypatch, tmp_path)
    path = tmp_path / ".xsgent/skills/grill-me/SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: grill-me\ndescription: 项目\n---\n项目正文", encoding="utf-8")
    plugin = Skill("grill-me", "插件", tmp_path / "unused.md", "plugin")
    runtime = ExtensionRuntime(LoadedExtensions(skills=[plugin]), None)
    ctx = CompletionContext(root=tmp_path, extensions=runtime, skills=("quit",))
    assert commands.command_matches("/gr", ctx) == {"/grill-me": ("项目", "")}
    assert "项目正文" in (skill_command("/grill-me", "", tmp_path, extensions=runtime) or "")
    assert commands.command_matches("/q", ctx) == {"/quit": commands.describe()["/exit"]}
    async with app.run_test() as pilot:
        prompt = app.query_one("#prompt", PromptInput)
        await pilot.press("/", "g", "r")
        await pilot.pause()
        assert prompt.suggestion == "ill-me"
        await pilot.press("tab")
        assert prompt.value == "/grill-me "
        await pilot.press("a")
        assert prompt.value == "/grill-me a"
        prompt.value = "/gr"
        prompt.cursor_position = 3
        await pilot.press("right")
        assert prompt.value == "/grill-me "
    save_disabled_skills({"grill-me"})
    assert commands.candidates("/gr", ctx) == []
    assert skill_command("/grill-me", "", tmp_path, extensions=runtime) is None


def test_slash_menu_items_cover_command_catalog(tmp_path: Path) -> None:
    """斜杠菜单合并命令表：新命令都有说明与用法，参数补全用上下文。"""
    session = Session(id="s1", created_at="2026-01-01T00:00:00+08:00", cwd=str(tmp_path))
    items = build_slash_menu_items("/", _settings(), session)
    by_value = {value: (display, desc) for value, display, desc in items}
    for name in (
        "/status",
        "/config",
        "/theme",
        "/copy",
        "/context",
        "/memory",
        "/doctor",
        "/export",
        "/resume",
        "/rename",
        "/branch",
        "/init",
        "/review",
        "/security-review",
        "/diff",
        "/hooks",
        "/agents",
        "/skills",
    ):
        assert name in by_value, name
        assert by_value[name][1], name
    assert "(当前)" not in "".join(desc for _, desc in by_value.values())

    theme_ctx = CompletionContext(themes=("dark", "light"))
    theme_items = build_slash_menu_items("/theme ", _settings(), session, context=theme_ctx)
    assert [value for value, _, _ in theme_items] == ["/theme dark", "/theme light"]

    # 多级参数也由命令表补全（/permission forget <序号|all>）
    session.approval_rules = ["run_command: ls"]
    items = build_slash_menu_items(
        "/permission forget ",
        _settings(),
        session,
        context=CompletionContext(session=session),
    )
    assert {value for value, _, _ in items} == {
        "/permission forget all",
        "/permission forget 1",
    }
    assert commands.candidates("/permission ", CompletionContext())[0] == "read-only"


async def test_tui_tab_completes_contextual_candidates(monkeypatch: Any, tmp_path: Path) -> None:
    """Tab 补全把会话/工作区上下文传进命令表：/theme、/rewind、/download。"""
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.txt").write_text("x", encoding="utf8")
    app, session = _make_app(monkeypatch, tmp_path)
    session.checkpoints = [{"index": 1, "ref": "r1"}, {"index": 3, "ref": "r3"}]

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", PromptInput)

        prompt.value = "/theme "
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == f"/theme {THEMES[0].name}"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == f"/theme {THEMES[1].name}"

        prompt.value = "/rewind "
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/rewind #1"

        prompt.value = "/download notes/a"
        prompt.cursor_position = len(prompt.value)
        await pilot.pause()
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/download notes/a.txt"


async def test_tui_theme_command_lists_switches_and_rejects_unknown(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """/theme：不带参数列出全部配色，带名字切换并保存，未知名字报错且不改当前配色。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    target = THEMES[2].name

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "/theme")
        output = "\n".join(_lines(app))
        assert "当前配色" in output
        assert all(theme.name in output for theme in THEMES)
        assert "（当前）" in output

        await _submit(app, pilot, f"/theme {target}")
        assert app.theme == target
        assert load_theme() == target
        assert any(f"配色已切换为 {target}" in line for line in _lines(app))

        await _submit(app, pilot, "/theme no-such-theme")
        assert app.theme == target
        assert any("未知配色" in line and THEMES[0].name in line for line in _lines(app))


async def test_tui_config_command_opens_settings(monkeypatch: Any, tmp_path: Path) -> None:
    """/config 与别名 /settings 打开设置页。"""
    app, _session = _make_app(monkeypatch, tmp_path)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "/config")
        assert isinstance(app.screen, SettingsScreen)
        app.pop_screen()
        await pilot.pause()

        await _submit(app, pilot, "/settings")
        assert isinstance(app.screen, SettingsScreen)


async def test_tui_copy_command_copies_assistant_answer(monkeypatch: Any, tmp_path: Path) -> None:
    """/copy [N] 通过 TUI 剪贴板接口复制助手回答，并处理越界与非法参数。"""
    app, session = _make_app(monkeypatch, tmp_path)
    monkeypatch.delenv("TMUX", raising=False)
    copied: list[str] = []
    monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
    session.append_message({"role": "assistant", "content": "较早的回答"})
    session.append_message({"role": "user", "content": "继续"})
    session.append_message({"role": "assistant", "content": "最近的回答"})

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "/copy")
        assert copied == ["最近的回答"]
        assert any("已复制最近第 1 条助手回答" in line for line in _lines(app))

        await _submit(app, pilot, "/copy 2")
        assert copied[-1] == "较早的回答"

        await _submit(app, pilot, "/copy 5")
        assert any("没有第 5 条助手回答" in line for line in _lines(app))

        await _submit(app, pilot, "/copy x")
        assert any("用法：/copy" in line for line in _lines(app))


async def test_tui_prompt_commands_run_as_turns(monkeypatch: Any, tmp_path: Path) -> None:
    """/init、/review 及其别名 /code-review 展开成提问交给模型。"""
    app, _session = _make_app(monkeypatch, tmp_path)
    questions: list[str] = []

    async def fake_turn(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        **kwargs: Any,
    ) -> None:
        questions.append(question)
        renderer.finish()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        await _submit(app, pilot, "/init")
        await _submit(app, pilot, "/review")
        await _submit(app, pilot, "/code-review")
        await _submit(app, pilot, "/security-review src/")

    assert len(questions) == 4
    assert "AGENTS.md" in questions[0]
    assert "审查" in questions[1]
    assert questions[1] == questions[2]  # /code-review 是 /review 的别名
    assert "安全审查" in questions[3] and "src/" in questions[3]
