"""斜杠命令表（app/commands.py）的单元测试：分发、行模式 handler、补全与提示词命令。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from xsgent import __version__
from xsgent.agent.permissions import PRESETS
from xsgent.agent.session import Session, SessionError, SessionStore
from xsgent.app import commands
from xsgent.app.commands import (
    CommandContext,
    CommandResult,
    CompletionContext,
    candidates,
    describe,
    dispatch,
    names,
    osc52_sequence,
    prompt_for,
    resolve,
)
from xsgent.config import REASONING_EFFORTS, Settings
from xsgent.render import ChatRenderer


class FakeRenderer:
    """只记录文本的假渲染器：命令模块只用 info / warning / error。"""

    def __init__(self) -> None:
        self.user_name = "user"
        self.agent_name = "xSgent"
        self.infos: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def info(self, message: str, *, style: str = "dim", folded: bool = False) -> None:
        del style
        self.infos.append(message)

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def error(self, message: str) -> None:
        self.errors.append(message)

    @property
    def all_text(self) -> str:
        """所有输出拼在一起，便于做子串断言。"""
        return "\n".join([*self.infos, *self.warnings, *self.errors])


def _settings() -> Settings:
    """造一份不联网、不读磁盘的测试配置。"""
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """隔离 HOME 与 XSGENT_HOME，不读真实用户目录。"""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))


def _context(
    tmp_path: Path,
    renderer: FakeRenderer | None = None,
    *,
    session: Session | None = None,
    store: SessionStore | None = None,
    root: Path | None = None,
    frontend: str = "line",
) -> CommandContext:
    """构造一个工作区、会话与存储都在 tmp_path 里的命令上下文。"""
    workspace = root if root is not None else tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    session_store = store if store is not None else SessionStore(tmp_path / "sessions")
    active = session if session is not None else session_store.create(workspace)
    fake = renderer if renderer is not None else FakeRenderer()
    return CommandContext(
        settings=_settings(),
        session=active,
        store=session_store,
        root=workspace,
        renderer=cast(ChatRenderer, fake),
        frontend=frontend,
    )


def _message(role: str, content: str) -> Any:
    """构造一条消息（避免 TypedDict 字面量在类型检查里报错）。"""
    return cast(Any, {"role": role, "content": content})


def _write_skill(root: Path, name: str = "demo") -> Path:
    """在项目目录下创建一个已启用的 skill。"""
    skill_dir = root / ".xsgent" / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {name}\ndescription: 演示 skill\n---\n做演示。\n",
        encoding="utf-8",
    )
    return skill_md


# ---------------------------------------------------------------------------
# 命令表与别名
# ---------------------------------------------------------------------------


def test_resolve_aliases() -> None:
    """设计 0009 §8 要求的别名都映射到正式命令名。"""
    expected = {
        "/new": "/clear",
        "/reset": "/clear",
        "/usage": "/stats",
        "/cost": "/stats",
        "/tasks": "/jobs",
        "/bashes": "/jobs",
        "/plugin": "/plugins",
        "/permissions": "/permission",
        "/quit": "/exit",
        "/code-review": "/review",
        "/settings": "/config",
    }
    for alias, canonical in expected.items():
        assert resolve(alias) == canonical
        assert resolve(f"  {alias}  ") == canonical
    assert resolve("/status") == "/status"
    assert resolve("/not-a-command") == "/not-a-command"


def test_names_and_describe_include_old_and_new_commands() -> None:
    """names() / describe() 同时包含旧命令与新命令，且不含别名。"""
    all_names = names()
    for name in (
        "/tools",
        "/permission",
        "/clear",
        "/effort",
        "/status",
        "/config",
        "/context",
        "/memory",
        "/doctor",
        "/export",
        "/copy",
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
        assert name in all_names
    assert "/new" not in all_names
    assert "/settings" not in all_names
    described = describe()
    assert set(described) == set(all_names)
    summary, usage = described["/effort"]
    assert "思考强度" in summary
    assert "档位" in usage
    assert described["/permission"][1].startswith("[预设")


def test_prompt_for_prompt_commands() -> None:
    """提示词命令按别名展开；普通命令与未知命令返回 None。"""
    root = Path("/tmp/example-ws")
    init_prompt = prompt_for("/init", "", root)
    assert init_prompt is not None
    assert "AGENTS.md" in init_prompt and str(root) in init_prompt

    review_prompt = prompt_for("/review", "src/xsgent", root)
    assert review_prompt is not None
    assert "src/xsgent" in review_prompt and "不要修改文件" in review_prompt
    review_default = prompt_for("/review", "", root)
    assert review_default is not None and "未提交改动" in review_default
    assert prompt_for("/code-review", "src", root) == prompt_for("/review", "src", root)

    security = prompt_for("/security-review", "", root)
    assert security is not None and "安全审查" in security
    assert "未提交改动" in security
    assert prompt_for("/status", "", root) is None
    assert prompt_for("/unknown", "", root) is None


# ---------------------------------------------------------------------------
# dispatch 与行模式 handler
# ---------------------------------------------------------------------------


async def test_dispatch_unknown_and_unmounted_returns_none(tmp_path: Path) -> None:
    """未知命令与尚无 handler 的旧命令返回 None，交回旧流程。"""
    ctx = _context(tmp_path)
    assert await dispatch("/definitely-unknown", ctx) is None
    assert await dispatch("/clear", ctx) is None


async def test_effort_sets_and_reads(tmp_path: Path) -> None:
    """/effort 读取当前值、设置档位、非法档位报错、default/none 的语义正确。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    result = await dispatch("/effort", ctx)
    assert isinstance(result, CommandResult)
    assert ctx.session.reasoning_effort is None
    assert "auto" in renderer.infos[-1]

    await dispatch("/effort high", ctx)
    assert ctx.session.reasoning_effort == "high"
    assert "high" in renderer.infos[-1]

    await dispatch("/effort 不存在", ctx)
    assert ctx.session.reasoning_effort == "high"
    assert renderer.errors and "思考强度" in renderer.errors[-1]

    await dispatch("/effort default", ctx)
    assert ctx.session.reasoning_effort is None
    await dispatch("/effort none", ctx)
    assert ctx.session.reasoning_effort == "off"


async def test_status_output_has_version_and_model(tmp_path: Path) -> None:
    """/status 输出包含版本、会话、模型与路径信息。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    await dispatch("/status", ctx)
    text = renderer.infos[-1]
    assert f"xsgent {__version__}" in text
    assert "test-model" in text
    assert ctx.session.id in text
    assert "前端：line" in text
    assert "权限：" in text


async def test_context_output_estimates_tokens(tmp_path: Path) -> None:
    """/context 输出提示词、工具与历史的 token 估算以及剩余预算。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    ctx.session.append_message(_message("user", "你好，介绍一下这个仓库"))
    await dispatch("/context", ctx)
    text = renderer.infos[-1]
    assert "上下文占用估算" in text
    assert "系统提示词" in text and "tokens" in text
    assert "对话历史（1 条消息）" in text
    assert f"{ctx.settings.max_context_tokens}" in text


async def test_memory_lists_instruction_and_persona_files(tmp_path: Path) -> None:
    """/memory 列出生效的 AGENTS.md 与人设文件。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    (ctx.root / "AGENTS.md").write_text("# 项目说明\n测试用。\n", encoding="utf-8")
    await dispatch("/memory", ctx)
    text = renderer.infos[-1]
    assert "AGENTS.md" in text
    assert str(ctx.root / "AGENTS.md") in text
    assert "SOUL.md" in text and "USER.md" in text


async def test_diff_in_non_git_workspace_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/diff 在非 git 目录给出提示而不是抛异常。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    # 不让 git 向上找到仓库根，保证临时目录被判定为非 git 目录
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    await dispatch("/diff", ctx)
    assert renderer.warnings
    assert "无法读取 git 状态" in renderer.warnings[-1]
    assert not renderer.errors


async def test_export_writes_workspace_file(tmp_path: Path) -> None:
    """/export 把会话写成 Markdown；支持子目录路径与默认文件名。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    ctx.session.set_title("导出测试")
    ctx.session.append_message(_message("user", "问题"))
    ctx.session.append_message(_message("assistant", "回答"))

    await dispatch("/export reports/out.md", ctx)
    target = ctx.root / "reports" / "out.md"
    assert target.is_file()
    body = target.read_text(encoding="utf-8")
    assert "# 导出测试" in body and "## 用户" in body and "## 助手" in body
    assert "已导出会话" in renderer.infos[-1]

    ctx.session.set_title("a/b:c 标题")
    await dispatch("/export", ctx)
    files = sorted(ctx.root.glob("xsgent-*.md"))
    assert len(files) == 1
    assert re.fullmatch(r"xsgent-a-b-c-标题-\d{8}-\d{6}\.md", files[0].name)
    assert files[0].parent == ctx.root


async def test_export_cancel_waits_for_writer_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    original = Path.write_text

    def delayed_write(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name != "slow.md":
            return original(self, *args, **kwargs)
        entered.set()
        try:
            assert release.wait(5)
            return original(self, *args, **kwargs)
        finally:
            done.set()

    monkeypatch.setattr(Path, "write_text", delayed_write)
    task = asyncio.create_task(dispatch("/export slow.md", ctx))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not done.is_set()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert done.is_set()
    assert (ctx.root / "slow.md").is_file()
    assert not renderer.infos


async def test_export_rejects_outside_path_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/export 拒绝工作区外的路径与目录目标，写文件失败也能报错返回。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)

    await dispatch("/export ../escape.md", ctx)
    assert "必须位于工作区内" in renderer.errors[-1]
    assert not (tmp_path / "escape.md").exists()

    (ctx.root / "folder").mkdir()
    await dispatch("/export folder", ctx)
    assert "导出路径是目录" in renderer.errors[-1]

    def fail_write(self: Path, *args: Any, **kwargs: Any) -> int:
        raise OSError("磁盘只读")

    monkeypatch.setattr(Path, "write_text", fail_write)
    result = await dispatch("/export broken.md", ctx)
    assert result is not None and result.session is ctx.session
    assert "导出失败" in renderer.errors[-1]
    assert not (ctx.root / "broken.md").exists()


async def test_copy_errors_do_not_crash(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """/copy 的错误参数只输出提示；没有助手回答时给 warning；成功时写 OSC 52。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)

    for bad in ("abc", "0", "²", "1_0"):
        result = await dispatch(f"/copy {bad}", ctx)
        assert result is not None and result.session is ctx.session
    assert len(renderer.errors) == 4
    assert all("用法：/copy" in message for message in renderer.errors)

    await dispatch("/copy 2", ctx)
    assert renderer.warnings and "没有第 2 条助手回答" in renderer.warnings[-1]

    ctx.session.append_message(_message("assistant", "这是回答"))
    await dispatch("/copy", ctx)
    captured = capsys.readouterr()
    assert captured.out == osc52_sequence("这是回答")
    assert "已复制最近第 1 条助手回答" in renderer.infos[-1]


async def test_rename_changes_title(tmp_path: Path) -> None:
    """/rename 修改会话标题；空标题报错。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    await dispatch("/rename 新的标题", ctx)
    assert ctx.session.title == "新的标题"
    assert "新的标题" in renderer.infos[-1]

    await dispatch("/rename   ", ctx)
    assert renderer.errors and "用法：/rename" in renderer.errors[-1]
    assert ctx.session.title == "新的标题"


async def test_branch_creates_new_session(tmp_path: Path) -> None:
    """/branch 复制历史到新会话并切过去，原会话保留。"""
    renderer = FakeRenderer()
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "ws"
    ctx = _context(tmp_path, renderer, store=store, root=root)
    ctx.session.append_message(_message("user", "问题"))
    ctx.session.append_message(_message("assistant", "回答"))

    result = await dispatch("/branch 分支标题", ctx)
    assert result is not None
    fork = result.session
    assert fork.id != ctx.session.id
    assert fork.title == "分支标题"
    assert len(fork.messages) == 2
    assert "已从当前会话分支" in renderer.infos[-1]

    assert store.load(ctx.session.id).title != "分支标题"
    loaded_fork = store.load(fork.id)
    assert loaded_fork.title == "分支标题"
    assert len(loaded_fork.messages) == 2


async def test_resume_lists_and_switches_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/resume 无参数列最近会话；未知 id 给 warning；有效 id 切换；load 失败报错不继续。"""
    renderer = FakeRenderer()
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "ws"
    ctx = _context(tmp_path, renderer, store=store, root=root)

    await dispatch("/resume", ctx)
    assert "没有其他可恢复的会话" in renderer.infos[-1]

    other = store.create(root)
    other.set_title("其他会话")
    other.append_message(_message("user", "你好"))

    await dispatch("/resume", ctx)
    assert other.id in renderer.infos[-1] and "其他会话" in renderer.infos[-1]

    await dispatch("/resume 9", ctx)
    assert "没有这个本工作区会话" in renderer.warnings[-1]
    await dispatch("/resume no-such-id", ctx)
    assert "没有这个本工作区会话" in renderer.warnings[-1]

    result = await dispatch(f"/resume {other.id}", ctx)
    assert result is not None and result.session.id == other.id
    assert result.session.title == "其他会话"

    def broken_load(session_id: str) -> Session:
        raise SessionError(f"读不了：{session_id}")

    summaries = store.list_sessions(include_temp=True)
    monkeypatch.setattr(commands, "_recent_workspace_sessions", lambda ctx: summaries)
    monkeypatch.setattr(store, "load", broken_load)
    failed = await dispatch(f"/resume {other.id}", ctx)
    assert failed is not None and failed.session is ctx.session
    assert "恢复会话失败" in renderer.errors[-1]


async def test_listing_commands_do_not_raise(tmp_path: Path) -> None:
    """/hooks /agents /skills /doctor 都能正常输出文本。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    _write_skill(ctx.root, "demo")
    xsgent_home = Path(os.environ["XSGENT_HOME"])
    xsgent_home.mkdir(parents=True, exist_ok=True)
    (xsgent_home / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": [
                    {
                        "name": "lint",
                        "event": "pre_tool",
                        "matcher": "run_command",
                        "command": "echo hi",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    hooks_result = await dispatch("/hooks", ctx)
    assert hooks_result is not None
    assert "lint" in renderer.infos[-1] and "已启用" in renderer.infos[-1]

    agents_result = await dispatch("/agents", ctx)
    assert agents_result is not None
    assert "专家" in renderer.infos[-1]

    skills_result = await dispatch("/skills", ctx)
    assert skills_result is not None
    assert "demo" in renderer.infos[-1] and "已启用" in renderer.infos[-1]

    doctor_result = await dispatch("/doctor", ctx)
    assert doctor_result is not None
    doctor_text = renderer.infos[-1]
    assert "xsgent 诊断" in doctor_text
    assert __version__ in doctor_text
    assert "test-model" in doctor_text
    assert not renderer.errors


async def test_config_and_theme_line_mode_text(tmp_path: Path) -> None:
    """/config 与 /theme 在行模式下输出摘要或提示文本。"""
    renderer = FakeRenderer()
    ctx = _context(tmp_path, renderer)
    await dispatch("/config", ctx)
    config_text = renderer.infos[-1]
    assert "生效配置摘要" in config_text
    assert "test-model" in config_text
    assert "上下文预算" in config_text

    await dispatch("/theme", ctx)
    assert "只在 TUI / Web" in renderer.infos[-1]


# ---------------------------------------------------------------------------
# Tab 补全
# ---------------------------------------------------------------------------


def test_candidates_command_names_and_aliases() -> None:
    """命令名包含新旧命令；别名只在没有正式名匹配时出现。"""
    root_items = candidates("/")
    assert "/status" in root_items
    assert "/clear" in root_items
    assert "/tools" in root_items
    assert "/new" not in root_items  # 有正式名匹配时别名不出现

    assert "/settings" not in candidates("/s")
    assert candidates("/qu") == ["/quit"]
    assert candidates("/ne") == ["/new"]
    assert candidates("/code-review") == ["/code-review"]
    assert candidates("普通消息") == []


def test_candidates_permission_session_goal_swarm() -> None:
    """/permission /session /goal /swarm 的参数候选。"""
    permission = candidates("/permission ")
    assert permission[0] == next(iter(PRESETS))
    assert set(PRESETS) <= set(permission)
    assert candidates("/permission fo") == ["forget"]

    session = Session(id="s1", created_at="2026-01-01T00:00:00+08:00", cwd="/tmp")
    session.approval_rules = ["run_command:git", "write_file:src"]
    ctx = CompletionContext(session=session)
    assert candidates("/permission forget ", ctx) == ["all", "1", "2"]
    assert candidates("/permission forget 2", ctx) == ["2"]

    session_items = candidates("/session ")
    assert "rename" in session_items and "archive" in session_items

    goal_items = candidates("/goal ")
    assert {"clear", "pause", "resume", "budget"} <= set(goal_items)
    swarm_items = candidates("/swarm ")
    assert "board" in swarm_items and "-n" in swarm_items


def test_candidates_effort_theme_and_effort_levels() -> None:
    """/effort 列出档位；/theme 用 CompletionContext.themes 补全。"""
    effort_items = candidates("/effort ")
    assert set(effort_items) == {"default", "auto", *REASONING_EFFORTS}
    assert candidates("/effort hi") == ["high"]

    theme_ctx = CompletionContext(themes=("dark", "light", "solarized"))
    assert candidates("/theme ", theme_ctx) == ["dark", "light", "solarized"]
    assert candidates("/theme li", theme_ctx) == ["light"]


def test_candidates_skill_names(tmp_path: Path) -> None:
    """skill 名来自 ctx.skills 或工作区 .xsgent/skills 的发现结果。"""
    assert candidates("/custom", CompletionContext(skills=("custom-skill",))) == ["/custom-skill"]
    root = tmp_path / "ws"
    _write_skill(root, "demo")
    assert candidates("/de", CompletionContext(root=root)) == ["/demo"]


def test_candidates_other_commands_and_missing_context(tmp_path: Path) -> None:
    """/rewind /resume /download /model /providers /name /remote /ssh 及 ctx 缺省。"""
    session = Session(id="s1", created_at="2026-01-01T00:00:00+08:00", cwd="/tmp")
    session.checkpoints = [{"index": 1, "ref": "r1"}, {"index": 3, "ref": "r3"}]
    assert candidates("/rewind ", CompletionContext(session=session)) == ["#1", "#3"]

    root = tmp_path / "ws"
    root.mkdir()
    (root / "notes").mkdir()
    (root / "notes" / "a.txt").write_text("x", encoding="utf-8")
    download = candidates("/download no", CompletionContext(root=root))
    assert "notes/a.txt" in download

    store = SessionStore(tmp_path / "sessions")
    current = store.create(root)
    other = store.create(root)
    assert other.id != current.id
    resume_ctx = CompletionContext(store=store, root=root, session=current)
    assert candidates("/resume ", resume_ctx) == ["1"]

    assert candidates("/model ") == ["default"]
    assert candidates("/providers ") == ["test"]
    settings_ctx = CompletionContext(settings=_settings())
    assert "default" in candidates("/providers test ", settings_ctx)
    assert candidates("/name ") == ["user", "agent"]
    assert candidates("/remote ") == ["cd", "status", "off"]
    assert "local" in candidates("/ssh ")

    # ctx=None 时各补全函数安全降级，不崩溃
    assert candidates("/permission ") == [
        *PRESETS,
        "forget",
        "strict-on",
        "strict-off",
        "network-allow",
        "network-deny",
    ]
    assert candidates("/permission forget ") == ["all"]
    assert candidates("/mcp ") == ["restart"]
    assert candidates("/jobs ") == ["kill"]
    assert candidates("/theme ") == []
    assert candidates("/rewind ") == []
    assert candidates("/resume ", None) == []
    assert candidates("/download ") == []


async def test_plan_command_registration_and_prompt(tmp_path: Path) -> None:
    """/plan 注册为提示词命令，展开后强调只读工具、波次拆解、write_scopes 与确认后委派。"""
    assert "/plan" in candidates("/pl")
    prompt = prompt_for("/plan", "拆分网关并发能力", tmp_path)
    assert prompt is not None
    assert "只读规划模式" in prompt
    assert "拆分网关并发能力" in prompt
    assert "直接执行或委派" in prompt and "等待用户确认" in prompt
    assert "<=3" not in prompt
    assert "write_scopes" in prompt
    assert 'isolation="worktree"' in prompt
    assert "git status" not in prompt


async def test_effort_command_links_model_catalog_and_warns_unsupported(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """/effort 补全与提示跟随模型目录 reasoning_levels，选到不支持档位时给出回退提醒。"""
    from types import SimpleNamespace

    from xsgent import model_catalog

    class FakeClient:
        def __init__(self) -> None:
            self.models = self

        def list(self) -> Any:
            async def gen() -> Any:
                yield SimpleNamespace(id="m-strict", model_extra={"reasoning_levels": ["high"]})

            return gen()

        async def close(self) -> None:
            pass

    monkeypatch.setattr(model_catalog, "_client", lambda *a, **k: FakeClient())
    settings = _settings().model_copy(update={"model": "m-strict"})
    await model_catalog.fetch_models(settings)

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    ctx_comp = CompletionContext(settings=settings, session=session)
    assert candidates("/effort ", ctx_comp) == ["default", "auto", "high"]

    renderer = FakeRenderer()
    await dispatch(
        "/effort low",
        CommandContext(
            settings=settings,
            session=session,
            store=store,
            root=tmp_path,
            renderer=cast(ChatRenderer, renderer),
            provider=cast(Any, None),
        ),
    )
    assert session.reasoning_effort == "low"
    assert any("仅支持 high" in msg for msg in renderer.warnings)
