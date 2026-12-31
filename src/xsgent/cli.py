"""命令行入口：子命令 chat / run / resume / sessions，以及流式输出与工具循环。"""

from __future__ import annotations

import asyncio  # asyncio.run：创建事件循环并运行异步函数
import contextlib  # contextlib.suppress：忽略预热失败
import functools  # --remote 包装子命令
import json  # run --output-format json
import math
import os  # --remote 的密码环境变量
import sys  # 用来指定进程退出码、判断是否为终端
import time  # run 的耗时统计
from collections.abc import Callable, Sequence  # 回调与 responders 参数类型
from dataclasses import replace  # 补全上下文合并 settings
from datetime import datetime  # 会话时间展示
from pathlib import Path  # 工作目录路径类型
from typing import TYPE_CHECKING, Any  # readline 模块等“任意类型”

import click  # 命令行参数解析、子命令、错误提示
from rich.console import Console  # 终端输出（这里主要用来安全地打印文本）

from xsgent import __version__  # 启动横幅显示的版本号
from xsgent.agent.approval import ApprovalResponder  # 审批应答者类型
from xsgent.agent.cost import calculate_cost, cost_to_dict  # Token 费用折算
from xsgent.agent.loop import AgentError  # 循环错误
from xsgent.agent.permissions import (  # 权限预设与沙箱模式
    PRESETS,
    SandboxMode,
    confines_to_workspace,
)
from xsgent.agent.recovery import recover_interrupted_session
from xsgent.agent.sandbox_linux import (  # 沙箱后端探测与展示
    SandboxProvider,
    select_sandbox_provider,
)
from xsgent.agent.session import (
    Session,
    SessionError,
    SessionStore,
    is_temp_workspace,
)  # 会话与持久化
from xsgent.agent.tools import ToolRegistry  # 工具注册表
from xsgent.app import (
    commands,
    turns,
    zmodem,  # noqa: F401  # 保留供测试 monkeypatch cli.zmodem.send
)
from xsgent.app.inbox import InboxState, InboxStore
from xsgent.app.turns import (
    EFFORT_LABELS as EFFORT_LABELS,
)
from xsgent.app.turns import (
    GOAL_ARGUMENT_COMPLETIONS as GOAL_ARGUMENT_COMPLETIONS,
)
from xsgent.app.turns import (
    GOAL_CLEAR_ALIASES as GOAL_CLEAR_ALIASES,
)
from xsgent.app.turns import (
    ReasoningFolder as _ReasoningFolder,  # noqa: F401  # 兼容 tests/test_cli.py
)
from xsgent.app.turns import (
    download_command as download_command,
)
from xsgent.app.turns import (
    effective_effort as effective_effort,
)
from xsgent.app.turns import (
    effort_command as effort_command,
)
from xsgent.app.turns import (
    format_model_picker as _format_model_picker,  # noqa: F401  # 兼容 tests/test_model_catalog.py
)
from xsgent.app.turns import (
    format_time as _format_time,
)
from xsgent.app.turns import (
    handle_goal_command as _handle_goal_command,
)
from xsgent.app.turns import (
    handle_mcp_command as _handle_mcp_command,  # noqa: F401  # 兼容 tests/test_mcp.py
)
from xsgent.app.turns import (
    model_with_effort as model_with_effort,
)
from xsgent.app.turns import (
    print_permission_warning as _print_permission_warning,
)
from xsgent.app.turns import (
    print_plugins as _print_plugins,  # noqa: F401  # 兼容 tests/test_plugins.py
)
from xsgent.app.turns import (
    providers_command as providers_command,
)
from xsgent.app.turns import (
    remote_status_text as remote_status_text,
)
from xsgent.app.turns import (
    resolve_model_argument as _resolve_model_argument,  # noqa: F401  # 兼容 test_model_catalog
)
from xsgent.app.turns import (
    sandbox_backend_text as _sandbox_backend_text,
)
from xsgent.app.turns import (
    session_stats_text as session_stats_text,
)
from xsgent.app.turns import (
    skill_command as skill_command,
)
from xsgent.app.turns import (
    successor_session as _successor_session,
)
from xsgent.app.turns import (
    swarm_command as swarm_command,
)
from xsgent.app.turns import (
    swarm_kwargs as _swarm_kwargs,
)
from xsgent.app.turns import (
    system_prompt_preview as system_prompt_preview,
)
from xsgent.config import (  # 配置加载与模型名校验
    ConfigError,
    Settings,
    find_model_price,
    load_settings,
    model_display,
    xsgent_home,
)
from xsgent.extensions.runtime import ExtensionRuntime  # 插件与 MCP 扩展运行时
from xsgent.llm import LLM, LLMError, TokenUsage  # 模型客户端、请求错误与用量结构
from xsgent.remote.active import (  # 本地或远程（--remote、/remote）工作区
    origin_for,
    workspace_for,
    workspace_registry,
)
from xsgent.render import (  # 终端输出的角色化排版
    ChatRenderer,
    TerminalRenderer,
    default_status_enabled,
    format_count,
)

if TYPE_CHECKING:
    from xsgent.attachments import Attachment
    from xsgent.remote.client import RemoteWorkspace
    from xsgent.remote.target import RemoteTarget


async def _run_agent_turn(
    settings: Settings,
    question: str,
    registry: ToolRegistry,
    session: Session,
    printer: ChatRenderer,
    *,
    attachments: Sequence[Attachment] = (),
    responders: Sequence[ApprovalResponder] | None = None,
    extensions: ExtensionRuntime | None = None,
    take_interjections: Callable[[], list[str]] | None = None,
    swarm_workers: int | None = None,
    swarm_budget: int | None = None,
    swarm_context: Any = None,
    output_schema: dict[str, Any] | None = None,
    read_only_turn: bool = False,
    request_id: str = "",
    max_turns_override: int | None = None,
    max_budget_usd: float | None = None,
) -> str | None:
    """运行回合（委托 :func:`xsgent.app.turns.run_agent_turn`，保留本模块 hook 点）。"""
    return await turns.run_agent_turn(
        settings,
        question,
        registry,
        session,
        printer,
        attachments=attachments,
        responders=responders,
        extensions=extensions,
        take_interjections=take_interjections,
        swarm_workers=swarm_workers,
        swarm_budget=swarm_budget,
        swarm_context=swarm_context,
        output_schema=output_schema,
        read_only_turn=read_only_turn,
        request_id=request_id,
        max_turns_override=max_turns_override,
        max_budget_usd=max_budget_usd,
        unlocked_runner=_run_agent_turn_unlocked,
    )


async def _run_agent_turn_unlocked(
    settings: Settings,
    question: str,
    registry: ToolRegistry,
    session: Session,
    printer: ChatRenderer,
    *,
    attachments: Sequence[Attachment] = (),
    responders: Sequence[ApprovalResponder] | None = None,
    extensions: ExtensionRuntime | None = None,
    take_interjections: Callable[[], list[str]] | None = None,
    swarm_workers: int | None = None,
    swarm_budget: int | None = None,
    swarm_context: Any = None,
    output_schema: dict[str, Any] | None = None,
    read_only_turn: bool = False,
    request_id: str = "",
    max_turns_override: int | None = None,
    max_budget_usd: float | None = None,
) -> str | None:
    """无租约回合执行（委托 :func:`xsgent.app.turns.run_agent_turn_unlocked`）。"""
    limits: dict[str, Any] = {}
    if max_turns_override is not None:
        limits["max_turns_override"] = max_turns_override
    if max_budget_usd is not None:
        limits["max_budget_usd"] = max_budget_usd
    return await turns.run_agent_turn_unlocked(
        settings,
        question,
        registry,
        session,
        printer,
        attachments=attachments,
        responders=responders,
        extensions=extensions,
        take_interjections=take_interjections,
        swarm_workers=swarm_workers,
        swarm_budget=swarm_budget,
        swarm_context=swarm_context,
        output_schema=output_schema,
        read_only_turn=read_only_turn,
        request_id=request_id,
        llm_cls=LLM,
        is_interactive=_stdin_is_interactive,
        **limits,
    )


async def _compact_session_turn(
    settings: Settings,
    session: Session,
    renderer: ChatRenderer,
    instruction: str,
) -> None:
    """手动 /compact（委托 :func:`xsgent.app.turns.compact_session_turn`）。"""
    await turns.compact_session_turn(
        settings,
        session,
        renderer,
        instruction,
        llm_cls=LLM,
    )


def _stdin_is_interactive() -> bool:
    """只有真正的终端才注册终端应答者；管道/重定向按无审批通道处理。"""
    return sys.stdin.isatty()


def _load_settings() -> Settings:
    """读取配置；失败时转成 Click 的错误（退出码 1）。"""
    from urllib.parse import urlsplit

    from xsgent.logs import get_logger

    log = get_logger("cli")
    try:
        settings = load_settings()
    except ConfigError as exc:
        log.error("配置加载失败：%s", exc)
        raise click.ClickException(str(exc)) from exc
    log.info(
        "配置 model=%s api=%s proxy=%s judge=%s mcp=%s plugins=%s",
        settings.model,
        urlsplit(settings.base_url).hostname,  # 只记主机名，不记完整地址与密钥
        "有" if settings.proxy else "无",
        settings.judge_model or "-",
        [server.name for server in settings.mcp_servers if server.enabled] or "-",
        [plugin.name for plugin in settings.plugins] or "-",
    )
    return settings


def _select_session(
    store: SessionStore,
    root: Path,
    *,
    session_id: str | None = None,
    resume_id: str | None = None,
    continue_latest: bool = False,
) -> Session:
    """按 --session / --resume / --continue 选择会话；都没给就新建。"""
    if session_id is not None and resume_id is not None:
        raise click.UsageError("--session 和 --resume 只能选一个")
    target = session_id if session_id is not None else resume_id
    if continue_latest and target is not None:
        raise click.UsageError("--continue 不能和 --session/--resume 同时使用")
    try:
        if target is not None:
            return store.load(target)  # 从 JSONL 重放历史
        if continue_latest:
            return store.load(
                store.latest(root, remote=origin_for(root)).id
            )  # 当前目录最近使用的会话
        return store.create(root, remote=origin_for(root))  # 新建并写入 meta 行
    except SessionError as exc:
        raise click.ClickException(str(exc)) from exc


def _complete_session_id(
    _ctx: click.Context, _param: click.Parameter, incomplete: str
) -> list[str]:
    """Tab 补全会话 id：按前缀过滤，失败时静默返回空列表（不让补全报错）。"""
    try:
        return [
            session_id
            for session_id in SessionStore().list_ids()
            if session_id.startswith(incomplete)
        ]
    except Exception:  # 补全只是辅助功能，任何异常都当“没有候选”
        return []


def _announce_session(session: Session, renderer: ChatRenderer, *, resumed: bool) -> None:
    """启动时显示会话 id；恢复时附带消息数。"""
    if resumed:
        renderer.info(f"已恢复会话：{session.id}（{len(session.messages)} 条消息）")
    else:
        renderer.info(f"会话：{session.id}")
    if session.title:
        renderer.info(f"标题：{session.title}")


def _cwd_change_notice(session: Session, cwd: Path, *, resumed: bool) -> str | None:
    """恢复本机会话且 --cwd 与会话记录目录不同：提示权限边界按当前目录计算。"""
    if not resumed or session.remote is not None or not session.cwd:
        return None
    try:
        recorded = Path(session.cwd).resolve()
    except OSError:
        return None
    current = cwd.resolve()
    if recorded == current:
        return None
    return (
        f"提示：会话创建时的工作目录为 {session.cwd}，本次在 {current} 启动；"
        "权限边界按当前 --cwd 计算。"
    )


def _banner_headline(
    settings: Settings,
    session: Session,
    cwd: Path,
    provider: SandboxProvider | None,
) -> str:
    """启动横幅第一行：版本、当前模型、权限、沙箱与目录。"""
    model = session.model or settings.model
    return (
        f"v{__version__} · 模型 {model_display(settings, model)}"
        f" · 权限 {session.permission.describe()}"
        f" · 沙箱 {_sandbox_backend_text(provider)}"
        f" · 目录 {cwd}"
    )


def _banner_session_line(session: Session, *, resumed: bool) -> str:
    """启动横幅第二行：会话 id、消息数（恢复时）与标题。"""
    if resumed:
        text = f"已恢复会话：{session.id}（{len(session.messages)} 条消息）"
    else:
        text = f"会话：{session.id}"
    if session.title:
        text += f" · 标题：{session.title}"
    return text


def _idle_hint_text(settings: Settings, session: Session) -> str:
    """行模式空闲提示行：模型、权限、累计用量与常用斜杠快捷键。"""
    model = session.model or settings.model
    return (
        f"模型 {model_display(settings, model)} · 权限 {session.permission.describe()}"
        f" · 用量 {format_count(session.usage.total_tokens)}"
        " · /model 模型 · /permission 权限 · /help 命令"
    )


def _apply_permission_option(session: Session, permission: str | None, settings: Settings) -> None:
    """显式传入 --permission 时切换会话权限；未传时沿用会话已保存的状态。"""
    if permission is None:
        return
    if permission == "auto" and not settings.auto_review.enabled:
        raise click.ClickException(
            "auto 预设是实验性功能，需要先在配置文件启用 [auto_review] enabled = true。"
        )
    try:
        session.set_permission(permission)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc


def _apply_name_options(
    session: Session,
    settings: Settings,
    *,
    is_new: bool,
    user_name: str | None,
    agent_name: str | None,
) -> None:
    """应用 CLI 名称选项；新会话还会采用配置里的默认名称。"""
    target_user = user_name if user_name is not None else (settings.user_name if is_new else None)
    target_agent = (
        agent_name if agent_name is not None else (settings.agent_name if is_new else None)
    )
    if target_user is None and target_agent is None:
        return
    try:
        session.set_names(user_name=target_user, agent_name=target_agent)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc


def _input_prompt(user_name: str) -> str:
    """交互输入的纯文本提示符，避免终端/readline 把 ANSI 转义显示成字符。"""
    return f"{user_name} › "


def _continues(line: str) -> bool:
    """行尾是单个反斜杠：还没写完，接着读下一行（成对的反斜杠是想输入反斜杠本身）。"""
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def _read_line(user_name: str) -> str:
    """读取一条聊天输入；单独成函数，测试时可以替换掉。

    行尾写一个 ``\\`` 再回车是续行：继续读下一行（提示符 ``… ``），拼成多行一起提交。
    """
    line = input(_input_prompt(user_name))
    parts: list[str] = []
    while _continues(line):
        parts.append(line[:-1])
        line = input("… ")
    return "\n".join([*parts, line])


# 交互模式里 /help 列出的斜杠命令；补全候选按命令表顺序展示
SLASH_COMMANDS = commands.names()
REMOTE_SUBCOMMANDS = ("cd", "status", "off")


def _slash_candidates(
    line: str,
    settings: Settings | None = None,
    context: commands.CompletionContext | None = None,
    extensions: ExtensionRuntime | None = None,
) -> list[str]:
    """按当前输入行给出要替换“当前词”的斜杠命令候选（委托命令表）。"""
    if context is None:
        effective = commands.CompletionContext(settings=settings, extensions=extensions)
    else:
        effective = replace(context, settings=settings) if settings is not None else context
        if extensions is not None and effective.extensions is None:
            effective = replace(effective, extensions=extensions)
    return commands.candidates(line, effective)


def _make_slash_completer(
    readline_module: Any,
    settings: Settings | None = None,
    extensions: ExtensionRuntime | None = None,
    context_provider: Callable[[], commands.CompletionContext] | None = None,
) -> Any:
    """创建 readline 补全器：state==0 时按整行重算候选，后续 state 依次返回。"""
    matches: list[str] = []

    def complete(text: str, state: int) -> str | None:
        nonlocal matches
        if state == 0:
            line = readline_module.get_line_buffer()
            suffix = " " if " " not in line else ""
            matches = [
                candidate + suffix
                for candidate in _slash_candidates(
                    line,
                    settings,
                    context_provider() if context_provider else None,
                    extensions=extensions,
                )
                if candidate.startswith(text)
            ]
        return matches[state] if state < len(matches) else None

    return complete


def _enable_slash_completion(
    readline_module: Any,
    settings: Settings | None = None,
    extensions: ExtensionRuntime | None = None,
    context_provider: Callable[[], commands.CompletionContext] | None = None,
) -> None:
    """在交互输入里启用斜杠命令补全；失败只影响体验，不影响聊天。"""
    try:
        # 只按空白切词，否则默认分隔符会把 / 和 - 当成词边界
        readline_module.set_completer_delims(" \t\n")
        readline_module.set_completer(
            _make_slash_completer(readline_module, settings, extensions, context_provider)
        )
        readline_module.parse_and_bind("tab: complete")
    except (AttributeError, ValueError):
        pass


def _input_history_path() -> Path:
    """readline 历史文件：~/.xsgent/history。"""
    return xsgent_home() / "history"


def _load_input_history(
    settings: Settings | None = None,
    extensions: ExtensionRuntime | None = None,
    context_provider: Callable[[], commands.CompletionContext] | None = None,
) -> Any | None:
    """在真正的终端里启用 readline 输入历史和斜杠命令补全；否则返回 None。"""
    if not sys.stdin.isatty():
        return None  # 管道 / 测试环境不需要行编辑，也不碰用户的历史文件
    try:
        import readline
    except ImportError:
        return None
    try:
        path = _input_history_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        readline.read_history_file(path)  # pyright: ignore[reportAttributeAccessIssue]
    except OSError:
        pass  # 第一次运行还没有历史文件，忽略即可
    # Windows 没有内置 readline，运行时不会走到这里；类型存根只声明 POSIX 属性
    readline.set_history_length(1000)  # pyright: ignore[reportAttributeAccessIssue]
    _enable_slash_completion(readline, settings, extensions, context_provider)
    return readline


def _save_input_history(readline_module: Any | None) -> None:
    """退出聊天时把本次输入历史写回文件。"""
    if readline_module is None:
        return
    try:
        path = _input_history_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        readline_module.write_history_file(path)
    except OSError:
        pass


async def _handle_slash_command(
    command: str,
    *,
    settings: Settings,
    session: Session,
    store: SessionStore,
    root: Path,
    renderer: ChatRenderer,
    provider: SandboxProvider | None,
    extensions: ExtensionRuntime | None = None,
) -> tuple[Session, bool]:
    """处理斜杠命令（委托 :func:`xsgent.app.turns.handle_slash_command`）。"""
    return await turns.handle_slash_command(
        command,
        settings=settings,
        session=session,
        store=store,
        root=root,
        renderer=renderer,
        provider=provider,
        extensions=extensions,
        llm_cls=LLM,
    )


def _chat_remote_command(argument: str, local_root: Path, renderer: ChatRenderer) -> Path | None:
    """行模式的 /remote：连接、换目录或断开；返回新的工作区根，没有切换时返回 None。"""
    from xsgent.remote.active import active, set_active
    from xsgent.remote.protocol import RemoteError
    from xsgent.remote.target import RemoteTarget

    current = active()
    action, _, rest = argument.partition(" ")
    rest = rest.strip()
    if action == "status":
        renderer.info(remote_status_text())
        return None
    if action in ("off", "cd") and current is None:
        renderer.info("当前没有远程连接；/remote 连接。")
        return None
    if action == "off":
        assert current is not None
        set_active(None)
        current.close()
        renderer.info(f"已断开 {current.target.origin}，回到本机工作区：{local_root}")
        return local_root
    try:
        if action == "cd":
            assert current is not None
            path, folders = asyncio.run(current.browse(rest or "."))
            if not rest:
                names = "\n".join(f"  {name}/" for name in folders if not name.startswith("."))
                renderer.info(f"{path} 下的目录：\n{names}\n/remote cd <目录> 切换工作区。")
                return None
            workspace = current.moved(path)
            try:
                workspace.start()
            except BaseException:
                workspace.close()
                raise
        else:
            if not argument:
                if not _stdin_is_interactive():
                    renderer.error("用法：/remote 账号@IP[:目录]")
                    return None
                argument = click.prompt("账号@IP（可加 :目录）")
            workspace = _open_remote(RemoteTarget.parse_login(argument), renderer.info)
    except (KeyboardInterrupt, click.Abort):
        renderer.info("已取消。")
        return None
    except (RemoteError, ValueError) as exc:
        renderer.error(str(exc))
        return None
    set_active(workspace)
    if current is not None:
        current.close()
    renderer.info(f"已连接：{workspace.describe()}")
    renderer.info(f"工作区：{workspace.root}；/remote cd <目录> 更换，/remote off 断开。")
    return workspace.root


def _chat_loop(
    settings: Settings,
    root: Path,
    store: SessionStore,
    session: Session,
    renderer: TerminalRenderer,
    provider: SandboxProvider | None,
    extensions: ExtensionRuntime | None = None,
) -> None:
    """交互模式：反复读取用户输入，每行一轮对话；斜杠命令在本地处理。"""
    # 启动时就是 --remote 的话，断开后回到启动命令所在的目录
    local_root = root if workspace_for(root) is None else Path.cwd()

    def completion_context() -> commands.CompletionContext:
        return commands.CompletionContext(
            root=root, session=session, store=store, settings=settings, extensions=extensions
        )

    readline_module = _load_input_history(context_provider=completion_context)
    try:
        while True:
            renderer.idle_status(_idle_hint_text(settings, session))
            try:
                line = _read_line(session.user_name)  # 阻塞等待用户输入
            except EOFError:  # Ctrl-D：标准输入结束
                renderer.info("已退出。")
                return
            except KeyboardInterrupt:  # Ctrl-C：直接退出聊天
                renderer.info("已退出。")
                return

            text = line.strip()
            if not text:  # 空行忽略
                continue

            question: str | None
            read_only_turn = False
            if text.startswith("/"):  # 斜杠命令不发给模型
                name, _, argument = text.partition(" ")
                extra_commands = extensions.commands if extensions is not None else None
                canonical = commands.resolve(name, extra_commands)
                swarm_workers = None
                swarm_budget = None
                swarm_context = None
                if canonical == "/goal":
                    # /goal 设置/恢复时会返回要立即运行的提问文本
                    question = _handle_goal_command(
                        argument.strip(),
                        session=session,
                        renderer=renderer,
                        max_rounds=settings.goal_max_rounds,
                    )
                elif canonical == "/swarm":
                    parsed = swarm_command(argument, session, renderer)
                    if parsed is not None:
                        question, swarm_workers, swarm_budget, swarm_context = parsed
                    else:
                        question = None
                elif canonical == "/remote":
                    question = None
                    new_root = _chat_remote_command(argument.strip(), local_root, renderer)
                    if new_root is not None:
                        root, provider = new_root, workspace_provider()
                        session = _successor_session(store, root, session)
                        renderer.info(f"已开始新会话：{session.id}")
                elif (
                    prompt_text := commands.prompt_for(
                        canonical, argument.strip(), root, extra_commands
                    )
                ) is not None:
                    # 内置提示词命令（/plan、/init、/review 等）与插件 prompt_template 命令
                    question = prompt_text
                    if canonical == "/plan":
                        read_only_turn = True
                elif canonical not in commands.names(extra_commands) and (
                    skill_question := skill_command(
                        name, argument, root, session=session, extensions=extensions
                    )
                ):
                    question = skill_question
                else:
                    previous = session
                    session, keep_going = asyncio.run(
                        _handle_slash_command(
                            text,
                            settings=settings,
                            session=session,
                            store=store,
                            root=root,
                            renderer=renderer,
                            provider=provider,
                            extensions=extensions,
                        )
                    )
                    if not keep_going:
                        return
                    if session is not previous:
                        renderer.set_names(
                            user_name=session.user_name, agent_name=session.agent_name
                        )
                        renderer.set_context(
                            model=session.model or settings.model,
                            permission=session.permission.describe(),
                        )
                    question = None
                if question is None:
                    continue
            else:
                question = text
                swarm_workers = None
                swarm_budget = None
                swarm_context = None

            # 一轮对话：每次 asyncio.run 使用新的事件循环和新的 LLM 客户端
            try:
                registry = workspace_registry(
                    root,
                    command_timeout=settings.command_timeout_seconds,
                    confine_to_root=confines_to_workspace(session.permission),
                    provider=provider,
                    web_search=settings.web_search,
                    additional_roots=settings.additional_dirs,
                )
                turn_kwargs = _swarm_kwargs(
                    swarm_workers, budget=swarm_budget, context=swarm_context
                )
                if read_only_turn:
                    turn_kwargs["read_only_turn"] = True
                asyncio.run(
                    _run_agent_turn(
                        settings,
                        question,
                        registry,
                        session,
                        renderer,
                        extensions=extensions,
                        **turn_kwargs,
                    )
                )
            except LLMError as exc:  # 模型请求失败：打印错误，聊天继续
                renderer.error(f"错误：{exc}")
            except AgentError as exc:  # 达到最大轮数等循环错误
                renderer.error(f"错误：{exc}")
            except KeyboardInterrupt:  # 本轮执行中按 Ctrl-C：取消本轮，回到输入提示
                renderer.info(renderer.cancel_message(), style="yellow")
    finally:
        _save_input_history(readline_module)  # /exit、Ctrl-D、异常退出都保存历史


def _start_chat(
    settings: Settings,
    cwd: Path,
    store: SessionStore,
    session: Session,
    console: Console,
    *,
    resumed: bool,
    status_enabled: bool,
) -> None:
    """打印会话信息并进入交互循环；chat / resume 共用。"""
    renderer = TerminalRenderer(
        console,
        user_name=session.user_name,
        agent_name=session.agent_name,
        status_enabled=status_enabled,
    )
    provider = workspace_provider()
    renderer.banner(
        _banner_headline(settings, session, cwd, provider),
        _banner_session_line(session, resumed=resumed),
    )
    cwd_notice = _cwd_change_notice(session, cwd, resumed=resumed)
    if cwd_notice:
        renderer.info(cwd_notice)
    _print_permission_warning(
        session.permission,
        renderer,
        provider,
        show_backend=False,
        auto_review_enabled=settings.auto_review.enabled,
    )
    inbox = InboxStore(store.directory)
    try:
        lease_store = session.store if session.store is not None else store
        lease_held = session.remote is None and lease_store.is_lease_held(session.id)
        if session.remote is None and not lease_held and session.depth == 0:
            report = recover_interrupted_session(session, persist=True, check_lease=True)
            # recover_interrupted_session 检测到活跃租约时不会持久化；再确认一次租约，
            # 避免检查与恢复之间另一进程刚抢到租约，把对方队列误降级为恢复暂存。
            lease_blocked = report.had_dangling and not report.persisted
            if not lease_blocked and not lease_store.is_lease_held(session.id):
                inbox.recover_to_staged(session.id, interrupted_claim=report.interrupted_claim)
        pending = inbox.list_items(session.id, states=[InboxState.STAGED])
        if pending:
            renderer.notice(
                f"检测到 {len(pending)} 条待确认的暂存/中断恢复消息"
                "（可在 TUI / Web 中确认发送或丢弃），CLI 不会自动发送。"
            )
        extensions = ExtensionRuntime.create(settings, cwd)
        if extensions is not None:
            for message in extensions.take_notices():  # 插件激活失败等启动提示
                renderer.notice(message)
        try:
            _chat_loop(settings, cwd, store, session, renderer, provider, extensions)
        finally:
            if extensions is not None:
                extensions.close()  # 关闭 MCP 服务器子进程与连接
    finally:
        inbox.close()


def _status_enabled(console: Console, no_status: bool) -> bool:
    """CLI 的状态行开关：--no-status 优先，其余按终端能力判断。"""
    if no_status:
        return False
    return default_status_enabled(console)


def workspace_provider() -> SandboxProvider | None:
    """沙箱后端：远程模式下报告远端宿主的后端，否则探测本机。"""
    from xsgent.remote.active import active

    if active() is not None:
        from xsgent.remote.active import workspace_provider as remote_provider

        return remote_provider()
    return select_sandbox_provider()


def _open_remote(target: RemoteTarget, notice: Callable[[str], None]) -> RemoteWorkspace:
    """连接远端：先用密钥（或环境变量里的密码），被拒绝且在终端里时才询问密码。"""
    from xsgent.remote.client import PASSWORD_ENV, RemoteWorkspace
    from xsgent.remote.protocol import RemoteError

    password = os.environ.get(PASSWORD_ENV)
    notice(f"连接远程工作区 {target.display()} …")
    while True:
        workspace = RemoteWorkspace(target, password=password, notice=notice)
        try:
            workspace.start()
            return workspace
        except RemoteError as exc:
            workspace.close()
            denied = "Permission denied" in str(exc) or "Too many authentication" in str(exc)
            if password is not None or not denied or not _stdin_is_interactive():
                raise RemoteError(f"无法连接远程工作区：{exc}") from exc
        except BaseException:  # 连接中按 Ctrl-C：不留下半开的连接
            workspace.close()
            raise
        password = click.prompt(f"{target.destination} 的密码", hide_input=True, err=True)


def _connect_remote(ctx: click.Context, param: click.Parameter, value: str | None) -> None:
    """--remote：解析参数时就连上远端（部署宿主、认证），登记为当前工作区。"""
    del ctx, param
    if not value:
        return
    from xsgent.remote.active import set_active
    from xsgent.remote.protocol import RemoteError
    from xsgent.remote.target import RemoteTarget

    try:
        target = RemoteTarget.parse(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--remote") from exc

    def notice(text: str) -> None:
        click.echo(text, err=True)

    try:
        workspace = _open_remote(target, notice)
    except RemoteError as exc:
        raise click.ClickException(str(exc)) from exc
    set_active(workspace)
    notice(f"已连接：{workspace.describe()}")


def _session_root(session: Session, cwd: Path) -> Path:
    """会话实际要用的工作区根：远端会话先连上它所属的机器和目录，本机会话就是 cwd。

    不能拿 cwd 直接跑远端会话：那样会在本机目录里执行，改错机器上的文件。
    """
    if session.remote is None:
        return cwd
    from xsgent.remote.active import active, set_active
    from xsgent.remote.protocol import RemoteError
    from xsgent.remote.target import RemoteTarget

    current = active()
    target = RemoteTarget.at(session.remote, session.cwd)
    if current is not None:
        if current.target.origin != session.remote:
            raise click.ClickException(
                f"该会话属于 {target.display()}，与 --remote / XSGENT_REMOTE 指定的"
                f" {current.target.display()} 不是同一台机器；去掉该设置即可自动连接"
            )
        if str(current.root) == session.cwd:
            return current.root
    try:
        if current is None:
            workspace = _open_remote(target, lambda text: click.echo(text, err=True))
        else:  # 同一台机器的另一个目录：沿用已有凭据
            workspace = current.moved(session.cwd)
            try:
                workspace.start()
            except BaseException:
                workspace.close()
                raise
    except RemoteError as exc:
        raise click.ClickException(str(exc)) from exc
    if str(workspace.root) != session.cwd:
        workspace.close()
        raise click.ClickException(f"会话目录 {session.cwd} 现在指向 {workspace.root}，未打开")
    set_active(workspace)
    if current is not None:
        current.close()
    click.echo(f"已连接：{workspace.describe()}", err=True)
    return workspace.root


def _common_options(func: Any) -> Any:
    """给子命令加上公共的 --cwd / --permission / 名称 / --remote 选项。"""

    command = func  # 下面 func 会被重新赋值，闭包里固定住原始命令函数

    @functools.wraps(command)
    def with_workspace(*args: Any, **kwargs: Any) -> Any:
        from xsgent.remote.active import workspace_for, workspace_root

        worktree_name = kwargs.pop("worktree_name", None)
        if isinstance(kwargs.get("cwd"), Path):
            kwargs["cwd"] = workspace_root(kwargs["cwd"])  # --remote 时换成远端工作区根
        if worktree_name is not None:
            _enter_session_worktree(kwargs, worktree_name, workspace_for)
        return command(*args, **kwargs)

    func = click.option(
        "--remote",
        metavar="USER@HOST:PATH",
        envvar="XSGENT_REMOTE",
        expose_value=False,
        callback=_connect_remote,
        help=(
            "远程工作区：通过 SSH 在另一台机器上执行所有工作区操作（文件、搜索、命令、git），"
            "例如 user@10.0.0.5:~/proj 或 ssh://user@host:2222/path。"
            "沿用 ~/.ssh 配置与密钥；需要密码时交互输入或设置 XSGENT_SSH_PASSWORD。"
        ),
    )(with_workspace)
    func = click.option(
        "--no-status",
        is_flag=True,
        default=False,
        help=("关闭任务运行状态行与耗时脚注（仅行模式 TTY 生效；也可设 XSGENT_STATUS=off）。"),
    )(func)
    func = click.option(
        "--agent-name",
        default=None,
        help="聊天中显示的助手名称（新会话默认取配置 agent_name，恢复会话沿用保存值）。",
    )(func)
    func = click.option(
        "--user-name",
        default=None,
        help="聊天中显示的用户名称（新会话默认取配置 user_name，恢复会话沿用保存值）。",
    )(func)
    func = click.option(
        "--permission",
        type=click.Choice([*PRESETS, "strict-on", "strict-off", "network-allow", "network-deny"]),
        default=None,
        help=(
            "权限预设：read-only 只读（命令在沙箱中执行但写入被拒）；"
            f"workspace-write 工作区和 {'%TEMP%' if os.name == 'nt' else '/tmp'} 可写"
            "（命令在沙箱中执行）；"
            "danger-full-access 跳过沙箱与审批并放开路径限制。"
            "未指定时新会话用 workspace-write，恢复会话沿用已保存状态。"
        ),
    )(func)
    func = click.option(
        "--cwd",
        type=click.Path(
            exists=True, file_okay=False, dir_okay=True, path_type=Path, resolve_path=True
        ),
        default=".",
        show_default=True,
        help="工作目录；默认情况下工具只能访问该目录内的文件（danger-full-access 除外）。",
    )(func)
    func = click.option(
        "-w",
        "--worktree",
        "worktree_name",
        is_flag=False,
        flag_value="",
        default=None,
        metavar="[NAME]",
        help=(
            "在独立 git worktree（.xsgent/worktrees/<NAME>，分支 xsgent/<NAME>）中新建会话，"
            "起始内容为当前工作区快照（含未提交改动）；不写名字时自动生成。"
        ),
    )(func)
    return func


def _enter_session_worktree(
    kwargs: dict[str, Any], name: str, workspace_for: Callable[[Path], Any]
) -> None:
    """--worktree：建好独立 worktree 并把本次命令的工作目录换过去。"""
    from xsgent.agent.git_state import GitStateError, create_worktree, subpath_in_worktree

    cwd: Path = kwargs["cwd"]
    if workspace_for(cwd) is not None:
        raise click.UsageError("--worktree 不能与远程工作区（--remote）同时使用")
    if any(kwargs.get(key) for key in ("session_id", "resume_id", "continue_latest")):
        raise click.UsageError(
            "--worktree 用于新建会话，不能与 --session/--resume/--continue 同时使用"
        )
    label = name.strip() or f"wt-{datetime.now():%m%d-%H%M%S}"
    try:
        worktree = create_worktree(cwd, label)
    except (GitStateError, OSError) as exc:
        raise click.ClickException(f"创建 worktree 失败：{exc}") from exc
    kwargs["cwd"] = subpath_in_worktree(worktree, cwd)
    click.echo(
        f"worktree：{worktree.path}（分支 {worktree.branch}）；退出后用 "
        f"git worktree remove {worktree.path} 清理",
        err=True,
    )


def _add_session_options(func: Any) -> Any:
    """给 chat / run 加上会话选择选项。"""
    func = click.option(
        "-c",
        "--continue",
        "continue_latest",
        is_flag=True,
        help="继续当前工作目录最近一次会话。",
    )(func)
    func = click.option(
        "--resume",
        "resume_id",
        default=None,
        shell_complete=_complete_session_id,
        help="--session 的别名：恢复指定会话。",
    )(func)
    func = click.option(
        "--session",
        "session_id",
        default=None,
        shell_complete=_complete_session_id,
        help="恢复已有会话：传入之前显示的会话 id。",
    )(func)
    return func


class _LazyGroup(click.Group):
    """支持按需加载重量级子命令的 Click Group（避免 --help 与常规子命令提前导入）。"""

    def __init__(
        self,
        *args: Any,
        lazy_subcommands: dict[str, tuple[str, str, str]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._lazy_subcommands: dict[str, tuple[str, str, str]] = dict(
            lazy_subcommands or {}
        )

    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted({*super().list_commands(ctx), *self._lazy_subcommands})

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        existing = super().get_command(ctx, cmd_name)
        if existing is not None:
            return existing
        spec = self._lazy_subcommands.get(cmd_name)
        if spec is None:
            return None
        import importlib

        module_name, attr_name, _help = spec
        module = importlib.import_module(module_name)
        cmd = getattr(module, attr_name)
        self.add_command(cmd, cmd_name)
        return cmd

    def format_commands(
        self, ctx: click.Context, formatter: click.HelpFormatter
    ) -> None:
        rows: list[tuple[str, str]] = []
        for subcommand in self.list_commands(ctx):
            if subcommand in self.commands:
                cmd = self.commands[subcommand]
                if cmd.hidden:
                    continue
                rows.append((subcommand, cmd.get_short_help_str()))
            elif subcommand in self._lazy_subcommands:
                rows.append((subcommand, self._lazy_subcommands[subcommand][2]))
        if rows:
            with formatter.section("Commands"):
                formatter.write_dl(rows)


@click.group(
    cls=_LazyGroup,
    lazy_subcommands={
        "update": (
            "xsgent.update_cli",
            "update_group",
            "统一管理 xsgent 本机受管 Web 更新中心（0046）。",
        ),
    },
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.version_option(version=__version__, prog_name="xsgent")
@click.pass_context
def main(ctx: click.Context) -> None:
    """本地优先的 Coding Agent Harness。

    chat / run / resume / sessions 管理任务与会话；tui / web 提供交互界面；
    branch / worktree / audit 管理分支协作、工作区和证据；remote 连接 SSH 工作区。

    运行日志在 ~/.xsgent/logs/xsgent.log，级别与大小上限见 config.toml 的 [log]。
    """
    # The supervised update client is intentionally exempt from writer leases:
    # no application log or configuration writes may occur in its process.
    if ctx.invoked_subcommand == "update":
        return
    import os

    from xsgent.logs import get_logger, setup_logging

    config = setup_logging()
    get_logger("cli").info(
        "启动 xsgent %s 子命令=%s 参数=%s pid=%d cwd=%s 日志上限=%.1fMB×%d",
        __version__,
        ctx.invoked_subcommand,
        sys.argv[2:],
        os.getpid(),
        Path.cwd(),
        config.max_bytes / 1024 / 1024,
        config.backup_count + 1,
    )


@main.command()
@_common_options
@_add_session_options
def chat(
    cwd: Path,
    permission: str | None,
    user_name: str | None,
    agent_name: str | None,
    session_id: str | None,
    resume_id: str | None,
    continue_latest: bool,
    no_status: bool,
) -> None:
    """进入交互对话模式；不带会话选项时新建会话。"""
    settings = _load_settings()
    console = Console(markup=False, highlight=False, soft_wrap=True)
    store = SessionStore()
    session = _select_session(
        store,
        cwd,
        session_id=session_id,
        resume_id=resume_id,
        continue_latest=continue_latest,
    )
    cwd = _session_root(session, cwd)
    resumed = session_id is not None or resume_id is not None or continue_latest
    _apply_permission_option(session, permission, settings)
    _apply_name_options(
        session,
        settings,
        is_new=not resumed,
        user_name=user_name,
        agent_name=agent_name,
    )
    _start_chat(
        settings,
        cwd,
        store,
        session,
        console,
        resumed=resumed,
        status_enabled=_status_enabled(console, no_status),
    )


@main.command()
@_common_options
@click.argument("session_id", shell_complete=_complete_session_id)
def resume(
    cwd: Path,
    permission: str | None,
    user_name: str | None,
    agent_name: str | None,
    session_id: str,
    no_status: bool,
) -> None:
    """恢复指定会话并进入交互模式。"""
    settings = _load_settings()
    console = Console(markup=False, highlight=False, soft_wrap=True)
    store = SessionStore()
    session = _select_session(store, cwd, session_id=session_id)
    cwd = _session_root(session, cwd)
    _apply_permission_option(session, permission, settings)
    _apply_name_options(
        session,
        settings,
        is_new=False,
        user_name=user_name,
        agent_name=agent_name,
    )
    _start_chat(
        settings,
        cwd,
        store,
        session,
        console,
        resumed=True,
        status_enabled=_status_enabled(console, no_status),
    )


def _read_run_prompt(prompt: tuple[str, ...]) -> str:
    """拼出 run 的问题：参数里有 ``-`` 时读 stdin；没有参数且 stdin 是管道时也读 stdin。

    参数和管道内容同时存在时拼成“参数 + 空行 + 管道内容”，便于模型区分指令和材料。
    """
    parts = [part for part in prompt if part != "-"]
    wants_stdin = len(parts) != len(prompt) or (not prompt and not sys.stdin.isatty())
    piped = sys.stdin.read().strip() if wants_stdin else ""
    instruction = " ".join(parts).strip()
    return "\n\n".join(text for text in (instruction, piped) if text)


@main.command()
@_common_options
@_add_session_options
@click.option(
    "--output-format",
    type=click.Choice(["text", "json"]),
    default="text",
    show_default=True,
    help=(
        "text：流式打印到终端；json：过程输出走 stderr，"
        "stdout 只输出一个 JSON 对象（session_id、result、usage、is_error、error）。"
    ),
)
@click.option(
    "--output-schema",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="最终回答必须是符合该 JSON Schema 文件的 JSON；不合法时让模型修正，重试次数有上限。",
)
@click.argument("prompt", nargs=-1, required=False)
@click.option(
    "--max-turns",
    "max_turns",
    type=click.IntRange(1, 200),
    default=None,
    help="覆盖本次运行的单回合最大模型请求次数（1..200）。",
)
@click.option(
    "--max-budget-usd",
    "max_budget_usd",
    type=float,
    default=None,
    help="设置本次运行的累计已知美元费用熔断阈值（非服务端账单硬上限，超限退出码 4）。",
)
@click.option(
    "--allow-unpriced",
    is_flag=True,
    help="与 --max-budget-usd 搭配：当前模型缺少价格表时仅告警而不拒绝启动。",
)
def run(
    cwd: Path,
    permission: str | None,
    user_name: str | None,
    agent_name: str | None,
    prompt: tuple[str, ...],
    session_id: str | None,
    resume_id: str | None,
    continue_latest: bool,
    no_status: bool,
    output_format: str,
    output_schema: Path | None,
    max_turns: int | None,
    max_budget_usd: float | None,
    allow_unpriced: bool,
) -> None:
    """单次提问，流式输出后退出。

    \b
    问题来源：命令行参数；参数写 - 时替换为 stdin 内容；没有参数且 stdin 是管道时读 stdin。
    退出码：0 成功；1 模型/Agent 错误；2 用法错误；130 被 Ctrl-C 中断。
    """
    as_json = output_format == "json"
    settings = _load_settings()
    if max_budget_usd is not None and (not math.isfinite(max_budget_usd) or max_budget_usd <= 0):
        raise click.UsageError("--max-budget-usd 必须大于 0")
    schema: dict[str, Any] | None = None
    if output_schema is not None:
        try:
            loaded = json.loads(output_schema.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise click.UsageError(f"读取 --output-schema 失败：{exc}") from exc
        if not isinstance(loaded, dict):
            raise click.UsageError("--output-schema 文件必须是 JSON Schema 对象")
        schema = loaded
    # json 模式下渲染输出全部走 stderr，stdout 只留给最终的 JSON 对象
    console = Console(markup=False, highlight=False, soft_wrap=True, stderr=as_json)
    question = _read_run_prompt(prompt)
    if not question:
        raise click.UsageError("问题不能为空（可以写在参数里，或通过管道传给 stdin）")

    store = SessionStore()
    session = _select_session(
        store,
        cwd,
        session_id=session_id,
        resume_id=resume_id,
        continue_latest=continue_latest,
    )
    cwd = _session_root(session, cwd)
    resumed = session_id is not None or resume_id is not None or continue_latest
    _apply_permission_option(session, permission, settings)
    _apply_name_options(
        session,
        settings,
        is_new=not resumed,
        user_name=user_name,
        agent_name=agent_name,
    )
    renderer = TerminalRenderer(
        console,
        user_name=session.user_name,
        agent_name=session.agent_name,
        status_enabled=_status_enabled(console, no_status),
    )
    renderer.set_context(
        model=session.model or settings.model,
        permission=session.permission.describe(),
    )
    if max_budget_usd is not None:
        active_price = find_model_price(settings, session.model or settings.model)
        if active_price is None or active_price.currency.upper() != "USD":
            if not allow_unpriced:
                raise click.UsageError(
                    "当前模型缺少有效 USD 价格表，无法启用 --max-budget-usd"
                    "（可配置价格或加 --allow-unpriced 仅告警放行）"
                )
            renderer.info(
                "警告：当前模型缺少有效 USD 价格表，--max-budget-usd 不会生效。", style="yellow"
            )
            max_budget_usd = None
    provider = workspace_provider()
    _print_permission_warning(
        session.permission, renderer, provider, auto_review_enabled=settings.auto_review.enabled
    )
    if resumed:
        _announce_session(session, renderer, resumed=True)
        cwd_notice = _cwd_change_notice(session, cwd, resumed=True)
        if cwd_notice:
            renderer.info(cwd_notice)
    renderer.user(question)
    registry = workspace_registry(
        cwd,
        command_timeout=settings.command_timeout_seconds,
        confine_to_root=confines_to_workspace(session.permission),
        provider=provider,
        web_search=settings.web_search,
        additional_roots=settings.additional_dirs,
    )

    usage_before = session.usage
    started = time.monotonic()

    def emit_json(result: str | None, error: str | None, *, stop_reason: str = "completed") -> None:
        """json 模式：把本次运行结果写成一个 JSON 对象到 stdout。"""
        used = session.usage
        delta = TokenUsage(
            prompt_tokens=used.prompt_tokens - usage_before.prompt_tokens,
            completion_tokens=used.completion_tokens - usage_before.completion_tokens,
            total_tokens=used.total_tokens - usage_before.total_tokens,
            cached_tokens=used.cached_tokens - usage_before.cached_tokens,
            reasoning_tokens=used.reasoning_tokens - usage_before.reasoning_tokens,
        )
        price = find_model_price(settings, session.model or settings.model)
        cost = cost_to_dict(calculate_cost(delta, price)) if price is not None else None
        cost_usd = round(float(cost["total_cost"]), 6) if isinstance(cost, dict) else None
        payload = {
            "ok": error is None,
            "stop_reason": stop_reason,
            "session_id": session.id,
            "result": result,
            "is_error": error is not None,
            "error": error,
            "cost_usd": cost_usd,
            "max_budget_usd": max_budget_usd,
            "usage": {
                "prompt_tokens": delta.prompt_tokens,
                "completion_tokens": delta.completion_tokens,
                "total_tokens": delta.total_tokens,
            },
            "cost": cost,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        click.echo(json.dumps(payload, ensure_ascii=False))

    extensions = ExtensionRuntime.create(settings, cwd)
    try:
        answer = asyncio.run(
            _run_agent_turn(
                settings,
                question,
                registry,
                session,
                renderer,
                extensions=extensions,
                output_schema=schema,
                max_turns_override=max_turns,
                max_budget_usd=max_budget_usd,
            )
        )
    except (LLMError, AgentError) as exc:  # 模型请求失败 / 达到上限、响应异常等
        err_code = getattr(exc, "error_code", "") or ""
        if err_code == "BUDGET_EXCEEDED":
            stop_reason, exit_code = "budget_exceeded", 4
        elif err_code == "MAX_TURNS":
            stop_reason, exit_code = "max_turns", 3
        else:
            stop_reason, exit_code = "error", 1
        if as_json:
            emit_json(None, str(exc), stop_reason=stop_reason)
            sys.exit(exit_code)
        if exit_code in (3, 4):
            click.echo(f"Error: {exc}", err=True)
            sys.exit(exit_code)
        raise click.ClickException(str(exc)) from exc
    except KeyboardInterrupt:  # 用户按了 Ctrl-C（终端发出 SIGINT 信号）
        renderer.info(renderer.cancel_message(include_round=False), style="yellow")
        if as_json:
            emit_json(None, "cancelled")
        sys.exit(130)  # 130 是“被 SIGINT 终止”的惯例退出码
    finally:
        if extensions is not None:
            extensions.close()  # 关闭 MCP 服务器子进程与连接

    if as_json:
        emit_json(answer or "", None)
        return
    # 打印会话 id，方便之后用 resume / --session 继续
    renderer.info(f"会话：{session.id}（用 xsgent resume {session.id} 继续）")


@main.command()
@_common_options
@_add_session_options
@click.option("--new", "fresh", is_flag=True, help="新建会话，跳过上次的会话恢复。")
def tui(
    cwd: Path,
    permission: str | None,
    user_name: str | None,
    agent_name: str | None,
    session_id: str | None,
    resume_id: str | None,
    continue_latest: bool,
    no_status: bool,
    fresh: bool,
) -> None:
    """进入全屏文本界面，默认恢复当前目录上次打开的会话和布局。"""
    del no_status  # TUI 有独立状态栏，此开关只影响行模式
    from xsgent.agent.session import set_writer_kind

    try:
        from xsgent.tui.app import XsgentApp  # 惰性导入：不让其他子命令背负 TUI 依赖
    except ModuleNotFoundError as exc:
        if exc.name == "textual" or (exc.name is not None and exc.name.startswith("textual.")):
            raise click.ClickException(
                "当前安装包未内置全屏 TUI（缺少 textual）；请使用 chat / run 等子命令，"
                "或通过桌面端浏览器界面使用。"
            ) from exc
        raise

    set_writer_kind("tui")  # 写入会话的每一行标明来自 TUI，别处据此说明“谁改了什么”
    from xsgent.app.preferences import last_session

    explicit = session_id is not None or resume_id is not None or continue_latest
    if fresh and explicit:
        raise click.UsageError("--new 不能和 --session/--resume/--continue 同时使用")
    settings = _load_settings()
    store = SessionStore()
    previous = None if explicit or fresh else last_session(store, cwd)
    session = previous or _select_session(
        store,
        cwd,
        session_id=session_id,
        resume_id=resume_id,
        continue_latest=continue_latest,
    )
    cwd = _session_root(session, cwd)
    resumed = previous is not None or explicit
    _apply_permission_option(session, permission, settings)
    _apply_name_options(
        session,
        settings,
        is_new=not resumed,
        user_name=user_name,
        agent_name=agent_name,
    )
    provider = workspace_provider()
    app = XsgentApp(
        settings=settings,
        root=cwd,
        store=store,
        session=session,
        resumed=resumed,
        provider=provider,
        extensions=ExtensionRuntime.create(settings, cwd),
    )
    app.run()


@main.command()
@click.option(
    "--host",
    "hosts",
    multiple=True,
    default=(),
    help="监听地址；可重复（不传时读取设置页配置，默认仅 127.0.0.1）。",
)
@click.option(
    "--port",
    type=click.IntRange(0, 65535),
    default=5080,
    show_default=True,
    help="监听端口；0 表示自动选一个空闲端口。",
)
@click.option("--no-open", is_flag=True, help="启动后不自动打开浏览器。")
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, path_type=Path, resolve_path=True),
    default=".",
    show_default=True,
    help="默认工作目录；网页里可以为每个会话另选目录。",
)
@click.option(
    "--tls-cert", type=click.Path(exists=True, dir_okay=False), help="HTTPS 证书链（PEM）。"
)
@click.option("--tls-key", type=click.Path(exists=True, dir_okay=False), help="HTTPS 私钥（PEM）。")
@click.option(
    "--replace",
    is_flag=True,
    help="端口被旧的 xsgent web 进程占用时，自动终止旧进程并接管。",
)
def web(
    hosts: tuple[str, ...],
    port: int,
    no_open: bool,
    cwd: Path,
    tls_cert: str | None,
    tls_key: str | None,
    replace: bool,
) -> None:
    """启动 Web 界面：在浏览器里使用与 TUI 相同的会话、面板与终端。

    启动地址带有 5 分钟内单次有效的配对票据，长期令牌保存在 ~/.xsgent/web-token。
    网页可以执行命令，监听局域网地址时请配合 HTTPS 或可信网络（如 Tailscale）。
    """
    from xsgent.agent.session import set_writer_kind
    from xsgent.web.network import load_web_network_config
    from xsgent.web.server import serve  # 惰性导入：不让其他子命令背负 Web 依赖

    set_writer_kind("web")  # 写入会话的每一行标明来自 Web，别处据此说明“谁改了什么”
    if (tls_cert is None) != (tls_key is None):
        raise click.UsageError("--tls-cert 与 --tls-key 要一起使用")
    settings = _load_settings()
    effective_hosts = hosts if hosts else load_web_network_config().effective_bind_hosts()
    serve(
        settings,
        cwd,
        hosts=effective_hosts,
        port=port,
        open_browser=not no_open,
        tls=(tls_cert, tls_key) if tls_cert and tls_key else None,
        replace_existing=replace,
    )


@main.group()
def plugins() -> None:
    """管理插件：列出发现结果、启用或停用（原子写入 config.toml）。"""


def _plugins_settings() -> Settings:
    from xsgent.config import ConfigError, load_settings

    try:
        return load_settings(require_model=False)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


@plugins.command("list")
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, path_type=Path, resolve_path=True),
    default=".",
    show_default=True,
    help="扫描项目级 .xsgent/plugins 的工作区。",
)
def plugins_list_cmd(cwd: Path) -> None:
    """列出内置、entry point、全局与项目 plugin.toml 插件及启用状态。"""
    from xsgent.extensions.loader import discover_plugins

    settings = _plugins_settings()
    configured = {item.name: item for item in settings.plugins}
    notices: list[str] = []
    available = discover_plugins(root=cwd, home=xsgent_home(), notices=notices)
    for name in sorted(set(available) | set(configured)):
        config = configured.get(name)
        entry = available.get(name)
        source = entry[1] if entry is not None else "missing"
        description = entry[0].description if entry is not None else "没有找到这个插件"
        enabled = config is not None and config.enabled
        click.echo(f"{name} [{'已启用' if enabled else '未启用'}] {source}：{description}")
    for message in notices:
        click.echo(f"注意：{message}", err=True)


@plugins.command("enable")
@click.argument("name")
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, path_type=Path, resolve_path=True),
    default=".",
    show_default=True,
    help="项目级插件授权绑定的工作区（默认当前目录）。",
)
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path, resolve_path=True),
    default=None,
    help="显式指定项目级插件绑定的工作区。",
)
def plugins_enable_cmd(name: str, cwd: Path, workspace: Path | None) -> None:
    """在 config.toml 启用插件；项目级 plugin.toml 会绑定规范化工作区。"""
    from xsgent.app.settings import set_plugin_enabled
    from xsgent.extensions.loader import discover_plugins

    settings = _plugins_settings()
    configured = {item.name: item for item in settings.plugins}
    available = discover_plugins(root=cwd, home=xsgent_home())
    if name not in available and name not in configured:
        raise click.ClickException(f"没有找到插件：{name}")
    entry = available.get(name)
    scoped = entry is not None and bool(getattr(entry[0], "workspace_scoped", False))
    bound = workspace if scoped else None
    if scoped and bound is None:
        bound = cwd
    try:
        path = set_plugin_enabled(name, True, workspace=bound)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    suffix = f"（绑定工作区 {bound}）" if bound is not None else ""
    click.echo(f"已启用插件 {name}{suffix}：{path}")


@plugins.command("disable")
@click.argument("name")
def plugins_disable_cmd(name: str) -> None:
    """在 config.toml 停用插件。"""
    from xsgent.app.settings import set_plugin_enabled

    try:
        path = set_plugin_enabled(name, False)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"已停用插件 {name}：{path}")


@main.command()
def langs() -> None:
    """列出符号导航（outline / read_symbol / find_symbol）支持的语言与安装状态。"""
    from xsgent.agent.symbols.languages import LANGUAGES

    console = Console(markup=False, highlight=False, soft_wrap=True)
    for lang in LANGUAGES:
        exts = " ".join(lang.extensions)
        if lang.available():
            source = "内置" if lang.extra is None else f"可选依赖 xsgent[{lang.extra}]"
            if lang.extra is not None and not lang.dedicated_available():
                source = "tree-sitter-language-pack"
            console.print(f"✓ {lang.label:<10} {source}  {exts}")
        else:
            console.print(f"✗ {lang.label:<10} 未安装  {exts}", style="yellow")
            console.print(f"    {lang.install_hint()}", style="dim")
    from xsgent.agent.lsp.tools import find_clangd

    clangd = find_clangd()
    if clangd is not None:
        console.print(f"✓ {'clangd':<10} C/C++ 语义导航 lsp_definition / lsp_references  {clangd}")
    else:
        console.print(f"✗ {'clangd':<10} 未找到（可选：C/C++ 语义导航 lsp_*）", style="yellow")
        console.print("    安装 clangd 并放进 PATH（或用 XSGENT_CLANGD 指定路径）", style="dim")


@main.group(invoke_without_command=True)
@click.pass_context
def sessions(ctx: click.Context) -> None:
    """列出会话（按最近使用时间排序）；子命令 compact / verify / export / decompress。"""
    if ctx.invoked_subcommand is not None:
        return
    console = Console(markup=False, highlight=False, soft_wrap=True)
    store = SessionStore()
    summaries = store.list_sessions(include_temp=is_temp_workspace(Path.cwd()))
    if not summaries:
        console.print("还没有会话。", highlight=False)
        return
    console.print(f"会话（共 {len(summaries)} 个，按最近使用排序）：", highlight=False)
    for summary in summaries:
        title = summary.title or "（未命名）"
        console.print(f"{title}  [{summary.id}]", highlight=False)
        console.print(
            f"  创建 {_format_time(summary.created_at)} · "
            f"更新 {_format_time(summary.updated_at)} · "
            f"{summary.message_count} 条消息",
            highlight=False,
        )
        console.print(
            f"  用量 输入 {format_count(summary.usage.prompt_tokens)} / "
            f"输出 {format_count(summary.usage.completion_tokens)} / "
            f"合计 {format_count(summary.usage.total_tokens)} · 目录 "
            f"{f'[remote] {summary.remote}:' if summary.remote else ''}{summary.cwd}",
            highlight=False,
        )


def _storage_bytes(num: int) -> str:
    if num >= 1024 * 1024:
        return f"{num / (1024 * 1024):.2f} MiB"
    if num >= 1024:
        return f"{num / 1024:.1f} KiB"
    return f"{num} B"


@sessions.command("compact")
@click.option("--id", "session_id", default=None, metavar="SESSION_ID", help="只封存指定会话")
@click.option("--all", "all_sessions", is_flag=True, help="封存全部达到阈值的会话")
@click.option("--force", is_flag=True, help="忽略阈值强制封存")
def sessions_compact(session_id: str | None, all_sessions: bool, force: bool) -> None:
    """把超过阈值的活跃明文段封存为 zstd/gzip 压缩段。"""
    console = Console(markup=False, highlight=False, soft_wrap=True)
    store = SessionStore()
    if not session_id and not all_sessions:
        raise click.UsageError("请指定 --id SESSION_ID 或 --all")
    targets = [session_id] if session_id else store.list_ids()
    if session_id is None:
        # 预热会话摘要索引：封存时把摘要写进清单，供冷列表/用量扫描直接续用
        with contextlib.suppress(Exception):
            store.list_sessions(include_archived=True, include_temp=True)
    from xsgent.app.view.usage_overview import USAGE_SUMMARY_KEY, collect_usage_summaries

    usage_summaries = collect_usage_summaries(store, targets)
    failed = 0
    for sid in targets:
        explicit = session_id is not None
        extra_summaries: dict[str, dict[str, Any]] | None = None
        usage_payload = usage_summaries.get(sid)
        if usage_payload is not None:
            extra_summaries = {USAGE_SUMMARY_KEY: usage_payload}
        try:
            result = store.seal_if_needed(
                sid,
                force=force or explicit,
                blocking=explicit,
                extra_summaries=extra_summaries,
            )
        except SessionError as exc:
            failed += 1
            console.print(f"{sid}: {exc}", style="red")
            continue
        if result.status == "sealed":
            console.print(
                f"{sid}: 已封存 {_storage_bytes(result.sealed_bytes)} → {result.segment}",
                highlight=False,
            )
        elif result.status == "trimmed":
            console.print(f"{sid}: 已回收已封存前缀，活跃段剩 {result.active_bytes} 字节")
        elif result.status == "busy":
            console.print(f"{sid}: 会话正忙，跳过", style="yellow")
        elif result.status == "disabled":
            console.print('存储压缩已关闭（storage.compression = "off"）', style="yellow")
            return
        elif result.status == "empty":
            console.print(f"{sid}: 没有可封存的内容")
    if failed:
        raise SystemExit(1)


@sessions.command("verify")
@click.option("--id", "session_id", default=None, metavar="SESSION_ID", help="只检查指定会话")
def sessions_verify(session_id: str | None) -> None:
    """校验封存段完整性（sha256、长度、缺失文件）。"""
    console = Console(markup=False, highlight=False, soft_wrap=True)
    store = SessionStore()
    targets = [session_id] if session_id else store.list_ids()
    problem_count = 0
    for sid in targets:
        try:
            problems = store.verify_session(sid)
        except SessionError as exc:
            problems = [str(exc)]
        for problem in problems:
            problem_count += 1
            console.print(f"{sid}: {problem}", style="yellow")
    if problem_count:
        console.print(f"发现 {problem_count} 个问题", style="red")
        raise SystemExit(1)
    console.print(f"检查 {len(targets)} 个会话，全部通过", style="green")


@sessions.command("export")
@click.argument("session_id")
@click.option(
    "--out",
    "out_path",
    default=None,
    type=click.Path(dir_okay=False, path_type=Path),
    help="写入文件（默认输出到标准输出）",
)
def sessions_export(session_id: str, out_path: Path | None) -> None:
    """把会话（含已封存段）导出为明文 JSONL。"""
    store = SessionStore()
    try:
        text = store.export_plaintext(session_id)
    except SessionError as exc:
        raise click.ClickException(str(exc)) from exc
    if out_path is None:
        click.echo(text, nl=False)
    else:
        out_path.write_text(text, encoding="utf-8")
        click.echo(f"已导出到 {out_path}")


@sessions.command("decompress")
@click.argument("session_id")
def sessions_decompress(session_id: str) -> None:
    """把已封存会话合并回单一明文 JSONL 并删除封存段（回退旧版本前用）。"""
    store = SessionStore()
    try:
        size = store.decompress_session(session_id)
    except SessionError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"已还原为明文：{session_id}.jsonl（{_storage_bytes(size)}）")


@main.group()
def remote() -> None:
    """远程工作区（--remote）的部署与自检。"""


@remote.command("check")
@click.argument("target", metavar="USER@HOST:PATH")
def remote_check(target: str) -> None:
    """连接远程工作区并做一轮只读自检：宿主信息、glob、read_file、grep、run_command。"""
    from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
    from xsgent.agent.tools import ToolError
    from xsgent.remote.active import active

    _connect_remote(click.get_current_context(), click.Argument(["target"]), target)
    workspace = active()
    assert workspace is not None
    info = workspace.hello
    click.echo(f"宿主：{info.get('user')}@{info.get('hostname')}  {info.get('platform')}")
    click.echo(f"Python：{info.get('python')}  工作区：{workspace.root}")
    click.echo(f"沙箱后端：{_sandbox_backend_text(workspace_provider())}")
    if workspace.uploaded:
        click.echo(f"本次上传：{', '.join(workspace.uploaded)}")
    click.echo(f"远端工具：{', '.join(workspace.tool_names)}")
    registry = workspace_registry(workspace.root)
    policy = SandboxExecutionPolicy(SandboxMode.READ_ONLY, workspace.root)

    async def step(label: str, name: str, arguments: dict[str, Any]) -> str | None:
        started = time.monotonic()
        try:
            output = await registry.execute(name, json.dumps(arguments), policy=policy)
        except ToolError as exc:
            click.echo(f"✗ {label}（{name}）：{exc}")
            return None
        lines = output.strip().splitlines()
        head = lines[0][:120] if lines else ""
        elapsed = (time.monotonic() - started) * 1000
        click.echo(f"✓ {label}（{name}，{elapsed:.0f} ms）：{head}")
        return output

    async def run_checks() -> bool:
        ok = True
        listing = await step("列出文件", "glob", {"pattern": "*"})
        ok &= listing is not None
        candidates = [
            line.strip()
            for line in (listing or "").splitlines()
            if line.strip() and not line.startswith(("共", "（", "("))
        ][:5]
        for candidate in candidates:  # 跳过二进制等读不了的文件，读到一个文本文件即可
            try:
                await registry.execute(
                    "read_file", json.dumps({"path": candidate, "limit": 1}), policy=policy
                )
            except ToolError:
                continue
            ok &= await step("读取文件", "read_file", {"path": candidate, "limit": 5}) is not None
            break
        ok &= await step("搜索内容", "grep", {"pattern": ".", "head_limit": 3}) is not None
        ok &= await step("执行命令", "run_command", {"command": "uname -a"}) is not None
        return ok

    passed = asyncio.run(run_checks())
    workspace.close()
    if not passed:
        raise SystemExit(1)
    click.echo("远程工作区自检通过。")


@main.group()
def audit() -> None:
    """会话日志审计、脱敏导出、统计图表、双轨审核与 RSI 分析（设计 0010）。"""


@audit.command("export")
@click.argument("session_id", required=False, shell_complete=_complete_session_id)
@click.option("--latest", is_flag=True, help="导出最近一次会话。")
@click.option("--multi", is_flag=True, help="导出跨会话统计报告（可配合 --since 与 --archetype）。")
@click.option("--since", default=None, help="跨会话导出时间窗口（如 7d / 24h / all）。")
@click.option("--archetype", default=None, help="跨会话导出时按任务类型过滤。")
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, path_type=Path, resolve_path=True),
    default=None,
    help="仅统计指定工作区。",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "md", "html", "bundle"]),
    default="json",
    show_default=True,
    help="导出格式。",
)
@click.option("--out", "out_path", type=click.Path(path_type=Path), default=None, help="输出路径。")
@click.option(
    "--redact",
    "profile",
    type=click.Choice(["standard", "strict"]),
    default="standard",
    show_default=True,
    help="脱敏档位。",
)
@click.option("--unsafe-no-redact", is_flag=True, help="显式关闭脱敏（报告将打 UNREDACTED 警告）。")
@click.option("--include-messages", is_flag=True, help="在 json/md 中包含完整对话正文。")
@click.option("--correlate-runtime-log", is_flag=True, help="旧会话可选回补 xsgent.log 耗时。")
@click.option("--dry-run", is_flag=True, help="仅执行脱敏预审（绝不回显明文敏感值）。")
def audit_export(
    session_id: str | None,
    latest: bool,
    multi: bool,
    since: str | None,
    archetype: str | None,
    cwd: Path | None,
    fmt: str,
    out_path: Path | None,
    profile: str,
    unsafe_no_redact: bool,
    include_messages: bool,
    correlate_runtime_log: bool,
    dry_run: bool,
) -> None:
    """导出单会话审计包或跨会话趋势报告。"""
    from xsgent.app.audit import (
        export_session_audit,
        parse_since_days,
    )

    store = SessionStore()
    effective_profile = "none" if unsafe_no_redact else profile

    if multi or since is not None:
        since_days = None if (since is None or since.lower() == "all") else parse_since_days(since)
        since_tag = since or "all"
        if unsafe_no_redact:
            raise click.ClickException("旧导出已禁用不脱敏模式")
        from datetime import UTC, datetime, timedelta

        from xsgent.app.audit.exporter import (
            project_multi_stats_only,
            render_multi_stats_html,
            render_multi_stats_text,
            write_private_audit_text,
        )
        from xsgent.app.audit.scoped_export import ExportSelection, build_scoped_artifacts

        now = datetime.now(UTC)
        selection = ExportSelection(
            time_from=(now - timedelta(days=since_days)).isoformat()
            if since_days is not None
            else None,
            time_to=now.isoformat() if since_days is not None else None,
            workspaces=[str(cwd)] if cwd else None,
            archetypes=[archetype] if archetype else None,
            redact_profile=profile,  # type: ignore[arg-type]
        )
        _, artifacts, _, red, _ = build_scoped_artifacts(store, selection)
        multi_doc = project_multi_stats_only(json.loads(artifacts["summary/audit-multi.json"]))
        from xsgent.app.audit.events import TASK_ARCHETYPES

        if archetype in TASK_ARCHETYPES:
            multi_doc["scope"]["archetype"] = archetype
        if dry_run:
            click.echo(
                json.dumps(
                    {"dry_run": True, "scope": multi_doc["scope"], "redaction": red.to_dict()},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        if fmt == "bundle":
            from xsgent.app.audit.exporter import export_multi_bundle

            res = export_multi_bundle(multi_doc, out_path=out_path, since_tag=since_tag)
            click.echo(
                f"已导出跨会话审计压缩包：{res['output']}"
                f"（{multi_doc['scope']['session_count']} 个会话） · "
                f"脱敏档位 {red.profile}（命中 {red.hits} 处）"
            )
            return
        if fmt == "html":
            content = render_multi_stats_html(multi_doc)
            target = out_path or Path(f"audit-multi-{since_tag}.html")
        elif fmt == "md":
            content = render_multi_stats_text(multi_doc)
            target = out_path or Path(f"audit-multi-{since_tag}.md")
        else:
            content = json.dumps(multi_doc, ensure_ascii=False, indent=2) + "\n"
            target = out_path or Path(f"audit-multi-{since_tag}.json")
        write_private_audit_text(target, content)
        click.echo(
            f"已导出跨会话审计报告：{target}（{multi_doc['scope']['session_count']} 个会话） · "
            f"脱敏档位 {red.profile}（命中 {red.hits} 处）"
        )
        return

    if latest or not session_id:
        target_id = store.latest(cwd).id if (latest or cwd is not None) else store.latest().id
    else:
        target_id = session_id

    price = None
    try:
        loaded = store.load(target_id)
        settings = _load_settings()
        price = find_model_price(settings, loaded.model or settings.model)
    except Exception:
        pass

    result = export_session_audit(
        store,
        target_id,
        fmt=fmt,  # type: ignore[arg-type]
        out_path=out_path,
        profile=effective_profile,  # type: ignore[arg-type]
        price=price,
        include_messages=include_messages,
        correlate_runtime_log=correlate_runtime_log,
        dry_run=dry_run,
        allow_unredacted=unsafe_no_redact,
    )
    if dry_run:
        click.echo(json.dumps(result["redaction"], ensure_ascii=False, indent=2))
        return
    red = result["redaction"]
    click.echo(
        f"已导出会话审计（{fmt}）：{result['output']} · "
        f"脱敏档位 {red['profile']}（命中 {red['hits']} 处）"
    )


@audit.command("bundle")
@click.option("--from", "time_from", default=None, help="起始时间（YYYY-MM-DD 或 ISO-8601，含）")
@click.option(
    "--to", "time_to", default=None, help="结束时间（YYYY-MM-DD 或 ISO-8601，日期含当日）"
)
@click.option(
    "--tz", "timezone_name", default="UTC", show_default=True, help="时间窗时区（IANA 名称）"
)
@click.option("--session", "session_ids", multiple=True, help="显式指定导出的会话 ID（可重复）")
@click.option("--workspace", "workspaces", multiple=True, help="按工作区路径过滤（可重复）")
@click.option("--model", "models", multiple=True, help="按模型过滤（可重复）")
@click.option("--archetype", "archetypes", multiple=True, help="按任务类型过滤（可重复）")
@click.option(
    "--mode",
    "content_mode",
    type=click.Choice(["stats_only", "full_text"], case_sensitive=False),
    default="stats_only",
    show_default=True,
    help="导出内容模式：stats_only（仅统计，默认）或 full_text（含脱敏全文与事件流）",
)
@click.option(
    "--redact",
    "redact_profile",
    type=click.Choice(["standard", "strict"], case_sensitive=False),
    default="strict",
    show_default=True,
    help="脱敏档位（默认 strict）",
)
@click.option(
    "--keyword", "adhoc_keywords", multiple=True, help="本次导出附加的脱敏关键词（可重复）"
)
@click.option("--include-cost", is_flag=True, help="显式包含已知 USD 费用估算；默认不导出金额")
@click.option("--execution-trace", is_flag=True, help="附加脱敏 Perfetto 时间轴（默认关闭）")
@click.option("--preview", is_flag=True, help="仅预览时间窗命中的会话清单，不打包")
@click.option("--dry-run", is_flag=True, help="干跑脱敏预审与体量估算，不写盘")
@click.option("--unsafe-no-redact", is_flag=True, help="显式跳过脱敏（仅限本地受控排障）")
@click.option(
    "-o", "--out", "out_path", type=click.Path(path_type=Path), default=None, help="输出 ZIP 路径"
)
def audit_bundle(
    time_from: str | None,
    time_to: str | None,
    timezone_name: str,
    session_ids: tuple[str, ...],
    workspaces: tuple[str, ...],
    models: tuple[str, ...],
    archetypes: tuple[str, ...],
    content_mode: str,
    redact_profile: str,
    adhoc_keywords: tuple[str, ...],
    include_cost: bool,
    execution_trace: bool,
    preview: bool,
    dry_run: bool,
    unsafe_no_redact: bool,
    out_path: Path | None,
) -> None:
    """按时间范围与层级导出脱敏审计 ZIP 包（支持两段式预览、干跑与仅统计/全文切换）。"""
    from xsgent.app.audit.scoped_export import (
        DEFAULT_EXPORT_SECTIONS,
        ExportSelection,
        build_scoped_export_bundle,
        dry_run_scoped_export,
        preview_export_selection,
    )

    store = SessionStore()
    if unsafe_no_redact:
        raise click.ClickException("安全 ZIP 不支持关闭脱敏")
    if not preview and not session_ids:
        raise click.ClickException("请先预览，再使用 --session 明确选择导出会话")
    effective_profile = redact_profile
    selection = ExportSelection(
        time_from=time_from,
        time_to=time_to,
        timezone_name=timezone_name,
        session_ids=list(session_ids) if session_ids else None,
        workspaces=list(workspaces) if workspaces else None,
        models=list(models) if models else None,
        archetypes=list(archetypes) if archetypes else None,
        include_cost=include_cost,
        include_sections=(*DEFAULT_EXPORT_SECTIONS, "execution_trace") if execution_trace else None,
        content_mode=content_mode,  # type: ignore[arg-type]
        redact_profile=effective_profile,  # type: ignore[arg-type]
        adhoc_keywords=list(adhoc_keywords),
        allow_unredacted=unsafe_no_redact,
    )

    if preview:
        res = preview_export_selection(store, selection)
        click.echo(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return

    if dry_run:
        res = dry_run_scoped_export(store, selection)
        click.echo(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return

    target = out_path if out_path is not None else Path(f"xsgent-audit-{content_mode}.zip")
    res = build_scoped_export_bundle(store, selection, out_path=target)
    click.echo(
        f"已导出层级审计包：{res.output_path}（{res.session_count} 会话 · {content_mode}） · "
        f"脱敏档位 {res.redaction['profile']}（命中 {res.redaction['hits']} 处）"
    )


@audit.command("stats")
@click.argument("session_id", required=False, shell_complete=_complete_session_id)
@click.option("--multi", is_flag=True, help="展示跨会话统计（可配合 --since 与 --archetype）。")
@click.option("--since", default=None, help="跨会话统计时间窗口（如 7d / 14d / all）。")
@click.option("--archetype", default=None, help="跨会话统计时按任务类型过滤。")
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, path_type=Path, resolve_path=True),
    default=None,
)
@click.option("--full", is_flag=True, help="显示完整工具明细与改进建议。")
@click.option("--model", "model_filter", default=None, help="跨会话统计时仅展开指定模型。")
@click.option("--by-model", is_flag=True, help="跨会话统计时逐模型展开明细。")
@click.option("--correlate-runtime-log", is_flag=True, help="旧会话可选回补 xsgent.log 耗时。")
def audit_stats(
    session_id: str | None,
    multi: bool,
    since: str | None,
    archetype: str | None,
    cwd: Path | None,
    full: bool,
    model_filter: str | None,
    by_model: bool,
    correlate_runtime_log: bool,
) -> None:
    """在终端展示会话或跨会话的 Unicode 统计图表。"""
    from xsgent.app.audit import (
        build_multi_session_audit,
        build_session_audit,
        format_audit_text,
        format_multi_text,
        parse_since_days,
    )

    store = SessionStore()
    if multi or since is not None:
        since_days = None if (since is None or since.lower() == "all") else parse_since_days(since)
        multi_doc = build_multi_session_audit(
            store,
            since_days=since_days,
            cwd=cwd,
            archetype=archetype,
            correlate_runtime_log=correlate_runtime_log,
        )
        click.echo(format_multi_text(multi_doc, model=model_filter, by_model=by_model or full))
        return
    target_id = session_id or (store.latest(cwd).id if cwd is not None else store.latest().id)
    doc = build_session_audit(store, target_id, correlate_runtime_log=correlate_runtime_log)
    click.echo(format_audit_text(doc, full=full))


@audit.command("compare")
@click.option("--split-date", default=None, help="按日期切分 Cohort（格式 YYYY-MM-DD）。")
@click.option("--from-commit", default=None, help="Before 组的 Harness Git SHA 前缀。")
@click.option("--to-commit", default=None, help="After 组的 Harness Git SHA 前缀。")
@click.option("--from-version", default=None, help="Before 组的 xsgent 版本号。")
@click.option("--to-version", default=None, help="After 组的 xsgent 版本号。")
@click.option("--since", default=None, help="限定扫描时间窗口（如 30d / 14d / all）。")
@click.option("--model", default=None, help="仅对比包含指定模型的会话。")
@click.option("--archetype", default=None, help="仅对比指定任务类型（Task Archetype）的会话。")
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, path_type=Path, resolve_path=True),
    default=None,
    help="仅统计指定工作区。",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    show_default=True,
    help="输出格式。",
)
@click.option(
    "--redact",
    "profile",
    type=click.Choice(["standard", "strict", "none"]),
    default="standard",
    show_default=True,
    help="脱敏档位（默认 standard）。",
)
def audit_compare(
    split_date: str | None,
    from_commit: str | None,
    to_commit: str | None,
    from_version: str | None,
    to_version: str | None,
    since: str | None,
    model: str | None,
    archetype: str | None,
    cwd: Path | None,
    fmt: str,
    profile: str,
) -> None:
    """对比 Harness 改动前后（日期 / commit / 版本）的 Cohort 指标变化。"""
    from xsgent.app.audit import (
        build_cohort_comparison,
        format_cohort_text,
        parse_since_days,
        redact_audit_payload,
    )

    if not any([split_date, from_commit, to_commit, from_version, to_version]):
        raise click.UsageError(
            "请至少提供一种 Cohort 切片参数：--split-date YYYY-MM-DD、"
            "--from-commit/--to-commit 或 --from-version/--to-version。"
        )
    if split_date is not None:
        try:
            datetime.strptime(split_date, "%Y-%m-%d")
        except ValueError as exc:
            raise click.UsageError(f"--split-date 格式须为 YYYY-MM-DD，收到：{split_date}") from exc

    since_days = None if (since is None or since.lower() == "all") else parse_since_days(since)
    try:
        raw = build_cohort_comparison(
            SessionStore(),
            split_date=split_date,
            from_commit=from_commit,
            to_commit=to_commit,
            from_version=from_version,
            to_version=to_version,
            since_days=since_days,
            cwd=cwd,
            model=model,
            archetype=archetype,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc

    cleaned, _ = redact_audit_payload(
        raw,
        profile=profile,  # type: ignore[arg-type]
        workspace=str(cwd or ""),
    )
    if fmt == "json":
        click.echo(json.dumps(cleaned, ensure_ascii=False, indent=2))
    else:
        click.echo(format_cohort_text(cleaned))


@audit.command("review")
@click.argument("session_id", shell_complete=_complete_session_id)
@click.option("--approve", is_flag=True, help="标记审核通过。")
@click.option("--flag", "flag_note", default=None, help="标记问题并写明原因。")
@click.option("--actionable", "action_note", default=None, help="标记为待 RSI 迭代改进项。")
@click.option("--tag", "tags", multiple=True, help="附加标签（可重复）。")
@click.option("--llm", "use_llm", is_flag=True, help="调用当前模型对脱敏审计 JSON 做二次复核。")
@click.option("--show", is_flag=True, help="查看已有审核记录。")
def audit_review(
    session_id: str,
    approve: bool,
    flag_note: str | None,
    action_note: str | None,
    tags: tuple[str, ...],
    use_llm: bool,
    show: bool,
) -> None:
    """安全与质量双轨审核留痕（独立保存于 audit-review.json）。"""
    from xsgent.app.audit import (
        append_review_entry,
        build_session_audit,
        load_review,
        run_llm_review,
    )

    store = SessionStore()
    if show or (not approve and flag_note is None and action_note is None and not use_llm):
        click.echo(json.dumps(load_review(store, session_id), ensure_ascii=False, indent=2))
        return
    if approve:
        doc = append_review_entry(store, session_id, verdict="approved", tags=list(tags))
        click.echo(f"已标记审核通过：{session_id}（共 {len(doc['entries'])} 条记录）")
    if flag_note is not None:
        doc = append_review_entry(
            store, session_id, verdict="flagged", note=flag_note, tags=list(tags)
        )
        click.echo(f"已标记问题：{session_id}（共 {len(doc['entries'])} 条记录）")
    if action_note is not None:
        doc = append_review_entry(
            store, session_id, verdict="actionable", note=action_note, tags=list(tags)
        )
        click.echo(f"已标记待改进：{session_id}（共 {len(doc['entries'])} 条记录）")
    if use_llm:
        settings = _load_settings()
        audit_doc = build_session_audit(store, session_id)
        analysis = asyncio.run(run_llm_review(settings, audit_doc))
        append_review_entry(
            store,
            session_id,
            verdict="flagged" if audit_doc["diagnostics"]["findings"] else "approved",
            reviewer="llm",
            note=analysis[:4000],
            tags=["llm-review", *tags],
        )
        click.echo(analysis)


@audit.command("rsi")
@click.option("--since", default="14d", show_default=True, help="时间窗口（如 14d / 7d / all）。")
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, path_type=Path, resolve_path=True),
    default=None,
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["md", "json"]),
    default="md",
    show_default=True,
)
@click.option(
    "--redact",
    "profile",
    type=click.Choice(["standard", "strict"]),
    default="standard",
    show_default=True,
    help="脱敏档位。",
)
@click.option("--unsafe-no-redact", is_flag=True, help="显式关闭脱敏。")
@click.option("--include-benign", is_flag=True, help="包含 ls/grep 等良性非零退出命令。")
@click.option(
    "--status",
    "status_filter",
    type=click.Choice(["all", "unreviewed", "flagged", "in_progress", "resolved", "approved"]),
    default="all",
    show_default=True,
    help="按审核状态筛选失败登记表。",
)
@click.option("--out", "out_path", type=click.Path(path_type=Path), default=None)
def audit_rsi(
    since: str,
    cwd: Path | None,
    fmt: str,
    profile: str,
    unsafe_no_redact: bool,
    include_benign: bool,
    status_filter: str,
    out_path: Path | None,
) -> None:
    """输出跨会话 Failure Registry 失败登记表与 RSI 改进优先级。"""
    from xsgent.app.audit import (
        build_rsi_report,
        format_rsi_markdown,
        parse_since_days,
        redact_audit_payload,
    )

    days = None if since.lower() == "all" else parse_since_days(since)
    raw = build_rsi_report(
        SessionStore(),
        since_days=days,
        cwd=cwd,
        include_benign_cmds=include_benign,
        status_filter=status_filter,
    )
    report, _ = redact_audit_payload(
        raw,
        profile="none" if unsafe_no_redact else profile,  # type: ignore[arg-type]
        workspace=str(cwd or ""),
    )
    text = (
        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if fmt == "json"
        else format_rsi_markdown(report) + "\n"
    )
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        click.echo(f"已写入 RSI 报告：{out_path}")
    else:
        click.echo(text, nl=False)


@audit.command("to-eval")
@click.argument("session_id", shell_complete=_complete_session_id)
@click.option("--turn", "turn_id", default=None, help="指定回合 turn_id。")
@click.option("--name", required=True, help="新回归任务目录名（slug）。")
@click.option("--out", "out_root", type=click.Path(path_type=Path), default=None)
@click.option("--dry-run", is_flag=True, help="仅做脱敏预审，不写盘。")
def audit_to_eval(
    session_id: str,
    turn_id: str | None,
    name: str,
    out_root: Path | None,
    dry_run: bool,
) -> None:
    """将真实失败回合脱敏生成 evals/tasks/<name>/ 回归测试骨架。"""
    from xsgent.app.audit import generate_eval_skeleton

    result = generate_eval_skeleton(
        SessionStore(),
        session_id,
        name=name,
        turn_id=turn_id,
        out_root=out_root,
        dry_run=dry_run,
    )
    if dry_run:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    click.echo(f"已生成 eval 任务骨架：{result['task_dir']}")


@audit.group("inspect")
def audit_inspect() -> None:
    """离线只读诊断视图（零 Agent / BranchEngine 激活）。"""


@audit_inspect.command("context")
@click.option(
    "--session",
    "session_id",
    default=None,
    shell_complete=_complete_session_id,
    help="会话 ID；省略时取最近一条会话。",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"], case_sensitive=False),
    default="text",
    help="输出格式：text（默认）或 json。",
)
@click.option(
    "--sessions-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    hidden=True,
)
def audit_inspect_context(
    session_id: str | None,
    output_format: str,
    sessions_dir: Path | None,
) -> None:
    """离线检视单会话上下文组装、前缀断裂归因与滚动折叠指标。"""
    from xsgent.app.audit.diagnostics import format_context_diagnostics_text, inspect_context

    store = SessionStore(sessions_dir) if sessions_dir is not None else SessionStore()
    try:
        target_id = session_id or store.latest().id
        doc = inspect_context(store, target_id)
    except SessionError as exc:
        raise click.ClickException(str(exc)) from exc
    if output_format.lower() == "json":
        click.echo(json.dumps(doc, ensure_ascii=False, indent=2))
        return
    click.echo(format_context_diagnostics_text(doc))


@audit_inspect.command("calls")
@click.option(
    "--session",
    "session_id",
    default=None,
    shell_complete=_complete_session_id,
    help="会话 ID；省略时取最近一条会话。",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"], case_sensitive=False),
    default="text",
    help="输出格式：text（默认）或 json。",
)
@click.option(
    "--sessions-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    hidden=True,
)
def audit_inspect_calls(
    session_id: str | None,
    output_format: str,
    sessions_dir: Path | None,
) -> None:
    """离线检视单会话逐次 LLM 调用账本、缓存写入与费用覆盖率。"""
    from xsgent.app.audit.diagnostics import format_calls_diagnostics_text, inspect_calls

    store = SessionStore(sessions_dir) if sessions_dir is not None else SessionStore()
    try:
        target_id = session_id or store.latest().id
        doc = inspect_calls(store, target_id)
    except SessionError as exc:
        raise click.ClickException(str(exc)) from exc
    if output_format.lower() == "json":
        click.echo(json.dumps(doc, ensure_ascii=False, indent=2))
        return
    click.echo(format_calls_diagnostics_text(doc))


# ---- 一等 Worktree 与子 Agent 控制面（设计 0012） ----------------------------------


def _emit_envelope(
    data: Any,
    *,
    ok: bool = True,
    error: dict[str, Any] | None = None,
    next_action: str | None = None,
) -> None:
    click.echo(
        json.dumps(
            {"ok": ok, "data": data, "error": error, "next_action": next_action},
            ensure_ascii=False,
            indent=2,
        )
    )


def _handle_control_error(exc: Exception, *, as_json: bool) -> None:
    from xsgent.agent.branch import BranchControlError
    from xsgent.agent.worktrees import WorktreeError

    if isinstance(exc, (WorktreeError, BranchControlError)):
        if as_json:
            click.echo(json.dumps(exc.to_envelope(), ensure_ascii=False, indent=2))
        else:
            click.echo(exc.to_tool_message(), err=True)
        raise SystemExit(1)
    raise exc


@main.group()
def worktree() -> None:
    """一等 Git worktree 控制面（离线可读可写，支持 --json）。"""


@worktree.command("list")
@click.option("--all", "include_all", is_flag=True, help="包含已 merged/discarded 的记录。")
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def worktree_list_cmd(include_all: bool, cwd: Path | None, as_json: bool) -> None:
    """列出当前仓库的 xsgent worktree。"""
    from xsgent.agent.worktrees import WorktreeStore, format_worktree_list

    store = WorktreeStore(cwd or Path.cwd())
    rows = store.list(include_all=include_all)
    if as_json:
        _emit_envelope(rows)
    else:
        click.echo(format_worktree_list(rows))


@worktree.command("create")
@click.argument("label")
@click.option(
    "--base",
    "base_source",
    type=click.Choice(["snapshot", "HEAD"]),
    default="snapshot",
    show_default=True,
)
@click.option("--task", "task_id", default=None, help="关联任务 ID。")
@click.option("--scope", "scopes", multiple=True, help="写入范围提示（可重复）。")
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def worktree_create_cmd(
    label: str,
    base_source: str,
    task_id: str | None,
    scopes: tuple[str, ...],
    cwd: Path | None,
    as_json: bool,
) -> None:
    """创建一个新的隔离 worktree。"""
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore

    store = WorktreeStore(cwd or Path.cwd())
    try:
        rec = store.create(
            label,
            base_source="HEAD" if base_source == "HEAD" else "snapshot",
            task_id=task_id,
            write_scopes=list(scopes) if scopes else None,
        )
    except WorktreeError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(
            rec.to_dict(), next_action=f"完成修改后可用 xsgent worktree status {rec.id} 查看状态"
        )
    else:
        click.echo(f"已创建 worktree：{rec.id}（分支 {rec.branch}，目录 {rec.path}）")


@worktree.command("status")
@click.argument("worktree_id")
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def worktree_status_cmd(worktree_id: str, cwd: Path | None, as_json: bool) -> None:
    """查看单个 worktree 状态、改动与重叠检查。"""
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore

    store = WorktreeStore(cwd or Path.cwd())
    try:
        data = store.status(worktree_id)
    except WorktreeError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data, next_action=data.get("next_action"))
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


@worktree.command("recovery")
@click.argument("worktree_id")
@click.option("--expected-generation", type=int, default=None)
@click.option("--expected-head", default=None)
@click.option("--expected-workspace-digest", default=None)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def worktree_recovery_cmd(
    worktree_id: str,
    expected_generation: int | None,
    expected_head: str | None,
    expected_workspace_digest: str | None,
    cwd: Path | None,
    as_json: bool,
) -> None:
    """诊断写者租约；仅对证据充分的本机 pre-launch 事务执行显式恢复。"""
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore

    try:
        data = WorktreeStore(cwd or Path.cwd()).writer_recovery(
            worktree_id,
            expected_generation=expected_generation,
            expected_head=expected_head,
            expected_workspace_digest=expected_workspace_digest,
        )
    except WorktreeError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data, next_action=data.get("next_action"))
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


@worktree.command("diff")
@click.argument("worktree_id")
@click.option("--stat", "stat_only", is_flag=True, help="仅输出变更统计。")
@click.option("--max-bytes", default=12000, show_default=True, type=int)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def worktree_diff_cmd(
    worktree_id: str, stat_only: bool, max_bytes: int, cwd: Path | None, as_json: bool
) -> None:
    """查看 worktree 相对 base_commit 的 diff。"""
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore

    store = WorktreeStore(cwd or Path.cwd())
    try:
        data = store.diff(worktree_id, stat_only=stat_only, max_bytes=max_bytes)
    except WorktreeError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data, next_action=data.get("next_action"))
    else:
        if data.get("stat"):
            click.echo(data["stat"])
        if data.get("diff"):
            click.echo(data["diff"])
        if data.get("truncated"):
            click.echo(f"\n[已截断] {data.get('next_action')}")


@worktree.command("apply")
@click.argument("worktree_id")
@click.option("--check", "check_only", is_flag=True, help="仅预检冲突并预览 diff。")
@click.option("--cleanup", is_flag=True, help="合并成功后自动移除目录与分支。")
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def worktree_apply_cmd(
    worktree_id: str, check_only: bool, cleanup: bool, cwd: Path | None, as_json: bool
) -> None:
    """预检并应用 worktree 改动到主工作区（自动拍 checkpoint）。"""
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore

    store = WorktreeStore(cwd or Path.cwd())
    try:
        data = store.apply(worktree_id, check_only=check_only, cleanup=cleanup)
    except WorktreeError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data, next_action=data.get("next_action"))
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


@worktree.command("rm")
@click.argument("worktree_id")
@click.option("--force", is_flag=True, help="强制删除含有未合并改动的 worktree。")
@click.option("--keep-branch", is_flag=True, help="保留 git 分支。")
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def worktree_rm_cmd(
    worktree_id: str, force: bool, keep_branch: bool, cwd: Path | None, as_json: bool
) -> None:
    """删除指定的 worktree。"""
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore

    store = WorktreeStore(cwd or Path.cwd())
    try:
        data = store.rm(worktree_id, force=force, keep_branch=keep_branch)
    except WorktreeError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data)
    else:
        click.echo(f"已移除 worktree：{data['id']}")


@worktree.command("prune")
@click.option("--dry-run", is_flag=True, help="仅预览待清理项。")
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def worktree_prune_cmd(dry_run: bool, cwd: Path | None, as_json: bool) -> None:
    """对账 git worktree 登记与元文件，清理失联/已结束/孤儿目录。"""
    from xsgent.agent.worktrees import WorktreeError, WorktreeStore

    store = WorktreeStore(cwd or Path.cwd())
    try:
        data = store.prune(dry_run=dry_run)
    except WorktreeError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data)
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


@main.group()
def schedule() -> None:
    """定时任务管理（cron / 固定间隔 / 单次延迟或定时，支持 --json）。"""


def _schedule_error(message: str, *, as_json: bool) -> None:
    if as_json:
        _emit_envelope(None, ok=False, error={"code": "SCHEDULE_ERROR", "message": message})
    else:
        click.echo(f"错误：{message}", err=True)
    raise SystemExit(1)


@schedule.command("list")
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def schedule_list_cmd(as_json: bool) -> None:
    """列出所有定时任务。"""
    from xsgent.app import scheduler as sched

    tasks, _, valid = sched.read_schedules_snapshot()
    if not valid:
        _schedule_error("schedules.json 内容损坏，无法读取定时任务", as_json=as_json)
    if as_json:
        _emit_envelope([sched.task_payload(task) for task in tasks])
    else:
        click.echo(sched.format_schedule_list(tasks))


@schedule.command("add")
@click.option("--name", required=True, help="任务名称（最多 80 字）。")
@click.option("--prompt", required=True, help="触发时发送给助手的完整指令。")
@click.option("--cron", "cron_expr", default=None, help="5 字段 cron 表达式（分 时 日 月 周）。")
@click.option(
    "--interval",
    "interval_seconds",
    type=int,
    default=None,
    help="固定间隔秒数（60..2592000）。",
)
@click.option("--at", "run_at", default=None, help="单次执行时间（ISO 8601 或 YYYY-MM-DD HH:MM）。")
@click.option(
    "--delay",
    "delay_seconds",
    type=int,
    default=None,
    help="单次延迟秒数（正整数，如 600）。",
)
@click.option("--workspace", default="", help="工作区目录（留空使用 Web 服务启动目录）。")
@click.option("--session", "session_id", default=None, help="目标会话 ID（留空每次新建会话）。")
@click.option("--model", default=None, help="可选模型覆盖。")
@click.option("--effort", "reasoning_effort", default=None, help="可选思考强度覆盖。")
@click.option("--disabled", is_flag=True, help="创建后先保持停用状态。")
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def schedule_add_cmd(
    name: str,
    prompt: str,
    cron_expr: str | None,
    interval_seconds: int | None,
    run_at: str | None,
    delay_seconds: int | None,
    workspace: str,
    session_id: str | None,
    model: str | None,
    reasoning_effort: str | None,
    disabled: bool,
    as_json: bool,
) -> None:
    """创建一条定时任务（必须且只能指定 --cron / --interval / --at / --delay 之一）。"""
    from xsgent.app import scheduler as sched

    chosen = [
        cron_expr is not None,
        interval_seconds is not None,
        run_at is not None,
        delay_seconds is not None,
    ]
    if sum(chosen) != 1:
        _schedule_error(
            "必须且只能指定 --cron / --interval / --at / --delay 中的一个",
            as_json=as_json,
        )

    raw: dict[str, object] = {
        "name": name,
        "prompt": prompt,
        "workspace": workspace,
        "session_id": session_id,
        "enabled": not disabled,
    }
    if cron_expr is not None:
        raw["kind"] = "cron"
        raw["expr"] = cron_expr
    elif interval_seconds is not None:
        raw["kind"] = "interval"
        raw["interval_seconds"] = interval_seconds
    elif run_at is not None:
        raw["kind"] = "once"
        raw["run_at"] = run_at
    else:
        raw["kind"] = "once"
        raw["delay_seconds"] = delay_seconds
    if model is not None:
        raw["model"] = model
    if reasoning_effort is not None:
        raw["reasoning_effort"] = reasoning_effort

    def _create(
        tasks: list[sched.ScheduleTask],
    ) -> tuple[list[sched.ScheduleTask], sched.ScheduleTask]:
        if len(tasks) >= sched.MAX_SCHEDULES:
            raise ValueError(f"定时任务数量已达上限 {sched.MAX_SCHEDULES}")
        task = sched.normalize_task(raw)
        tasks.append(task)
        return tasks, task

    try:
        _, created = sched.update_schedules(_create)
    except ValueError as exc:
        _schedule_error(str(exc), as_json=as_json)
        return
    if as_json:
        _emit_envelope(
            sched.task_payload(created),
            next_action="运行 `xsgent web` 后由后台调度器自动触发",
        )
    else:
        click.echo(
            sched.format_schedule_detail(
                created,
                heading=f"已创建定时任务：{created.name}",
                include_web_hint=True,
            )
        )


def _toggle_schedule_cmd(target: str, *, enabled: bool, as_json: bool) -> None:
    from xsgent.app import scheduler as sched

    def _toggle(
        tasks: list[sched.ScheduleTask],
    ) -> tuple[list[sched.ScheduleTask], sched.ScheduleTask]:
        idx = sched.find_schedule_index(tasks, target)
        if idx is None:
            raise ValueError(f"未找到定时任务：{target}")
        task = tasks[idx]
        updated = task.model_copy(update={"enabled": enabled})
        updated.next_run_at = sched.compute_next_run(updated) if enabled else None
        if enabled and updated.kind == "once" and updated.next_run_at is None:
            raise ValueError("单次定时时间已过期，请先修改执行时间再启用")
        tasks[idx] = updated
        return tasks, updated

    try:
        _, updated = sched.update_schedules(_toggle)
    except ValueError as exc:
        _schedule_error(str(exc), as_json=as_json)
        return
    if as_json:
        _emit_envelope(sched.task_payload(updated))
    else:
        verb = "启用" if enabled else "停用"
        click.echo(
            sched.format_schedule_detail(
                updated,
                heading=f"已{verb}定时任务：{updated.name}",
                include_web_hint=True,
            )
        )


@schedule.command("enable")
@click.argument("target")
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def schedule_enable_cmd(target: str, as_json: bool) -> None:
    """启用指定定时任务（支持 ID 或名称）。"""
    _toggle_schedule_cmd(target, enabled=True, as_json=as_json)


@schedule.command("disable")
@click.argument("target")
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def schedule_disable_cmd(target: str, as_json: bool) -> None:
    """停用指定定时任务（支持 ID 或名称）。"""
    _toggle_schedule_cmd(target, enabled=False, as_json=as_json)


@schedule.command("delete")
@click.argument("target")
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def schedule_delete_cmd(target: str, as_json: bool) -> None:
    """删除指定定时任务（支持 ID 或名称）。"""
    from xsgent.app import scheduler as sched

    def _delete(
        tasks: list[sched.ScheduleTask],
    ) -> tuple[list[sched.ScheduleTask], sched.ScheduleTask]:
        idx = sched.find_schedule_index(tasks, target)
        if idx is None:
            raise ValueError(f"未找到定时任务：{target}")
        removed = tasks.pop(idx)
        return tasks, removed

    try:
        _, removed = sched.update_schedules(_delete)
    except ValueError as exc:
        _schedule_error(str(exc), as_json=as_json)
        return
    if as_json:
        _emit_envelope({"id": removed.id, "name": removed.name, "deleted": True})
    else:
        click.echo(f"已删除定时任务：{removed.name} ({removed.id})")


@main.group()
def branch() -> None:
    """统一分支协作引擎控制面（离线快照/图 + 在线 IPC，支持 --json）。"""


@branch.command("list")
@click.option("--session", "session_id", default=None, help="仅列指定父会话的分支。")
@click.option("--state", default=None, help="按状态过滤。")
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def branch_list_cmd(session_id: str | None, state: str | None, as_json: bool) -> None:
    """离线读取分支运行态快照列表。"""
    from xsgent.agent.branch import load_branch_snapshots

    rows = load_branch_snapshots(session_id=session_id, state=state)
    if as_json:
        _emit_envelope(rows)
        return
    if not rows:
        click.echo("没有分支快照。")
        return
    for r in rows:
        wt = f" wt:{r['worktree_id']}" if r.get("worktree_id") else ""
        stale = " [STALE]" if r.get("stale") else ""
        click.echo(
            f"- {r['branch_id']} [{r['state']}] role={r.get('role') or '-'}"
            f"{wt}{stale} ({r['child_id']})"
        )


@branch.command("status")
@click.argument("branch_id")
@click.option("--session", "session_id", default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def branch_status_cmd(branch_id: str, session_id: str | None, as_json: bool) -> None:
    """离线查看单个分支详情快照。"""
    from xsgent.agent.branch import BranchControlError, find_branch_snapshot

    try:
        data = find_branch_snapshot(branch_id, session_id=session_id)
    except BranchControlError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data)
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


@branch.command("logs")
@click.argument("branch_id")
@click.option("--since", default=0, type=int, show_default=True)
@click.option("--tail", default=15, type=int, show_default=True)
@click.option("--session", "session_id", default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def branch_logs_cmd(
    branch_id: str, since: int, tail: int, session_id: str | None, as_json: bool
) -> None:
    """离线读取分支子会话 JSONL 增量日志。"""
    from xsgent.agent.branch import BranchControlError, read_branch_logs_offline

    try:
        data = read_branch_logs_offline(branch_id, since=since, tail=tail, session_id=session_id)
    except BranchControlError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data)
        return
    for evt in data["events"]:
        click.echo(f"#{evt['seq']} {evt['kind']}: {evt['summary']}")
    click.echo(f"next_since={data['next_since']}")


@branch.command("signals")
@click.option("--since", "since_signal", default=0, type=int, show_default=True)
@click.option("--facts-only", is_flag=True, help="仅输出去重后的最新事实账本。")
@click.option("--session", "session_id", default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def branch_signals_cmd(
    since_signal: int, facts_only: bool, session_id: str | None, as_json: bool
) -> None:
    """离线查看事实账本与信号时间线。"""
    from xsgent.agent.branch import load_branch_signals_offline

    data = load_branch_signals_offline(
        session_id=session_id, since_signal=since_signal, facts_only=facts_only
    )
    if as_json:
        _emit_envelope(data)
        return
    if not data["facts"] and not data["signals"]:
        click.echo("没有事实或信号记录。")
        return
    if data["facts"]:
        click.echo("事实账本：")
        for f in data["facts"]:
            click.echo(f"- [{f['key']}] (r{f['revision']}, {f['confidence']}) {f['value']}")
    if data["signals"]:
        click.echo("信号时间线：")
        for s in data["signals"]:
            click.echo(f"- [{s['id']}] @{s['source_branch']} {s['kind']}: {s['summary']}")


@branch.command("graph")
@click.option("--session", "session_id", default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def branch_graph_cmd(session_id: str | None, as_json: bool) -> None:
    """输出认知 Git DAG（ASCII 树或 JSON）。"""
    from xsgent.agent.branch import load_branch_graph_offline

    data = load_branch_graph_offline(session_id=session_id)
    if as_json:
        _emit_envelope(data)
    else:
        click.echo(str(data["ascii"]))


def _agent_ipc_call(
    op: str,
    args: dict[str, Any],
    *,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
    operation_id: str | None = None,
) -> None:
    from xsgent.agent.branch import BranchControlError
    from xsgent.agent.branch.models import HOST_NOT_RUNNING, IPC_OUTCOME_UNKNOWN
    from xsgent.agent.ipc import call_session_ipc, find_active_session_socket

    def on_operation_id(value: str) -> None:
        nonlocal operation_id
        operation_id = value
        if not as_json:
            click.echo(f"operation_id: {value}", err=True)

    try:
        sock = find_active_session_socket(cwd or Path.cwd(), session_id=session_id)
        resp = asyncio.run(
            call_session_ipc(
                sock, op, args, operation_id=operation_id, on_operation_id=on_operation_id
            )
        )
    except KeyboardInterrupt:
        if operation_id is None:
            raise
        _handle_control_error(
            BranchControlError(
                IPC_OUTCOME_UNKNOWN,
                "调用者中断等待，原操作结果未知",
                data={"operation_id": operation_id, "state": "unknown"},
                next_action=f"核对原宿主状态，使用 --operation-id {operation_id} 重试原请求。",
            ),
            as_json=as_json,
        )
        return
    except BranchControlError as exc:
        if operation_id and exc.code == HOST_NOT_RUNNING:
            exc = BranchControlError(
                IPC_OUTCOME_UNKNOWN,
                "无法核对原宿主操作结果，不自动重放",
                data={"operation_id": operation_id, "state": "unknown"},
                next_action="先核对分支状态，勿发送新操作。",
            )
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        click.echo(json.dumps(resp, ensure_ascii=False, indent=2))
    else:
        click.echo(
            json.dumps(resp.get("data") if resp.get("ok") else resp, ensure_ascii=False, indent=2)
        )
    if not resp.get("ok"):
        raise SystemExit(1)


@branch.command("send")
@click.argument("branch_id")
@click.argument("text")
@click.option("--urgency", type=click.Choice(["soft", "hard"]), default="soft", show_default=True)
@click.option("--no-wake", is_flag=True, help="仅写入 inbox，不触发模型调用。")
@click.option("--session", "session_id", default=None)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True)
@click.option("--operation-id", default=None, help="同一宿主操作回执 ID；重试原请求时使用。")
def branch_send_cmd(
    branch_id: str,
    text: str,
    urgency: str,
    no_wake: bool,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
    operation_id: str | None,
) -> None:
    """向活跃会话中的分支发送消息（需宿主正在运行）。"""
    _agent_ipc_call(
        "branch.send",
        {"branch_id": branch_id, "text": text, "urgency": urgency, "wake": not no_wake},
        session_id=session_id,
        cwd=cwd,
        as_json=as_json,
        operation_id=operation_id,
    )


@branch.command("wait")
@click.argument("branch_ids", nargs=-1)
@click.option(
    "--until",
    type=click.Choice(["any", "done", "signal", "review"]),
    default="done",
    show_default=True,
)
@click.option("--timeout", "timeout_seconds", default=300, type=int, show_default=True)
@click.option("--session", "session_id", default=None)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True)
def branch_wait_cmd(
    branch_ids: tuple[str, ...],
    until: str,
    timeout_seconds: int,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
) -> None:
    """等待活跃会话中的分支到达稳态、新信号或验收结论（需宿主正在运行）。"""
    _agent_ipc_call(
        "branch.wait",
        {
            "branch_ids": list(branch_ids) or None,
            "until": until,
            "timeout_seconds": timeout_seconds,
        },
        session_id=session_id,
        cwd=cwd,
        as_json=as_json,
    )


@branch.command("stop")
@click.argument("branch_id")
@click.option("--reason", default="", help="停止原因说明。")
@click.option("--close", is_flag=True, help="彻底关闭句柄（保留有改动的 worktree）。")
@click.option("--session", "session_id", default=None)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True)
@click.option("--operation-id", default=None, help="同一宿主操作回执 ID；重试原请求时使用。")
def branch_stop_cmd(
    branch_id: str,
    reason: str,
    close: bool,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
    operation_id: str | None,
) -> None:
    """停止或关闭活跃会话中的分支（需宿主正在运行）。"""
    _agent_ipc_call(
        "branch.stop",
        {"branch_id": branch_id, "reason": reason, "close": close},
        session_id=session_id,
        cwd=cwd,
        as_json=as_json,
        operation_id=operation_id,
    )


@main.group()
def agent() -> None:
    """子 Agent 控制面兼容别名（内部转调统一 Branch 服务）。"""


@agent.command("list")
@click.option("--session", "session_id", default=None, help="仅列指定父会话的子代理。")
@click.option("--state", default=None, help="按状态过滤。")
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def agent_list_cmd(session_id: str | None, state: str | None, as_json: bool) -> None:
    """离线读取子代理运行态快照列表（兼容别名）。"""
    from xsgent.agent.branch import load_branch_snapshots

    rows = [
        {**r, "agent_id": r["branch_id"]}
        for r in load_branch_snapshots(session_id=session_id, state=state)
    ]
    if as_json:
        _emit_envelope(rows)
        return
    if not rows:
        click.echo("没有子代理快照。")
        return
    for r in rows:
        wt = f" wt:{r['worktree_id']}" if r.get("worktree_id") else ""
        click.echo(
            f"- {r['agent_id']} [{r['state']}] role={r.get('role') or '-'}{wt} ({r['child_id']})"
        )


@agent.command("status")
@click.argument("agent_id")
@click.option("--session", "session_id", default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def agent_status_cmd(agent_id: str, session_id: str | None, as_json: bool) -> None:
    """离线查看子代理详情快照（兼容别名）。"""
    from xsgent.agent.branch import BranchControlError, find_branch_snapshot

    try:
        raw = find_branch_snapshot(agent_id, session_id=session_id)
        data = {**raw, "agent_id": raw["branch_id"]}
    except BranchControlError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data)
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


@agent.command("logs")
@click.argument("agent_id")
@click.option("--since", default=0, type=int, show_default=True)
@click.option("--tail", default=15, type=int, show_default=True)
@click.option("--session", "session_id", default=None)
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def agent_logs_cmd(
    agent_id: str, since: int, tail: int, session_id: str | None, as_json: bool
) -> None:
    """离线读取子代理子会话 JSONL 增量日志（兼容别名）。"""
    from xsgent.agent.branch import BranchControlError, read_branch_logs_offline

    try:
        data = read_branch_logs_offline(agent_id, since=since, tail=tail, session_id=session_id)
    except BranchControlError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data)
        return
    for evt in data["events"]:
        click.echo(f"#{evt['seq']} {evt['kind']}: {evt['summary']}")
    click.echo(f"next_since={data['next_since']}")


@agent.command("send")
@click.argument("agent_id")
@click.argument("text")
@click.option("--no-wake", is_flag=True, help="仅写入 inbox，不触发模型调用。")
@click.option("--session", "session_id", default=None)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True)
@click.option("--operation-id", default=None, help="同一宿主操作回执 ID；重试原请求时使用。")
def agent_send_cmd(
    agent_id: str,
    text: str,
    no_wake: bool,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
    operation_id: str | None,
) -> None:
    """向活跃会话中的子代理发送消息（需宿主正在运行）。"""
    _agent_ipc_call(
        "agent.send",
        {"agent_id": agent_id, "text": text, "wake": not no_wake},
        session_id=session_id,
        cwd=cwd,
        as_json=as_json,
        operation_id=operation_id,
    )


@agent.command("wait")
@click.argument("agent_ids", nargs=-1, required=True)
@click.option(
    "--until", type=click.Choice(["done", "idle", "any"]), default="done", show_default=True
)
@click.option("--timeout", "timeout_seconds", default=300, type=int, show_default=True)
@click.option("--session", "session_id", default=None)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True)
def agent_wait_cmd(
    agent_ids: tuple[str, ...],
    until: str,
    timeout_seconds: int,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
) -> None:
    """等待活跃会话中的子代理到达稳态（需宿主正在运行）。"""
    _agent_ipc_call(
        "agent.wait",
        {"agent_ids": list(agent_ids), "until": until, "timeout_seconds": timeout_seconds},
        session_id=session_id,
        cwd=cwd,
        as_json=as_json,
    )


@agent.command("stop")
@click.argument("agent_id")
@click.option("--close", is_flag=True, help="彻底关闭句柄（保留有改动的 worktree）。")
@click.option("--session", "session_id", default=None)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True)
@click.option("--operation-id", default=None, help="同一宿主操作回执 ID；重试原请求时使用。")
def agent_stop_cmd(
    agent_id: str,
    close: bool,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
    operation_id: str | None,
) -> None:
    """停止或关闭活跃会话中的子代理（需宿主正在运行）。"""
    _agent_ipc_call(
        "agent.stop",
        {"agent_id": agent_id, "close": close},
        session_id=session_id,
        cwd=cwd,
        as_json=as_json,
        operation_id=operation_id,
    )


@main.command("install-info")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出安装形态信息。")
def install_info_cmd(as_json: bool) -> None:
    """显示当前 xsgent 的安装模式与在线更新支持状态（0046）。"""
    from xsgent.app.update_lifecycle import detect_install_info

    info = detect_install_info()
    if as_json:
        click.echo(json.dumps(info.to_dict(), ensure_ascii=False, indent=2))
        return
    click.echo(f"版本: v{info.version}")
    click.echo(f"安装模式: {info.install_mode}")
    click.echo(f"支持在线更新: {'是' if info.update_supported else '否'}")
    click.echo(f"受管根目录: {info.managed_root}")
    if info.current_dir:
        click.echo(f"当前版本目录: {info.current_dir}")
    if info.reason:
        click.echo(f"说明: {info.reason}")
