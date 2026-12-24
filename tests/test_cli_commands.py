"""行模式接入斜杠命令表（commands）的测试：别名、新命令、提示词命令与补全上下文。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from xsgent import cli
from xsgent.agent.session import Session, SessionStore
from xsgent.app import commands
from xsgent.config import Settings


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch: Any, tmp_path: Path) -> None:
    """每个测试用独立的 XSGENT_HOME 与 HOME，运行数据写到临时目录。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)


class RecordRenderer:
    """记录行模式命令输出的假 renderer。"""

    def __init__(self) -> None:
        self.infos: list[str] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.names: tuple[str | None, str | None] | None = None
        self.context: tuple[str | None, str | None] | None = None

    def info(self, message: Any, **kwargs: Any) -> None:
        del kwargs
        self.infos.append(str(message))

    def error(self, message: Any, **kwargs: Any) -> None:
        del kwargs
        self.errors.append(str(message))

    def warning(self, message: Any, **kwargs: Any) -> None:
        del kwargs
        self.warnings.append(str(message))

    def text(self, message: Any, **kwargs: Any) -> None:
        del kwargs
        self.infos.append(str(message))

    def set_names(self, *, user_name: str | None = None, agent_name: str | None = None) -> None:
        self.names = (user_name, agent_name)

    def set_context(self, *, model: str | None = None, permission: str | None = None) -> None:
        self.context = (model, permission)


def _env(tmp_path: Path) -> tuple[Settings, SessionStore, Session, Path, RecordRenderer]:
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    root = tmp_path / "workspace"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    return settings, store, session, root, RecordRenderer()


async def _run(
    command: str,
    settings: Settings,
    store: SessionStore,
    session: Session,
    root: Path,
    renderer: RecordRenderer,
) -> tuple[Session, bool]:
    return await cli._handle_slash_command(
        command,
        settings=settings,
        session=session,
        store=store,
        root=root,
        renderer=cast(Any, renderer),
        provider=None,
        extensions=None,
    )


def test_slash_commands_catalog_contains_legacy_and_new_commands() -> None:
    """SLASH_COMMANDS 仍是 tuple，包含全部旧命令和命令表里的新命令。"""
    assert isinstance(cli.SLASH_COMMANDS, tuple)
    expected = {
        "/tools",
        "/permission",
        "/name",
        "/model",
        "/session",
        "/compact",
        "/goal",
        "/mcp",
        "/plugins",
        "/clear",
        "/exit",
        "/help",
        "/prompt",
        "/stats",
        "/checkpoints",
        "/rewind",
        "/history",
        "/swarm",
        "/jobs",
        "/remote",
        "/ssh",
        "/download",
        "/effort",
        "/providers",
        "/status",
        "/config",
        "/theme",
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
    }
    assert expected <= set(cli.SLASH_COMMANDS)
    assert len(cli.SLASH_COMMANDS) == len(set(cli.SLASH_COMMANDS))
    assert list(cli.SLASH_COMMANDS) == list(commands.names())


async def test_help_lists_catalog_commands(tmp_path: Path) -> None:
    """行模式 /help 由命令表生成，覆盖全部命令并保留旧测试依赖的 /goal 用法。"""
    settings, store, session, root, renderer = _env(tmp_path)

    _, keep = await _run("/help", settings, store, session, root, renderer)

    assert keep is True
    output = "\n".join(renderer.infos)
    assert "命令：" in output
    assert "/status" in output and "查看版本" in output
    assert "/init" in output and "/review" in output and "/download" in output
    assert "/goal [条件|pause|resume|clear|budget <N>]" in output


async def test_alias_commands_route_to_legacy_handlers(tmp_path: Path) -> None:
    """/quit、/permissions、/usage、/plugin 等别名在 _handle_slash_command 里生效。"""
    settings, store, session, root, renderer = _env(tmp_path)

    _, keep = await _run("/quit", settings, store, session, root, renderer)
    assert keep is False

    session, keep = await _run("/permissions read-only", settings, store, session, root, renderer)
    assert keep is True
    assert session.permission.describe() == "read-only"
    assert any("权限已切换为：read-only" in msg for msg in renderer.infos)

    session, _ = await _run("/usage", settings, store, session, root, renderer)
    assert not any("未知命令" in msg for msg in renderer.infos + renderer.errors)

    await _run("/plugin", settings, store, session, root, renderer)
    assert any("插件" in msg for msg in renderer.infos + renderer.errors)
    assert not any("未知命令" in msg for msg in renderer.infos + renderer.errors)


async def test_new_commands_dispatch_in_line_mode(tmp_path: Path, capsys: Any) -> None:
    """/status、/context、/rename、/effort、/export、/copy 走命令表 handler。"""
    settings, store, session, root, renderer = _env(tmp_path)

    await _run("/status", settings, store, session, root, renderer)
    status = renderer.infos[-1]
    assert "xsgent" in status
    assert "前端：line" in status
    assert session.id in status

    await _run("/context", settings, store, session, root, renderer)
    context = renderer.infos[-1]
    assert "上下文占用估算" in context
    assert "tokens" in context

    session, _ = await _run("/rename 新标题", settings, store, session, root, renderer)
    assert session.title == "新标题"

    session, _ = await _run("/effort low", settings, store, session, root, renderer)
    assert session.reasoning_effort == "low"
    assert any("思考强度已设为 low" in msg for msg in renderer.infos)

    session, _ = await _run("/export out.md", settings, store, session, root, renderer)
    exported = root / "out.md"
    assert exported.exists()
    assert session.id in exported.read_text(encoding="utf-8")

    session.append_message({"role": "assistant", "content": "要复制的回答"})
    session, _ = await _run("/copy", settings, store, session, root, renderer)
    assert any("已复制" in msg for msg in renderer.infos)
    assert "\x1b]52;" in capsys.readouterr().out

    await _run("/config", settings, store, session, root, renderer)
    assert any("提示：TUI / Web 里用 /config 打开设置页" in msg for msg in renderer.infos)

    await _run("/theme dark", settings, store, session, root, renderer)
    assert any("行模式不适用" in msg for msg in renderer.infos)


def test_slash_candidates_use_command_table_and_context(tmp_path: Path) -> None:
    """补全委托命令表；带 CompletionContext 时能给出工作区文件与检查点候选。"""
    settings, store, session, root, renderer = _env(tmp_path)
    del store, renderer
    (root / "note.txt").write_text("hi", encoding="utf-8")
    session.checkpoints.append({"index": 2})

    assert "/status" in cli._slash_candidates("/")
    assert cli._slash_candidates("/effort ") == ["default", *cli.EFFORT_LABELS]
    assert cli._slash_candidates("/effort h") == ["high"]
    assert cli._slash_candidates("/model ", settings) == ["default"]

    context = commands.CompletionContext(
        settings=settings, session=session, root=root, themes=("dark", "light")
    )
    assert cli._slash_candidates("/theme ", context=context) == ["dark", "light"]
    assert "note.txt" in cli._slash_candidates("/download ", context=context)
    assert cli._slash_candidates("/rewind ", context=context) == ["#2"]
    # 同时传 settings 与 context 时保留 context 的 session/root，只覆盖 settings
    assert cli._slash_candidates("/rewind ", settings, context) == ["#2"]


def test_skill_command_prefers_prompt_commands(tmp_path: Path) -> None:
    """skill_command 先展开提示词命令，再回退到 skill；未知命令返回 None。"""
    init_prompt = cli.skill_command("/init", "", tmp_path)
    review_prompt = cli.skill_command("/review", "src", tmp_path)
    alias_prompt = cli.skill_command("/code-review", "src", tmp_path)

    assert init_prompt is not None and "AGENTS.md" in init_prompt
    assert review_prompt is not None and "审查" in review_prompt and "src" in review_prompt
    assert alias_prompt == review_prompt
    assert cli.skill_command("/definitely-not-a-command", "", tmp_path) is None


async def test_run_agent_turn_read_only_strips_write_and_subagent_tools(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """/plan 使用 read_only_turn=True 时仅暴露只读工具，禁用写工具、命令与子代理。"""
    from collections.abc import AsyncIterator

    from xsgent.agent.tools import build_default_registry
    from xsgent.llm import AssistantTurn, StreamEvent, TokenUsage, TurnComplete

    seen_tools: list[dict[str, str]] = []

    class CaptureLLM:
        def __init__(self, _settings: Any) -> None:
            pass

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            del messages
            seen_tools.append(
                {t["function"]["name"]: t["function"].get("description", "") for t in (tools or [])}
            )
            yield TurnComplete(
                AssistantTurn(content="只读规划完成", tool_calls=[]),
                usage=TokenUsage(10, 5, 15),
            )

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cli, "LLM", CaptureLLM)

    class TurnRenderer(RecordRenderer):
        def start_status(self) -> None:
            pass

        def finish(self, *, completed: bool = True) -> None:
            del completed

        def notice(self, message: Any) -> None:
            self.infos.append(str(message))

        def status(self, *_a: Any, **_k: Any) -> None:
            pass

        def tool_call(self, *_a: Any, **_k: Any) -> None:
            pass

        def tool_result(self, *_a: Any, **_k: Any) -> None:
            pass

        def usage(self, *_a: Any, **_k: Any) -> None:
            pass

        def reasoning(self, *_a: Any, **_k: Any) -> None:
            pass

    settings, store, session, root, _ = _env(tmp_path)
    del store
    registry = build_default_registry(root)
    answer = await cli._run_agent_turn(
        settings,
        "做个计划",
        registry,
        session,
        cast(Any, TurnRenderer()),
        responders=[],
        read_only_turn=True,
    )
    assert answer == "只读规划完成"
    assert len(seen_tools) >= 1
    tool_map = seen_tools[0]
    tools = set(tool_map)
    assert {"read_file", "grep", "glob"} <= tools
    # 默认 defer_builtin_tools=True 时，outline 等低频只读内置工具经 mcp_search_tools 延迟暴露
    assert "outline" in tool_map.get("mcp_search_tools", "")
    assert not ({"write_file", "edit_file", "run_command", "subagent"} & tools)

    # 关闭延迟暴露时，outline 直接出现在只读工具列表中
    seen_tools.clear()
    await cli._run_agent_turn(
        settings.model_copy(update={"defer_builtin_tools": False}),
        "做个计划",
        registry,
        session,
        cast(Any, TurnRenderer()),
        responders=[],
        read_only_turn=True,
    )
    direct_tools = set(seen_tools[0])
    assert {"read_file", "grep", "glob", "outline"} <= direct_tools
    assert not ({"write_file", "edit_file", "run_command", "subagent"} & direct_tools)
