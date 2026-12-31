"""斜杠命令注册表：行模式处理、提示词命令与参数补全（设计 0009 §8）。

本模块属于 L3，不依赖 ``xsgent.cli``、``xsgent.tui``、``xsgent.web``；前端只通过
:class:`CommandContext` / :class:`CompletionContext` 注入所需状态。
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import platform
import re
import shlex
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from xsgent import __version__, model_catalog, persona
from xsgent.agent.background import JOBS
from xsgent.agent.branch import (
    STRATEGY_GUIDE,
    branch_tool_schemas,
)
from xsgent.agent.context import estimate_messages_tokens, estimate_tokens
from xsgent.agent.instruction_cleaning import InstructionCleaning, cached_replacements
from xsgent.agent.loop import compose_system_prompt
from xsgent.agent.permissions import PRESETS, SandboxMode, confines_to_workspace
from xsgent.agent.session import (
    Session,
    SessionError,
    SessionStore,
    SessionSummary,
    fork_session,
    is_temp_workspace,
)
from xsgent.agent.todo import todo_tool_schema
from xsgent.agent.toolchain.worker import run_thread_settled
from xsgent.app import downloads
from xsgent.app import providers as provider_service
from xsgent.app.renderer import ChatRenderer
from xsgent.config import (
    API_LABELS,
    REASONING_EFFORTS,
    ProviderConfig,
    Settings,
    all_providers,
    config_path,
    providers_path,
    resolve_model,
)
from xsgent.extensions import features
from xsgent.extensions.runtime import ExtensionRuntime, preview_registry
from xsgent.extensions.snapshot import PluginCommandSpec
from xsgent.project_context import collect_instruction_sources
from xsgent.remote.active import origin_for, workspace_for, workspace_registry

if TYPE_CHECKING:  # 只在类型检查时引用，运行时不导入沙箱实现
    from xsgent.agent.sandbox_linux import SandboxProvider

GIT_TIMEOUT_SECONDS = 5.0
_REMOTE_SUBCOMMANDS = ("cd", "status", "off")
_GOAL_ARGUMENT_COMPLETIONS = ("clear", "pause", "resume", "budget")
_EFFORT_LABELS = {
    "auto": "自动（不指定，由服务端决定）",
    "off": "关闭思考",
    "minimal": "最少",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "很高",
    "max": "最高",
    "ultra": "超强",
    "persistent": "持久",
}


@dataclass
class CommandContext:
    """执行斜杠命令所需的全部上下文。"""

    settings: Settings
    session: Session
    store: SessionStore
    root: Path
    renderer: ChatRenderer
    provider: SandboxProvider | None = None
    extensions: ExtensionRuntime | None = None
    frontend: str = "line"
    extra_commands: Mapping[str, PluginCommandSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class CommandResult:
    """命令执行结果：可能换到新会话，以及是否继续主循环。"""

    session: Session
    keep_going: bool = True


@dataclass(frozen=True)
class CompletionContext:
    """补全所需的最小上下文（字段都可缺省，前端按需填充）。"""

    settings: Settings | None = None
    session: Session | None = None
    store: SessionStore | None = None
    root: Path | None = None
    extensions: ExtensionRuntime | None = None
    skills: tuple[str, ...] = ()
    themes: tuple[str, ...] = ()
    extra_commands: Mapping[str, PluginCommandSpec] = field(default_factory=dict)


ExtraCommands = Mapping[str, PluginCommandSpec] | Sequence[PluginCommandSpec]


CommandHandler = Callable[[CommandContext, str], Awaitable[CommandResult]]
PromptBuilder = Callable[[str, Path], str]
CompleteFn = Callable[[CompletionContext, list[str], str], list[str]]


@dataclass(frozen=True)
class CommandSpec:
    """一条斜杠命令的说明、处理函数、提示词模板与补全函数。"""

    name: str
    summary: str
    usage: str = ""
    handler: CommandHandler | None = None
    prompt: PromptBuilder | None = None
    aliases: tuple[str, ...] = ()
    complete: CompleteFn | None = None


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def _dedup(items: Sequence[str]) -> list[str]:
    """按首次出现顺序去重。"""
    return list(dict.fromkeys(items))


def _filter(items: Sequence[str], prefix: str) -> list[str]:
    """保留匹配前缀的候选并去重。"""
    return _dedup([item for item in items if item.startswith(prefix)])


def _spec_list(extra: ExtraCommands | None) -> list[PluginCommandSpec]:
    """把 mapping 或序列形式的插件命令转成规范列表（插件名排序由快照保证）。"""
    if not extra:
        return []
    if isinstance(extra, Mapping):
        return list(extra.values())
    return list(extra)


def _extra_maps(
    extra_commands: ExtraCommands | None = None,
    *,
    context_extra: Mapping[str, PluginCommandSpec] | None = None,
    extensions: ExtensionRuntime | None = None,
) -> tuple[dict[str, PluginCommandSpec], dict[str, str]]:
    """收集插件命令的正式名映射与别名映射；内置命令与别名永远优先。"""
    specs: list[PluginCommandSpec] = []
    specs.extend(_spec_list(context_extra))
    specs.extend(_spec_list(extra_commands))
    if extensions is not None:
        specs.extend(_spec_list(extensions.commands))
    by_name: dict[str, PluginCommandSpec] = {}
    for spec in specs:
        if not spec.name or spec.name in COMMANDS or spec.name in _ALIASES:
            continue
        by_name.setdefault(spec.name, spec)
    alias_map: dict[str, str] = {}
    for name, spec in by_name.items():
        for alias in spec.aliases:
            if alias in COMMANDS or alias in _ALIASES or alias in by_name or alias in alias_map:
                continue
            alias_map[alias] = name
    return by_name, alias_map


def _resolve_builtin(name: str) -> str:
    """只在内置命令表中解析名字（未命中返回原样）。"""
    cleaned = name.strip()
    canonical = _ALIASES.get(cleaned)
    if canonical is not None:
        return canonical
    if cleaned in COMMANDS:
        return cleaned
    return name


def _resolve_extra(
    name: str,
    by_name: Mapping[str, PluginCommandSpec],
    aliases: Mapping[str, str],
) -> str | None:
    cleaned = name.strip()
    if cleaned in by_name:
        return cleaned
    return aliases.get(cleaned)


def _instruction_cleaning(settings: Settings, model: str) -> InstructionCleaning | None:
    """按配置得出项目指令清洗参数；未设阈值时返回 None（关闭）。"""
    if settings.instructions_clean_threshold is None:
        return None
    from xsgent.config import resolve_aux_model

    return InstructionCleaning(
        threshold=settings.instructions_clean_threshold,
        model=resolve_aux_model(settings, "instructions_clean", fallback=model),
    )


def _preview_registry(ctx: CommandContext) -> Any:
    """构造与当前会话一致的只读预览工具注册表。"""
    return workspace_registry(
        ctx.root,
        command_timeout=ctx.settings.command_timeout_seconds,
        confine_to_root=confines_to_workspace(ctx.session.permission),
        provider=ctx.provider,
        web_search=ctx.settings.web_search,
    )


def _preview_notes(
    settings: Settings,
    session: Session,
    root: Path,
    registry: Any,
    extensions: ExtensionRuntime | None,
) -> tuple[list[str], bool]:
    """预览用的扩展提示词片段（与回合里拼装的一致），并注册 skill 工具。"""
    loaded = features.load_features(
        root,
        extra_hooks=extensions.hooks if extensions is not None else (),
        extra_skills=extensions.skills if extensions is not None else (),
    )
    for tool in loaded.tools:
        if registry.get(tool.name) is None:
            registry.register(tool)
    notes = extensions.current_prompt_notes() if extensions is not None else []
    can_delegate = session.depth < settings.max_branch_depth
    expert_note = loaded.agent.expert_note() if can_delegate else None
    notes = [*notes, *loaded.notes, *([expert_note] if expert_note else [])]
    return notes, can_delegate


def _effective_effort(settings: Settings, session: Session) -> str | None:
    """实际生效的思考强度：会话指定的优先，否则是全局设置。"""
    if session.reasoning_effort is None:
        return settings.reasoning_effort
    return None if session.reasoning_effort == "auto" else session.reasoning_effort


def _provider_key_text(provider: ProviderConfig) -> str:
    """来源是否有密钥（绝不输出密钥内容）。"""
    return "有密钥" if provider.has_key else "无密钥"


def _sandbox_backend_text(provider: SandboxProvider | None) -> str:
    """给用户看的沙箱后端说明。"""
    backend = provider.describe() if provider is not None else None
    if backend is None:
        return "不可用（命令会 fail-closed）"
    return backend.label


def _workspace_key(root: Path | None, session: Session | None) -> str | None:
    """会话的工作区键：本机是规范路径，远端带机器前缀。"""
    if session is not None:
        if session.remote is not None:
            return f"{session.remote}{session.cwd}"
        return str(Path(session.cwd).resolve())
    if root is not None:
        remote = origin_for(root)
        return f"{remote}{root}" if remote is not None else str(root.resolve())
    return None


def _recent_workspace_sessions(ctx: CommandContext) -> list[SessionSummary]:
    """本工作区最近的其他会话（按最近使用时间倒序）。"""
    current_key = _workspace_key(ctx.root, ctx.session)
    summaries = ctx.store.list_sessions(
        include_temp=ctx.root is not None and is_temp_workspace(ctx.root)
    )
    return [
        summary
        for summary in summaries
        if summary.id != ctx.session.id and summary.workspace_key == current_key
    ]


def _recent_sessions_complete(ctx: CompletionContext) -> list[SessionSummary]:
    """补全用：按补全上下文取本工作区最近会话。"""
    if ctx.store is None:
        return []
    current_key = _workspace_key(ctx.root, ctx.session)
    if current_key is None:
        return []
    return [
        summary
        for summary in ctx.store.list_sessions(
            include_temp=ctx.root is not None and is_temp_workspace(ctx.root)
        )
        if (ctx.session is None or summary.id != ctx.session.id)
        and summary.workspace_key == current_key
    ]


def _content_text(content: Any) -> str:
    """把消息 content 转成纯文本（支持字符串与分段数组）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                value = cast(dict[str, Any], part).get("text")
                if isinstance(value, str):
                    parts.append(value)
        return "\n".join(parts)
    return ""


def assistant_texts(session: Session) -> list[str]:
    """会话里的助手回答文本（最近的在前）。"""
    texts: list[str] = []
    for message in reversed(session.messages):
        if not isinstance(message, dict):
            continue
        data = cast(dict[str, Any], message)
        if data.get("role") != "assistant":
            continue
        text = _content_text(data.get("content")).strip()
        if text:
            texts.append(text)
    return texts


_assistant_texts = assistant_texts  # 兼容旧引用


def osc52_sequence(text: str) -> str:
    """生成复制文本到系统剪贴板的 OSC 52 转义序列（纯函数，便于测试）。"""
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"\x1b]52;c;{encoded}\x07"


def _safe_file_stem(text: str) -> str:
    """把标题清理成安全的文件名片段（不含路径分隔符、控制字符与保留符号）。"""
    cleaned = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', "-", text)
    cleaned = re.sub(r"\s+", "-", cleaned).strip(".-_ ")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    return cleaned[:40].strip(".-_ ") or "session"


def _default_export_name(session: Session) -> str:
    """``/export`` 的默认文件名：``xsgent-<标题>-<时间>.md``（标题与时间都做过清理）。"""
    title = _safe_file_stem(session.title or session.id)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"xsgent-{title}-{stamp}.md"


def _markdown_export(session: Session) -> str:
    """把会话渲染成 Markdown。"""
    title = session.title or session.id
    lines = [
        f"# {title}",
        "",
        f"- 会话 ID：{session.id}",
        f"- 创建时间：{session.created_at}",
        f"- 工作区：{session.cwd}",
        f"- 消息数：{len(session.messages)}",
        "",
    ]
    role_labels = {
        "user": "用户",
        "assistant": "助手",
        "tool": "工具",
        "system": "系统",
    }
    for message in session.messages:
        if not isinstance(message, dict):
            continue
        data = cast(dict[str, Any], message)
        role = str(data.get("role", ""))
        label = role_labels.get(role, role)
        text = _content_text(data.get("content"))
        calls = data.get("tool_calls")
        lines.extend([f"## {label}", ""])
        if text.strip():
            lines.extend([text, ""])
        if calls:
            lines.extend(
                [
                    "工具调用：",
                    "```json",
                    json.dumps(calls, ensure_ascii=False, indent=2),
                    "```",
                    "",
                ]
            )
        if not text.strip() and not calls:
            lines.extend(["（空）", ""])
    return "\n".join(lines)


def _git_output(root: Path, *args: str) -> tuple[bool, str]:
    """在 root 跑只读 git 命令；失败返回错误文本。"""
    from xsgent.agent.git_state import run_internal_git

    try:
        result = run_internal_git(
            root,
            *args,
            purpose="internal_query",
            timeout=GIT_TIMEOUT_SECONDS,
            disable_filters=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip()
    return True, result.stdout.rstrip()


def _workspace_paths(root: Path, prefix: str, limit: int = 200) -> list[str]:
    """按前缀列出工作区里的文件与目录（跳过常见大目录）。"""
    skip = {".git", ".xsgent", ".venv", "node_modules", "__pycache__"}
    found: list[str] = []
    try:
        for current, dirs, files in os.walk(root):
            dirs[:] = sorted(name for name in dirs if name not in skip)
            base = Path(current)
            entries = sorted([*dirs, *files])
            for name in entries:
                path = base / name
                try:
                    rel = path.relative_to(root).as_posix()
                except ValueError:
                    continue
                if rel.startswith(prefix):
                    found.append(rel)
                    if len(found) >= limit:
                        return found
    except OSError:
        return found
    return found


# ---------------------------------------------------------------------------
# 各命令处理函数
# ---------------------------------------------------------------------------


async def _handle_status(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    session = ctx.session
    settings = ctx.settings
    model_name = session.model or settings.model
    route = resolve_model(settings, model_name)
    model_source = "本会话指定" if session.model is not None else "全局默认"
    api_label = API_LABELS.get(route.provider.api, route.provider.api)
    effort = _effective_effort(settings, session) or "auto"
    workspace = workspace_for(ctx.root)
    if workspace is not None:
        remote_text = f"（远程 {workspace.describe()}）"
    elif session.remote or origin_for(ctx.root):
        remote_text = f"（远程 {session.remote or origin_for(ctx.root)}）"
    else:
        remote_text = "（本机）"
    extensions = ctx.extensions
    mcp_count = len(extensions.mcp.statuses()) if extensions and extensions.mcp else 0
    plugin_count = len(extensions.plugins) if extensions is not None else 0
    lines = [
        f"xsgent {__version__} · 前端：{ctx.frontend}",
        f"会话：{session.id} · 标题：{session.title or '（未命名）'} · "
        f"{len(session.messages)} 条消息",
        f"工作区：{ctx.root}{remote_text}",
        f"模型：{route.name}（来源：{route.provider.label} [{route.provider.id}]，{model_source}）"
        f" · 形式：{api_label} · 地址：{route.provider.base_url}"
        f" · {_provider_key_text(route.provider)} · 思考强度：{effort}",
        f"权限：{session.permission.describe()} · 沙箱模式：{session.permission.sandbox.value}"
        f" · 审批策略：{session.permission.approval.value}"
        f" · 沙箱后端：{_sandbox_backend_text(ctx.provider)}",
        f"扩展：MCP 服务器 {mcp_count} 个 · 插件 {plugin_count} 个",
        f"配置文件：{config_path()}",
        f"模型来源文件：{providers_path()}",
    ]
    ctx.renderer.info("\n".join(lines))
    return CommandResult(session)


async def _handle_config(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    settings = ctx.settings
    session = ctx.session
    model_name = session.model or settings.model
    route = resolve_model(settings, model_name)
    effort = _effective_effort(settings, session) or "auto"
    api_label = API_LABELS.get(route.provider.api, route.provider.api)
    budget, budget_source = model_catalog.effective_context_budget(settings, model_name)
    keep_budget = model_catalog.effective_compact_keep(settings, budget, model_name)
    lines = [
        "生效配置摘要：",
        f"  模型：{route.name} · 来源 {route.provider.id} · {api_label}"
        f" · {route.provider.base_url} · {_provider_key_text(route.provider)}",
        f"  思考强度：{effort}；权限：{session.permission.describe()}；"
        f"沙箱后端：{_sandbox_backend_text(ctx.provider)}",
        f"  上下文预算：{budget} tokens（{budget_source}） · 压缩保留：{keep_budget} tokens",
        f"  轮次上限：{settings.max_turns}（分支 {settings.branch_max_turns}） · "
        f"命令超时：{settings.command_timeout_seconds}s · "
        f"分支：{settings.branch_model or '继承主模型'} / "
        f"{settings.branch_reasoning_effort or '继承强度'} / "
        f"{settings.branch_timeout_seconds}s / "
        f"默认上下文 {settings.branch_default_context} · "
        f"继承 MCP：{'开' if settings.branch_inherit_mcp else '关'} · "
        f"路由分叉：{'开' if settings.branch_router_enabled else '关'}"
        f"（{settings.branch_router_model or '复用主模型'}"
        f"/{settings.branch_router_effort or 'auto'}"
        f"，剪枝 {settings.branch_prune_policy}）",
        f"  用户名称：{session.user_name} · 助手名称：{session.agent_name}",
        f"  配置文件：{config_path()}",
        f"  模型来源：{providers_path()}",
        "提示：TUI / Web 里用 /config 打开设置页；行模式请直接编辑配置文件。",
    ]
    ctx.renderer.info("\n".join(lines))
    return CommandResult(session)


async def _handle_theme(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    ctx.renderer.info("配色切换（/theme）只在 TUI / Web 里可用，行模式不适用。")
    return CommandResult(ctx.session)


async def _handle_effort(ctx: CommandContext, argument: str) -> CommandResult:
    session = ctx.session
    settings = ctx.settings
    model_name = session.model or settings.model
    has_catalog_levels = model_catalog.has_model_reasoning_efforts(settings, model_name)
    supported = model_catalog.model_reasoning_efforts(settings, model_name)
    text = argument.strip().lower()
    if not text:
        current = _effective_effort(settings, session) or "auto"
        source = "全局设置" if session.reasoning_effort is None else "本会话指定"
        choices_text = " / ".join(["auto", *supported])
        scope_note = (
            f"当前模型（{model_name}）支持：{choices_text}"
            if has_catalog_levels
            else f"可选：{choices_text}"
        )
        ctx.renderer.info(
            f"思考强度：{current}（{_EFFORT_LABELS.get(current, current)}；{source}）\n"
            f"{scope_note}；/effort default 回到全局设置。"
            "不是所有模型都支持每个档位，模型目录已上报支持列表时会自动校验并在不兼容时回退 auto。"
        )
        return CommandResult(session)
    target = (
        None if text in ("default", "reset", "inherit") else ("off" if text == "none" else text)
    )
    try:
        changed = session.set_reasoning_effort(target)
    except ValueError as exc:
        ctx.renderer.error(str(exc))
        return CommandResult(session)
    current = _effective_effort(settings, session) or "auto"
    state = "已设为" if changed else "已经是"
    ctx.renderer.info(
        f"思考强度{state} {current}（{_EFFORT_LABELS.get(current, current)}），"
        "下一次模型请求起生效。"
    )
    if has_catalog_levels and current != "auto" and current not in supported:
        ctx.renderer.warning(
            f"提示：模型目录显示 {model_name} 仅支持 {' / '.join(supported)}，"
            f"不支持 {current}，实际发请求时将自动回退为 auto。"
        )
    return CommandResult(session)


async def _handle_providers(ctx: CommandContext, argument: str) -> CommandResult:
    settings = ctx.settings
    action, _, rest = argument.strip().partition(" ")
    if action != "test":
        ctx.renderer.info(provider_service.describe_providers(settings))
        return CommandResult(ctx.session)
    wanted = rest.strip()
    targets = [
        provider
        for provider in all_providers(settings, include_disabled=True)
        if not wanted or provider.id == wanted
    ]
    if not targets:
        ctx.renderer.error(f"没有这个模型来源：{wanted}（/providers 查看全部）")
        return CommandResult(ctx.session)
    for provider in targets:
        ctx.renderer.info(f"正在测试 {provider.id}（{provider.base_url}）…")
        result = await provider_service.test_provider(settings, provider)
        payload = result.payload()
        steps = "\n".join(f"  {step}" for step in payload["steps"])
        message = f"{provider.id}：{payload['summary']}" + (f"\n{steps}" if steps else "")
        (ctx.renderer.info if payload["ok"] else ctx.renderer.warning)(message)
    return CommandResult(ctx.session)


async def _handle_context(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    settings = ctx.settings
    session = ctx.session
    registry = _preview_registry(ctx)
    notes, can_delegate = _preview_notes(settings, session, ctx.root, registry, ctx.extensions)
    prompt = compose_system_prompt(
        session,
        registry,
        extension_notes=notes,
        can_delegate=can_delegate,
        instruction_cleaning=_instruction_cleaning(settings, session.model or settings.model),
    )
    from xsgent.agent.sleep_tool import sleep_tool_schema

    visible = preview_registry(registry, ctx.extensions, settings)
    escalation = session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
    schemas: list[Any] = [
        *visible.schemas(include_escalation=escalation),
        todo_tool_schema(),
        sleep_tool_schema(),
    ]
    if session.depth == 0:
        from xsgent.agent.scheduler import schedule_tool_schema

        schemas.append(schedule_tool_schema())
    if can_delegate:
        schemas.extend(
            branch_tool_schemas(
                "trunk" if session.depth == 0 else "branch",
                depth=session.depth,
                max_branch_depth=settings.max_branch_depth,
            )
        )
    prompt_tokens = estimate_tokens(prompt)
    tools_tokens = estimate_tokens(json.dumps(schemas, ensure_ascii=False))
    history_tokens = estimate_messages_tokens(session.messages)
    used = prompt_tokens + tools_tokens + history_tokens
    budget, budget_source = model_catalog.effective_context_budget(
        settings, session.model or settings.model
    )
    from xsgent.config import resolve_model
    from xsgent.context_policy import resolve_proportional_context_budget

    model = session.model or settings.model
    route = resolve_model(settings, model)
    configured, _ = model_catalog.configured_context_budget(settings, model)
    provider_window = model_catalog.model_context_window(settings, model)
    ratios = model_catalog.model_context_ratios(settings, model)
    reserve = route.provider.max_output_tokens or 1024
    if route.provider.api == "anthropic":
        from xsgent.protocols.anthropic import output_token_reserve

        reserve = output_token_reserve(
            route.provider.max_output_tokens, _effective_effort(settings, session)
        )
    resolved = resolve_proportional_context_budget(
        configured_window=configured,
        provider_window=provider_window,
        output_reserve=reserve,
        fixed_prefix_tokens=prompt_tokens + tools_tokens,
        ratio_profile=ratios,
    )
    remaining = max(0, resolved.usable_input_cap - used)
    lines = [
        "上下文占用估算（启发式，可能有偏差）：",
        f"  系统提示词：约 {prompt_tokens} tokens",
        f"  工具定义（{len(schemas)} 个）：约 {tools_tokens} tokens",
        f"  对话历史（{len(session.messages)} 条消息）：约 {history_tokens} tokens",
        f"  合计：约 {used} / {budget} tokens（{budget_source}），剩余约 {remaining} tokens",
    ]
    lines.extend(
        [
            f"  配置额度：{configured}；提供方窗口：{provider_window or '未知'}",
            f"  可用输入额度估算：{resolved.usable_input_cap}；"
            f"自动压缩：{resolved.auto_compact_tokens}",
            (
                f"  最近原文保留：{model_catalog.effective_compact_keep(settings, budget, model)}"
                " tokens"
                f"（{'显式比例' if ratios is not None else '兼容模式'}；实际受预留与校准约束）"
            ),
        ]
    )
    if used > resolved.usable_input_cap:
        lines.append("  提示：已超出预算，下回合请求前会检查压缩与裁剪可行性。")
    ctx.renderer.info("\n".join(lines))
    return CommandResult(session)


async def _handle_memory(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    settings = ctx.settings
    cleaning = _instruction_cleaning(settings, ctx.session.model or settings.model)
    replacements = cached_replacements(ctx.root, cleaning)
    lines = ["项目指令文件（按生效顺序）："]
    instruction_sources = collect_instruction_sources(ctx.root)
    if not instruction_sources:
        lines.append("  （没有找到 AGENTS.md / XSGENT.md）")
    for source in instruction_sources:
        cleaned = source.resolved in replacements
        size = len(source.raw.encode("utf-8"))
        state = "已清洗" if cleaned else "未清洗"
        lines.append(f"  {source.path} · {size} 字节 · {state}")
    lines.append("人设文件：")
    for label, path in (
        ("SOUL.md", persona.soul_path()),
        ("USER.md", persona.user_profile_path()),
    ):
        text = await asyncio.to_thread(persona.read_text, path)
        if not text.strip():
            lines.append(f"  {label}：{path} · 未设置")
            continue
        size = len(text.encode("utf-8"))
        note = ""
        if len(text) > persona.MAX_PERSONA_CHARS:
            note = f"（超过 {persona.MAX_PERSONA_CHARS} 字符，注入时截断）"
        lines.append(f"  {label}：{path} · {size} 字节 · 未清洗{note}")
    ctx.renderer.info("\n".join(lines))
    return CommandResult(ctx.session)


async def _handle_diff(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    status_ok, status_text = await _run_git(ctx.root, "status", "--short")
    if not status_ok:
        ctx.renderer.warning("无法读取 git 状态：不是 git 仓库，或未安装 git。")
        return CommandResult(ctx.session)
    diff_ok, diff_text = await _run_git(ctx.root, "diff", "--stat")
    lines = [
        "工作区状态（git status --short）：",
        status_text or "  （无改动）",
        "",
        "差异统计（git diff --stat）：",
        diff_text
        if diff_ok and diff_text
        else ("  （没有未提交的差异）" if diff_ok else "  （无法读取 git diff）"),
    ]
    if ctx.frontend in ("tui", "web"):
        lines.append("提示：TUI / Web 可在 Git 面板查看逐文件差异。")
    ctx.renderer.info("\n".join(lines))
    return CommandResult(ctx.session)


def parse_diagnose_command_args(argument: str) -> tuple[bool, str, list[str], list[str]]:
    """解析 ``/diagnose`` 参数，返回 ``(all_flag, detail, adapters, targets)``。"""
    tokens = shlex.split(argument) if argument.strip() else []
    all_flag = False
    detail = "summary"
    adapters: list[str] = []
    targets: list[str] = []
    index = 0
    while index < len(tokens):
        tok = tokens[index]
        if tok == "--all":
            all_flag = True
        elif tok == "--brief":
            detail = "brief"
        elif tok == "--summary":
            detail = "summary"
        elif tok == "--full":
            detail = "full"
        elif tok in ("--adapter", "-a") and index + 1 < len(tokens):
            index += 1
            adapters.append(tokens[index])
        elif tok.startswith("--adapter="):
            adapters.append(tok.split("=", 1)[1])
        else:
            targets.append(tok)
        index += 1
    return all_flag, detail, adapters, targets


def parse_verify_command_args(argument: str) -> tuple[str, list[str], list[str]]:
    """解析 ``/verify`` 参数，返回 ``(detail, checks, targets)``。"""
    tokens = shlex.split(argument) if argument.strip() else []
    detail = "summary"
    checks: list[str] = []
    targets: list[str] = []
    index = 0
    while index < len(tokens):
        tok = tokens[index]
        if tok == "--brief":
            detail = "brief"
        elif tok == "--summary":
            detail = "summary"
        elif tok == "--full":
            detail = "full"
        elif tok in ("--check", "-c") and index + 1 < len(tokens):
            index += 1
            checks.append(tokens[index])
        elif tok.startswith("--check="):
            checks.append(tok.split("=", 1)[1])
        else:
            targets.append(tok)
        index += 1
    return detail, checks, targets


def _build_toolchain_tool_context(ctx: CommandContext) -> Any:
    from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
    from xsgent.agent.tools import ToolContext

    root = ctx.root.resolve()
    perm = ctx.session.permission
    policy = SandboxExecutionPolicy(
        mode=perm.sandbox,
        workspace_root=root,
        additional_writable_roots=tuple(ctx.settings.additional_dirs),
        network_mode=perm.network_mode,
        strict_isolation=perm.strict_isolation,
    )
    return ToolContext(root=root, policy=policy, provider=ctx.provider)


async def _handle_freeze(ctx: CommandContext, arg: str) -> CommandResult:
    from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

    sid = ctx.session.id
    info = DEFAULT_FREEZE_REGISTRY.freeze(sid, reason=arg.strip())
    reason_text = f"（原因：{info['reason']}）" if info["reason"] else ""
    msg = (
        f"已暂停会话 `{sid}`{reason_text}。输入 `/unfreeze` 可恢复执行。"
        if info["changed"]
        else f"会话 `{sid}` 已处于暂停状态{reason_text}。输入 `/unfreeze` 可恢复执行。"
    )
    ctx.renderer.info(msg)
    return CommandResult(ctx.session)


async def _handle_unfreeze(ctx: CommandContext, arg: str) -> CommandResult:
    del arg
    from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

    sid = ctx.session.id
    info = DEFAULT_FREEZE_REGISTRY.unfreeze(sid)
    msg = (
        f"已恢复会话 `{sid}`（本次暂停 {info['resumed_after_seconds']:.1f}s）。"
        if info["changed"]
        else f"会话 `{sid}` 当前未处于暂停状态。"
    )
    ctx.renderer.info(msg)
    return CommandResult(ctx.session)


async def _handle_diagnose(ctx: CommandContext, argument: str) -> CommandResult:
    from xsgent.agent.toolchain.contract import render_execution_result
    from xsgent.agent.toolchain.facade import DiagnoseRequest, run_diagnose

    try:
        all_flag, detail, adapters, targets = parse_diagnose_command_args(argument)
    except ValueError as exc:
        ctx.renderer.error(f"参数解析失败：{exc}")
        return CommandResult(ctx.session)
    request = DiagnoseRequest(
        targets=targets or None,
        adapters=adapters or None,
        all=all_flag,
        detail=detail,  # type: ignore[arg-type]
    )
    result = await run_diagnose(request, _build_toolchain_tool_context(ctx))
    ctx.renderer.info(render_execution_result(result, detail=detail))  # type: ignore[arg-type]
    return CommandResult(ctx.session)


async def _handle_verify(ctx: CommandContext, argument: str) -> CommandResult:
    tokens = shlex.split(argument) if argument.strip() else []
    if tokens and tokens[0] in ("recipes", "list"):
        from xsgent.agent.verification.recipes import (
            is_recipe_trusted,
            load_verify_recipes,
        )

        recipes = load_verify_recipes(ctx.root)
        if not recipes:
            ctx.renderer.info(
                "当前工作区未配置 .xsgent/verify.json 配方。"
                "可用 `/verify save <命令> [--paths glob]` 沉淀验证配方。"
            )
            return CommandResult(ctx.session)
        lines = [f"项目验证配方（共 {len(recipes)} 条）："]
        for r in recipes:
            trust = "已信任" if is_recipe_trusted(ctx.root, r) else "首次需审批"
            p_str = ", ".join(r.paths) if r.paths else "全仓库"
            lines.append(f"  [{r.id}] ({trust} · {p_str}) `{r.command}`")
        ctx.renderer.info("\n".join(lines))
        return CommandResult(ctx.session)

    if tokens and tokens[0] == "save":
        from xsgent.agent.verification.recipes import (
            VerifyRecipe,
            infer_recipe_from_command,
            save_verify_recipe,
            trust_recipe,
        )

        recipe_id: str | None = None
        paths_opt: list[str] = []
        local_only = False
        cmd_parts: list[str] = []
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--id" and i + 1 < len(tokens):
                recipe_id = tokens[i + 1].strip()
                i += 2
                continue
            if tok == "--paths" and i + 1 < len(tokens):
                paths_opt.extend(x.strip() for x in tokens[i + 1].split(",") if x.strip())
                i += 2
                continue
            if tok == "--local":
                local_only = True
                i += 1
                continue
            cmd_parts.append(tok)
            i += 1
        cmd_text = " ".join(cmd_parts).strip()
        if not cmd_text:
            ctx.renderer.error(
                "用法：/verify save <验证命令> [--id 名称] [--paths glob1,glob2] [--local]"
            )
            return CommandResult(ctx.session)
        base_recipe = infer_recipe_from_command(cmd_text, recipe_id=recipe_id)
        recipe = VerifyRecipe(
            id=base_recipe.id,
            command=base_recipe.command,
            description=base_recipe.description,
            paths=tuple(paths_opt) if paths_opt else base_recipe.paths,
        )
        saved_path = save_verify_recipe(ctx.root, recipe, local=local_only)
        trust_recipe(ctx.root, recipe)
        ctx.renderer.info(f"已保存并信任验证配方 [{recipe.id}] 到 {saved_path}：`{recipe.command}`")
        return CommandResult(ctx.session)

    from xsgent.agent.toolchain.contract import render_execution_result
    from xsgent.agent.toolchain.facade import VerifyRequest, run_verify

    try:
        detail, checks, targets = parse_verify_command_args(argument)
    except ValueError as exc:
        ctx.renderer.error(f"参数解析失败：{exc}")
        return CommandResult(ctx.session)
    request = VerifyRequest(
        targets=targets or None,
        checks=checks or None,
        detail=detail,  # type: ignore[arg-type]
    )
    result = await run_verify(request, _build_toolchain_tool_context(ctx))
    ctx.renderer.info(render_execution_result(result, detail=detail))  # type: ignore[arg-type]
    return CommandResult(ctx.session)


async def _run_git(root: Path, *args: str) -> tuple[bool, str]:
    """在线程里跑 git，避免阻塞事件循环。"""
    import asyncio

    return await asyncio.to_thread(_git_output, root, *args)


async def _handle_copy(ctx: CommandContext, argument: str) -> CommandResult:
    text = argument.strip()
    # 用 isdecimal + int：isdigit 会把上标数字（如 "²"）也算数字，int 会抛 ValueError
    if text:
        try:
            if not text.isdecimal():
                raise ValueError(text)
            number = int(text)
        except ValueError:
            ctx.renderer.error("用法：/copy [N]（N 为最近第几条助手回答，默认 1）")
            return CommandResult(ctx.session)
    else:
        number = 1
    if number < 1:
        ctx.renderer.error("用法：/copy [N]（N 为正整数，默认 1）")
        return CommandResult(ctx.session)
    texts = assistant_texts(ctx.session)
    if number > len(texts):
        ctx.renderer.warning(f"没有第 {number} 条助手回答（当前会话共 {len(texts)} 条）。")
        return CommandResult(ctx.session)
    chosen = texts[number - 1]
    sys.stdout.write(osc52_sequence(chosen))
    sys.stdout.flush()
    ctx.renderer.info(f"已复制最近第 {number} 条助手回答（{len(chosen)} 字符）。")
    return CommandResult(ctx.session)


async def _handle_export(ctx: CommandContext, argument: str) -> CommandResult:
    import shlex

    root = ctx.root.resolve()
    parts = shlex.split(argument) if argument.strip() else []
    fmt = "md"
    raw = ""
    idx = 0
    while idx < len(parts):
        tok = parts[idx]
        if tok == "--format" and idx + 1 < len(parts):
            fmt = parts[idx + 1].lower()
            idx += 2
        elif tok.startswith("--format="):
            fmt = tok.split("=", 1)[1].lower()
            idx += 1
        elif not raw:
            raw = tok
            idx += 1
        else:
            idx += 1
    if fmt not in ("md", "json", "html", "bundle"):
        ctx.renderer.error(f"不支持的导出格式：{fmt}（可选 md / json / html / bundle）")
        return CommandResult(ctx.session)
    if fmt != "md":
        from xsgent.app.audit import default_audit_filename, export_session_audit

        name = raw or default_audit_filename(ctx.session.id, fmt)  # type: ignore[arg-type]
        candidate = Path(name).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        if resolved != root and root not in resolved.parents:
            ctx.renderer.error(f"导出路径必须位于工作区内：{name}")
            return CommandResult(ctx.session)
        try:
            res = await run_thread_settled(
                export_session_audit,
                ctx.store,
                ctx.session.id,
                fmt=fmt,  # type: ignore[arg-type]
                out_path=resolved,
            )
        except Exception as exc:
            ctx.renderer.error(f"导出失败：{exc}")
            return CommandResult(ctx.session)
        red = res["redaction"]
        ctx.renderer.info(
            f"已导出会话审计包（{fmt}）到 {resolved}"
            f"（脱敏 {red['profile']}，命中 {red['hits']} 处）。"
        )
        return CommandResult(ctx.session)
    raw = raw or _default_export_name(ctx.session)
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        ctx.renderer.error(f"导出路径必须位于工作区内：{raw}")
        return CommandResult(ctx.session)
    if resolved.exists() and resolved.is_dir():
        ctx.renderer.error(f"导出路径是目录：{resolved}")
        return CommandResult(ctx.session)
    try:
        exported_md = _markdown_export(ctx.session)

        def _write_export() -> None:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(exported_md, encoding="utf-8")

        await run_thread_settled(_write_export)
    except OSError as exc:
        ctx.renderer.error(f"导出失败：{exc}")
        return CommandResult(ctx.session)
    ctx.renderer.info(f"已导出会话到 {resolved}（{len(ctx.session.messages)} 条消息）。")
    return CommandResult(ctx.session)


_AUDIT_SUBCOMMANDS = (
    "summary",
    "full",
    "security",
    "rsi",
    "export",
    "multi",
    "compare",
    "review",
    "to-eval",
)
_AUDIT_SUB_FLAGS: dict[str, tuple[str, ...]] = {
    "multi": ("--since", "--archetype", "--by-model", "--model"),
    "compare": (
        "--split-date",
        "--from-commit",
        "--to-commit",
        "--from-version",
        "--to-version",
        "--model",
        "--archetype",
        "--since",
    ),
    "review": (
        "--approve",
        "--flag",
        "--actionable",
        "--tag",
        "--linked-commit",
        "--linked-eval-task",
        "--show",
    ),
    "to-eval": ("--name", "--turn-id", "--check-cmd", "--dry-run"),
    "export": ("--format",),
}


def _complete_audit(_ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if not args:
        return _filter(_AUDIT_SUBCOMMANDS, prefix)
    sub = args[0].lower()
    flags = _AUDIT_SUB_FLAGS.get(sub, ())
    return _filter(flags, prefix) if flags else []


async def _handle_audit(ctx: CommandContext, argument: str) -> CommandResult:
    import shlex

    from xsgent.app.audit import (
        append_review_entry,
        build_cohort_comparison,
        build_multi_session_audit,
        build_rsi_report,
        build_session_audit,
        default_audit_filename,
        export_session_audit,
        format_audit_text,
        format_cohort_text,
        format_multi_text,
        format_rsi_markdown,
        generate_eval_skeleton,
        load_review,
        parse_since_days,
        redact_audit_payload,
    )
    from xsgent.app.audit.economics import effective_model_prices

    prices = effective_model_prices(ctx.settings)

    try:
        tokens = shlex.split(argument.strip()) if argument.strip() else []
    except ValueError as exc:
        ctx.renderer.error(f"参数解析失败：{exc}")
        return CommandResult(ctx.session)

    sub = tokens[0].lower() if tokens else "summary"
    rest = tokens[1:]

    def _next_val(idx: int, flag: str) -> tuple[str | None, int]:
        if idx + 1 >= len(rest):
            ctx.renderer.error(f"参数 {flag} 缺少取值。")
            return None, idx + 1
        return rest[idx + 1], idx + 2

    if sub == "rsi":
        raw = build_rsi_report(ctx.store, since_days=14.0, cwd=ctx.root, prices=prices)
        report, _ = redact_audit_payload(raw, profile="standard", workspace=str(ctx.root))
        ctx.renderer.info(format_rsi_markdown(report))
        return CommandResult(ctx.session)

    if sub == "export":
        fmt = "html"
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--format":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                fmt = val.lower()
            else:
                idx += 1
        if fmt not in ("json", "md", "html", "bundle"):
            ctx.renderer.error(f"不支持的导出格式：{fmt}（可选 json / md / html / bundle）")
            return CommandResult(ctx.session)
        target = ctx.root.resolve() / default_audit_filename(ctx.session.id, fmt)  # type: ignore[arg-type]
        res = export_session_audit(ctx.store, ctx.session.id, fmt=fmt, out_path=target)  # type: ignore[arg-type]
        ctx.renderer.info(f"已导出会话审计报告（{fmt}）：{res['output']}")
        return CommandResult(ctx.session)

    if sub == "multi":
        since: str | None = None
        archetype: str | None = None
        model_filter: str | None = None
        by_model = False
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--since":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                since = val
            elif tok == "--archetype":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                archetype = val
            elif tok == "--model":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                model_filter = val
            elif tok == "--by-model":
                by_model = True
                idx += 1
            else:
                idx += 1
        try:
            since_days = (
                None if (since is None or since.lower() == "all") else parse_since_days(since)
            )
        except ValueError:
            ctx.renderer.error(f"无效的 --since 参数：{since}")
            return CommandResult(ctx.session)
        multi_doc = build_multi_session_audit(
            ctx.store,
            since_days=since_days,
            cwd=ctx.root,
            archetype=archetype,
            prices=prices,
        )
        ctx.renderer.info(format_multi_text(multi_doc, model=model_filter, by_model=by_model))
        return CommandResult(ctx.session)

    if sub == "compare":
        split_date: str | None = None
        from_commit: str | None = None
        to_commit: str | None = None
        from_version: str | None = None
        to_version: str | None = None
        model_filter = None
        archetype = None
        since = None
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--split-date":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                split_date = val
            elif tok == "--from-commit":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                from_commit = val
            elif tok == "--to-commit":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                to_commit = val
            elif tok == "--from-version":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                from_version = val
            elif tok == "--to-version":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                to_version = val
            elif tok == "--model":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                model_filter = val
            elif tok == "--archetype":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                archetype = val
            elif tok == "--since":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                since = val
            else:
                idx += 1
        if not any([split_date, from_commit, to_commit, from_version, to_version]):
            ctx.renderer.error(
                "请至少提供一种切片参数：--split-date YYYY-MM-DD、"
                "--from-commit/--to-commit 或 --from-version/--to-version。"
            )
            return CommandResult(ctx.session)
        if split_date is not None:
            try:
                datetime.strptime(split_date, "%Y-%m-%d")
            except ValueError:
                ctx.renderer.error(f"--split-date 格式须为 YYYY-MM-DD：{split_date}")
                return CommandResult(ctx.session)
        try:
            since_days = (
                None if (since is None or since.lower() == "all") else parse_since_days(since)
            )
            raw_cmp = build_cohort_comparison(
                ctx.store,
                split_date=split_date,
                from_commit=from_commit,
                to_commit=to_commit,
                from_version=from_version,
                to_version=to_version,
                since_days=since_days,
                cwd=ctx.root,
                model=model_filter,
                archetype=archetype,
                prices=prices,
            )
        except ValueError as exc:
            ctx.renderer.error(f"Cohort 对比失败：{exc}")
            return CommandResult(ctx.session)
        cleaned, _ = redact_audit_payload(raw_cmp, profile="standard", workspace=str(ctx.root))
        ctx.renderer.info(format_cohort_text(cleaned))
        return CommandResult(ctx.session)

    if sub == "review":
        approve = False
        show = False
        flag_note: str | None = None
        action_note: str | None = None
        linked_commit: str | None = None
        linked_eval_task: str | None = None
        tags: list[str] = []
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--approve":
                approve = True
                idx += 1
            elif tok == "--show":
                show = True
                idx += 1
            elif tok == "--flag":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                flag_note = val
            elif tok == "--actionable":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                action_note = val
            elif tok == "--tag":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                tags.append(val)
            elif tok == "--linked-commit":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                linked_commit = val
            elif tok == "--linked-eval-task":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                linked_eval_task = val
            else:
                idx += 1
        if show or (not approve and flag_note is None and action_note is None):
            rev = load_review(ctx.store, ctx.session.id)
            ctx.renderer.info(json.dumps(rev, ensure_ascii=False, indent=2))
            return CommandResult(ctx.session)
        rev_doc: dict[str, Any] | None = None
        if approve:
            rev_doc = append_review_entry(
                ctx.store,
                ctx.session.id,
                verdict="approved",
                tags=tags,
                linked_commit=linked_commit,
                linked_eval_task=linked_eval_task,
            )
        if flag_note is not None:
            rev_doc = append_review_entry(
                ctx.store,
                ctx.session.id,
                verdict="flagged",
                note=flag_note,
                tags=tags,
                linked_commit=linked_commit,
                linked_eval_task=linked_eval_task,
            )
        if action_note is not None:
            rev_doc = append_review_entry(
                ctx.store,
                ctx.session.id,
                verdict="actionable",
                note=action_note,
                tags=tags,
                linked_commit=linked_commit,
                linked_eval_task=linked_eval_task,
            )
        assert rev_doc is not None
        ctx.renderer.info(
            f"已记录审核结论：{ctx.session.id}（状态：{rev_doc['status']}，"
            f"共 {len(rev_doc['entries'])} 条记录）"
        )
        return CommandResult(ctx.session)

    if sub == "to-eval":
        eval_name = f"audit-{ctx.session.id[:12]}"
        turn_id: str | None = None
        check_command: str | None = None
        dry_run = False
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--name":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                eval_name = val
            elif tok == "--turn-id":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                turn_id = val
            elif tok == "--check-cmd":
                val, idx = _next_val(idx, tok)
                if val is None:
                    return CommandResult(ctx.session)
                check_command = val.strip() or None
            elif tok == "--dry-run":
                dry_run = True
                idx += 1
            else:
                idx += 1
        candidate_root = ctx.root / "evals" / "tasks"
        out_root = candidate_root if candidate_root.is_dir() else None
        try:
            res = generate_eval_skeleton(
                ctx.store,
                ctx.session.id,
                name=eval_name,
                turn_id=turn_id,
                out_root=out_root,
                dry_run=dry_run,
                check_command=check_command,
            )
        except (SessionError, ValueError, OSError) as exc:
            ctx.renderer.error(f"生成回归评测骨架失败：{exc}")
            return CommandResult(ctx.session)
        red = res.get("redaction") or {}
        mode_txt = "预审（未写盘）" if dry_run else "已生成"
        ctx.renderer.info(
            f"to-eval {mode_txt}：{res['task_dir']}（脱敏 {red.get('profile', 'strict')}，"
            f"命中 {red.get('hits', 0)} 处）"
        )
        return CommandResult(ctx.session)

    try:
        doc = build_session_audit(ctx.store, ctx.session.id, prices=prices)
    except SessionError as exc:
        ctx.renderer.error(f"读取会话审计失败：{exc}")
        return CommandResult(ctx.session)
    if sub == "security":
        sec = doc["security_audit"]
        lines = [
            "安全与合规审计摘要：",
            f"  权限变更：{len(sec['permission_changes'])} 次",
            f"  升权申请：{len(sec['escalations'])} 次",
            f"  审批记录：{len(sec['approvals'])} 次",
            f"  沙箱拒绝：{len(sec['sandbox_denials'])} 次",
            f"  Hook 拦截：{len(sec['hook_blocks'])} 次",
            f"  MCP 外部调用：{sec['mcp_external_calls']} 次",
            f"  工作区回滚：{len(sec['rewinds'])} 次",
        ]
        ctx.renderer.info("\n".join(lines))
        return CommandResult(ctx.session)
    ctx.renderer.info(format_audit_text(doc, full=(sub == "full")))
    return CommandResult(ctx.session)


async def _handle_resume(ctx: CommandContext, argument: str) -> CommandResult:
    recent = _recent_workspace_sessions(ctx)
    text = argument.strip()
    if not text:
        if not recent:
            ctx.renderer.info("本工作区没有其他可恢复的会话。")
            return CommandResult(ctx.session)
        lines = ["本工作区最近会话（/resume <序号|id> 恢复）："]
        for index, summary in enumerate(recent[:10], start=1):
            title = summary.title or "（未命名）"
            lines.append(
                f"  {index}. {summary.id} · {title} · {summary.message_count} 条消息"
                f" · {summary.updated_at}"
            )
        ctx.renderer.info("\n".join(lines))
        return CommandResult(ctx.session)
    target: SessionSummary | None = None
    if text.isdigit():
        index = int(text)
        if 1 <= index <= min(10, len(recent)):
            target = recent[index - 1]
    else:
        target = next((summary for summary in recent if summary.id == text), None)
    if target is None:
        ctx.renderer.warning(f"没有这个本工作区会话：{text}（/resume 查看列表）")
        return CommandResult(ctx.session)
    try:
        loaded = ctx.store.load(target.id)
    except (SessionError, OSError) as exc:
        ctx.renderer.error(f"恢复会话失败：{exc}")
        return CommandResult(ctx.session)
    ctx.renderer.info(
        f"已恢复会话：{loaded.id}（{loaded.title or '未命名'}，{len(loaded.messages)} 条消息）"
    )
    return CommandResult(loaded, True)


async def _handle_rename(ctx: CommandContext, argument: str) -> CommandResult:
    title = argument.strip()
    if not title:
        ctx.renderer.error("用法：/rename <新标题>")
        return CommandResult(ctx.session)
    try:
        changed = ctx.session.set_title(title)
    except (SessionError, ValueError) as exc:
        ctx.renderer.error(str(exc))
        return CommandResult(ctx.session)
    if changed:
        ctx.renderer.info(f"会话标题已更新：{ctx.session.title}")
    else:
        ctx.renderer.info(f"会话标题未变化：{ctx.session.title}")
    return CommandResult(ctx.session)


async def _handle_session_fork(ctx: CommandContext, argument: str) -> CommandResult:
    try:
        fork = fork_session(ctx.session, len(ctx.session.messages), cwd=ctx.root)
    except (SessionError, ValueError) as exc:
        ctx.renderer.error(f"分支失败：{exc}")
        return CommandResult(ctx.session)
    title = argument.strip()
    if title:
        try:
            fork.set_title(title)
        except (SessionError, ValueError) as exc:
            ctx.renderer.error(f"设置分支标题失败：{exc}")
    ctx.renderer.info(
        f"已从当前会话分支：{fork.id}（{fork.title or '未命名'}，{len(fork.messages)} 条消息）"
    )
    return CommandResult(fork, True)


async def _handle_hooks(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    hooks = features.load_hooks()
    if not hooks:
        ctx.renderer.info(f"没有配置钩子。配置文件：{features.hooks_path()}")
        return CommandResult(ctx.session)
    lines = [f"钩子（{features.hooks_path()}）："]
    for hook in hooks:
        state = "已启用" if hook.enabled else "已停用"
        label = features.HOOK_EVENT_LABELS.get(hook.event, hook.event)
        match = f" · 匹配：{hook.matcher}" if hook.matcher else ""
        lines.append(f"  {hook.name} [{state}] {label}{match} · 命令：{hook.command}")
    ctx.renderer.info("\n".join(lines))
    return CommandResult(ctx.session)


async def _handle_agents(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    experts = features.load_experts()
    if not experts:
        ctx.renderer.info("没有配置专家。")
        return CommandResult(ctx.session)
    lines = ["专家（branch_spawn 的 role 参数）："]
    for spec in experts.values():
        origin = "内置" if spec.builtin else "自定义"
        pinned = "，常驻" if spec.pinned else ""
        lines.append(f"  {spec.name}（{spec.title}）[{origin}{pinned}]：{spec.description}")
    ctx.renderer.info("\n".join(lines))
    return CommandResult(ctx.session)


async def _handle_skills(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    skills = features.discover_skills(ctx.root)
    if ctx.extensions is not None:
        skill_names = {skill.name for skill in skills}
        skills.extend(skill for skill in ctx.extensions.skills if skill.name not in skill_names)
    if not skills:
        ctx.renderer.info("没有发现 skill。")
        return CommandResult(ctx.session)
    enabled = sum(1 for skill in skills if skill.enabled)
    lines = [f"skill（共 {len(skills)} 个，已启用 {enabled} 个）："]
    for skill in skills:
        state = "已启用" if skill.enabled else "已停用"
        source = features.SKILL_SOURCE_LABELS.get(skill.source, skill.source)
        lines.append(f"  {skill.name} [{state}]（{source}）{skill.description}")
    ctx.renderer.info("\n".join(lines))
    return CommandResult(ctx.session)


async def _handle_doctor(ctx: CommandContext, argument: str) -> CommandResult:
    del argument
    settings = ctx.settings
    session = ctx.session
    lines = [f"xsgent 诊断（v{__version__}，Python {platform.python_version()}）："]
    config_file = config_path()
    lines.append(f"  配置文件：{config_file}（{'存在' if config_file.is_file() else '未找到'}）")
    provider_file = providers_path()
    lines.append(
        f"  模型来源文件：{provider_file}（{'存在' if provider_file.is_file() else '未找到'}）"
    )
    rows = provider_service.provider_rows(settings)
    enabled_count = sum(1 for row in rows if row["enabled"])
    lines.append(f"  模型来源：共 {len(rows)} 个，启用 {enabled_count} 个")
    model_name = session.model or settings.model
    route = resolve_model(settings, model_name)
    lines.append(
        f"  当前模型：{route.name} · 来源 {route.provider.id}"
        f" · {_provider_key_text(route.provider)} · {route.provider.base_url}"
    )
    lines.append(
        f"  权限：{session.permission.describe()} · 沙箱后端：{_sandbox_backend_text(ctx.provider)}"
    )
    git_ok, git_text = await _run_git(ctx.root, "--version")
    lines.append(f"  git：{git_text if git_ok else '不可用'}")
    extensions = ctx.extensions
    if extensions is not None and extensions.mcp is not None:
        statuses = extensions.mcp.statuses()
        failed = [status.name for status in statuses if status.error]
        summary = f"{len(statuses)} 个，失败 {len(failed)} 个"
        if failed:
            summary += f"（{'、'.join(failed)}）"
        lines.append(f"  MCP 服务器：{summary}")
    else:
        lines.append("  MCP 服务器：0 个")
    lines.append(f"  插件：{len(extensions.plugins) if extensions is not None else 0} 个")
    skill_list = features.discover_skills(ctx.root)
    lines.append(
        f"  skill：{len(skill_list)} 个（已启用 {sum(1 for s in skill_list if s.enabled)} 个）"
    )
    ctx.renderer.info("\n".join(lines))
    return CommandResult(session)


# ---------------------------------------------------------------------------
# 提示词命令
# ---------------------------------------------------------------------------


def _prompt_plan(argument: str, root: Path) -> str:
    goal = argument.strip()
    target = f"任务目标：{goal}" if goal else "基于当前对话里最新的需求进行规划"
    return (
        f"请进入只读规划模式（工作区：{root}），{target}。\n"
        "**严格规则**：本回合禁止修改任何文件，也不要提前开始实施；先用只读工具"
        "（grep / glob / outline / read_symbol / find_symbol / read_file）充分摸清受影响模块、"
        "关键接口与现有测试，再输出结构化执行方案：\n"
        f"{STRATEGY_GUIDE}\n"
        "1. **是否需要拆分**：权衡并行收益、专家需求、独立验证价值与协调成本，"
        "说明选择直接执行或委派的理由。需要拆分时按依赖关系安排有序波次"
        "（Wave 1 → Wave 2 …）。\n"
        "2. **子任务清单**（若拆分）：每项写清任务名、目标与验收标准、"
        '**互不重叠的 `write_scopes` 文件列表**、是否使用 `isolation="worktree"`、'
        "建议的 `role`/`model`/`reasoning_effort`（如简单单测/样式用 `low`/`medium`，"
        "核心设计用 `high`）以及独立验证命令。\n"
        "3. **整体验收**：列出测试、lint、类型检查命令。若委派，说明如何审阅并合入改动。\n"
        "4. 输出方案后等待用户确认。确认后按方案直接执行，或按依赖分批调用 "
        "`branch_spawn`，中途发现关键证据/证伪/阻塞立即 `signal_emit`，最后统一验证并汇总。"
    )


def _prompt_init(argument: str, root: Path) -> str:
    del argument
    target = root / "AGENTS.md"
    return (
        f"请探索当前项目（工作区：{root}），梳理项目用途、目录结构与入口点、"
        "构建/测试/lint/format 的准确命令以及编码约定。"
        f"如果工作区根目录已有 AGENTS.md 就在其基础上更新，否则在 {target} 新建一份"
        "简洁的 AGENTS.md。只写你在文件中确认过的事实，不要编造命令；写完后简要说明改了什么。"
    )


def _prompt_review(argument: str, root: Path) -> str:
    scope = argument.strip()
    if scope:
        return (
            f"请对工作区 {root} 的以下范围代码做审查：{scope}。"
            "重点检查正确性、边界条件、并发与资源管理、兼容性和测试覆盖，"
            "按严重程度列出问题、位置与修改建议；只审查，不要修改文件。"
        )
    return (
        f"请审查当前工作区 {root} 的未提交改动（git status / git diff）。"
        "重点检查正确性、边界条件、并发与资源管理、兼容性和测试覆盖，"
        "按严重程度列出问题、位置与修改建议；只审查，不要修改文件。"
    )


def _prompt_security_review(argument: str, root: Path) -> str:
    scope = argument.strip()
    target = f"指定范围：{scope}" if scope else "未提交改动（git status / git diff）"
    return (
        f"请对工作区 {root} 的{target}做安全审查："
        "重点检查注入、命令执行、路径穿越、权限与沙箱绕过、密钥或敏感信息泄露、"
        "不可信输入处理与依赖风险，按严重程度列出问题、位置、触发方式与修复建议；"
        "只审查，不要修改文件。"
    )


# ---------------------------------------------------------------------------
# 补全函数
# ---------------------------------------------------------------------------


def _complete_permission(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if not args:
        # 有配置上下文且未启用 auto_review 时隐藏实验性 auto 候选；ctx 缺省时列出全部
        auto_enabled = ctx.settings is None or ctx.settings.auto_review.enabled
        names = [name for name in PRESETS if name != "auto" or auto_enabled]
        return _filter(
            [*names, "forget", "strict-on", "strict-off", "network-allow", "network-deny"], prefix
        )
    if args[0] == "forget" and len(args) == 1:
        rules = ctx.session.approval_rules if ctx.session is not None else []
        return _filter(["all", *(str(i) for i in range(1, len(rules) + 1))], prefix)
    return []


def _complete_name(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    del ctx
    if args:
        return []
    return _filter(["user", "agent"], prefix)


def _complete_session(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    del ctx
    if not args:
        return _filter(["rename", "archive", "unarchive"], prefix)
    return []


def _complete_goal(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    del ctx
    if args:
        return []
    return _filter(_GOAL_ARGUMENT_COMPLETIONS, prefix)


def _complete_mcp(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if not args:
        return _filter(["restart"], prefix)
    if args[0] == "restart" and len(args) == 1:
        names: list[str] = []
        if ctx.extensions is not None and ctx.extensions.mcp is not None:
            names = [status.name for status in ctx.extensions.mcp.statuses()]
        elif ctx.settings is not None:
            names = [server.name for server in ctx.settings.mcp_servers]
        return _filter(names, prefix)
    return []


def _complete_jobs(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if not args:
        return _filter(["kill"], prefix)
    if args[0] == "kill" and len(args) == 1:
        return _filter(list(JOBS.jobs), prefix)
    return []


def _format_branch_overview(ctx: CommandContext) -> str:
    """渲染当前会话分支树、活跃信号与路由日志摘要（供 /branch 与 /swarm board 共用）。"""
    session = ctx.session
    engine = session.branch_engine or session.swarm
    lines: list[str] = []
    if engine is not None and hasattr(engine, "graph") and hasattr(engine, "ledger"):
        from xsgent.agent.branch import render_graph_ascii

        events = engine.graph.events_since(0)
        lines.append("分支树（认知 Git DAG）：")
        lines.append(render_graph_ascii(events))
        facts = engine.ledger.list_facts()
        if facts:
            lines.append(f"\n事实账本（{len(facts)} 条去重事实）：")
            lines.append(engine.ledger.render_summary(1500))
        sigs = engine.ledger.signals_since(0)
        if sigs:
            lines.append(f"\n最近信号（共 {len(sigs)} 条）：")
            for sig in sigs[-5:]:
                lines.append(f"  - [{sig.id}] @{sig.source_branch} {sig.kind}: {sig.summary[:100]}")
        decided = [ev for ev in events if ev.get("type") in ("router/decided", "router/failed")]
        if decided:
            lines.append(f"\n最近路由日志（共 {len(decided)} 条）：")
            for ev in decided[-5:]:
                detail = str(ev.get("reason") or ev.get("error") or "")[:80]
                lines.append(
                    f"  - {ev.get('router_id', '-')} {ev.get('type')} "
                    f"mode={ev.get('mode')} reason={detail}"
                )
        return "\n".join(lines)

    # 离线回退读取 <session_dir>/branches/graph.jsonl
    sessions_dir = ctx.store.directory if ctx.store is not None else None
    from xsgent.agent.branch import load_branch_graph_offline, load_branch_signals_offline

    graph_data = load_branch_graph_offline(session_id=session.id, sessions_dir=sessions_dir)
    sig_data = load_branch_signals_offline(session_id=session.id, sessions_dir=sessions_dir)
    if graph_data["event_count"] == 0 and not session.subagents:
        return (
            "当前会话暂无分支记录。可用 /swarm [-n 人数] [--budget TOKENS] "
            "[--context clean|summary|fork] <目标> 启动多分支协同。"
        )
    lines.append("分支树（认知 Git DAG）：")
    lines.append(str(graph_data["ascii"]))
    if sig_data["facts"]:
        lines.append(f"\n事实账本（{len(sig_data['facts'])} 条去重事实）：")
        for f in sig_data["facts"][-10:]:
            lines.append(f"  - [{f['key']}] (r{f['revision']}) {str(f['value'])[:100]}")
    if sig_data["signals"]:
        lines.append(f"\n最近信号（共 {len(sig_data['signals'])} 条）：")
        for s in sig_data["signals"][-5:]:
            summary_snip = str(s["summary"])[:100]
            lines.append(f"  - [{s['id']}] @{s['source_branch']} {s['kind']}: {summary_snip}")
    if graph_data["router_decisions"]:
        lines.append(f"\n最近路由日志（共 {len(graph_data['router_decisions'])} 条）：")
        for ev in graph_data["router_decisions"][-5:]:
            lines.append(
                f"  - {ev.get('router_id', '-')} mode={ev.get('mode')} "
                f"reason={str(ev.get('reason') or '')[:80]}"
            )
    return "\n".join(lines)


async def _handle_branch(ctx: CommandContext, argument: str) -> CommandResult:
    arg = argument.strip()
    low = arg.lower()
    if not arg or low in ("status", "list", "tree", "graph", "signals", "board"):
        ctx.renderer.info(_format_branch_overview(ctx))
        return CommandResult(ctx.session)
    if low == "fork":
        return await _handle_session_fork(ctx, "")
    if low.startswith("fork "):
        return await _handle_session_fork(ctx, arg[5:].strip())
    return await _handle_session_fork(ctx, arg)


def _complete_swarm(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    del ctx
    if args == ["model"]:
        return _filter(["reset"], prefix)
    if args and args[-1] == "--context":
        return _filter(["clean", "summary", "fork"], prefix)
    if not args:
        return _filter(["board", "model", "-n", "--budget", "--context"], prefix)
    return _filter(["-n", "--budget", "--context"], prefix)


def _complete_remote(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    del ctx
    if args:
        return []
    return _filter(_REMOTE_SUBCOMMANDS, prefix)


def _complete_ssh(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    del ctx
    if args:
        return []
    from xsgent.terminal import ssh_config_hosts

    return _filter(["local", *ssh_config_hosts()], prefix)


def _complete_effort(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if args:
        return []
    if ctx.settings is not None:
        model_name = (
            ctx.session.model
            if ctx.session is not None and ctx.session.model
            else ctx.settings.model
        )
        supported = model_catalog.model_reasoning_efforts(ctx.settings, model_name)
    else:
        supported = REASONING_EFFORTS
    return _filter(["default", "auto", *supported], prefix)


def _complete_providers(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if not args:
        return _filter(["test"], prefix)
    if args[0] == "test" and len(args) == 1:
        if ctx.settings is None:
            return []
        ids = [str(row["id"]) for row in provider_service.provider_rows(ctx.settings)]
        return _filter(ids, prefix)
    return []


def _complete_model(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if args:
        return []
    models = ["default"]
    if ctx.settings is not None:
        from xsgent.model_catalog import model_choices

        models.extend(model for model in model_choices(ctx.settings) if model != "default")
    return _filter(models, prefix)


def _complete_download(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if args or ctx.root is None:
        return []
    root = ctx.root
    messages = ctx.session.messages if ctx.session is not None else []
    mentioned = [
        str(item["path"])
        for item in downloads.mentioned(root, messages)
        if isinstance(item, dict) and "path" in item
    ]
    workspace = _workspace_paths(root, prefix)
    return _filter([*mentioned, *workspace], prefix)


def _complete_theme(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if args:
        return []
    return _filter(list(ctx.themes), prefix)


def _complete_resume(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if args:
        return []
    recent = _recent_sessions_complete(ctx)
    return _filter([str(i) for i in range(1, min(10, len(recent)) + 1)], prefix)


def _complete_prompt(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    del ctx
    if args:
        return []
    return _filter(["reload"], prefix)


def _complete_rewind(ctx: CompletionContext, args: list[str], prefix: str) -> list[str]:
    if args or ctx.session is None:
        return []
    candidates = [f"#{item['index']}" for item in ctx.session.checkpoints if "index" in item]
    return _filter(candidates, prefix)


# ---------------------------------------------------------------------------
# 命令目录
# ---------------------------------------------------------------------------


def _spec(
    name: str,
    summary: str,
    usage: str = "",
    *,
    handler: CommandHandler | None = None,
    prompt: PromptBuilder | None = None,
    aliases: tuple[str, ...] = (),
    complete: CompleteFn | None = None,
) -> CommandSpec:
    return CommandSpec(
        name=name,
        summary=summary,
        usage=usage,
        handler=handler,
        prompt=prompt,
        aliases=aliases,
        complete=complete,
    )


async def _handle_schedule(ctx: CommandContext, argument: str) -> CommandResult:
    from xsgent.app import scheduler as sched

    parts = argument.strip().split(maxsplit=1)
    action = parts[0].lower() if parts else "list"
    target = parts[1].strip() if len(parts) > 1 else ""
    if action in ("list", ""):
        tasks = sched.load_schedules()
        if not tasks:
            ctx.renderer.info(
                "当前没有定时任务。可直接让助手创建、运行 `xsgent schedule add`，"
                "或在 Web 左侧栏「定时任务」框里点击 + 创建。"
            )
            return CommandResult(ctx.session)
        ctx.renderer.info(sched.format_schedule_list(tasks))
        return CommandResult(ctx.session)
    if action in ("on", "enable", "off", "disable") and target:
        enabled = action in ("on", "enable")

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
            ctx.renderer.error(str(exc))
            return CommandResult(ctx.session)
        ctx.renderer.info(f"已{'启用' if enabled else '停用'}定时任务：{updated.name}")
        return CommandResult(ctx.session)
    if action in ("rm", "del", "delete") and target:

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
            ctx.renderer.error(str(exc))
            return CommandResult(ctx.session)
        ctx.renderer.info(f"已删除定时任务：{removed.name} ({removed.id})")
        return CommandResult(ctx.session)
    ctx.renderer.info(
        "用法：/schedule [list | enable <id> | disable <id> | delete <id>]\n"
        "新建与编辑可直接让助手调用 schedule 工具、使用 CLI `xsgent schedule add`，"
        "或在 Web 左侧栏「定时任务」中进行。"
    )
    return CommandResult(ctx.session)


_SPECS: tuple[CommandSpec, ...] = (
    # 行模式旧命令（handler 由主线或其他模块通过 bind 挂载）
    _spec("/tools", "列出可用工具及当前权限下的策略"),
    _spec(
        "/permission",
        "查看或切换沙箱与审批预设",
        "[预设|strict-on|strict-off|network-allow|network-deny|forget <序号|all>]",
        aliases=("/permissions",),
        complete=_complete_permission,
    ),
    _spec(
        "/name",
        "查看或修改显示名称（保存为全局默认）",
        "[user|agent <名称>]",
        complete=_complete_name,
    ),
    _spec(
        "/model",
        "查看或切换当前会话模型",
        "[序号|名称|default]",
        complete=_complete_model,
    ),
    _spec(
        "/session",
        "查看当前会话、修改标题或归档",
        "[rename <标题>|archive|unarchive]",
        complete=_complete_session,
    ),
    _spec("/compact", "把较早对话历史压缩成交接摘要", "[关注点]"),
    _spec(
        "/goal",
        "设置或管理长任务自动推进目标",
        "[条件|pause|resume|clear|budget <N>]",
        complete=_complete_goal,
    ),
    _spec(
        "/mcp",
        "查看 MCP 服务器状态与工具，或重新连接",
        "[restart [名字]]",
        complete=_complete_mcp,
    ),
    _spec(
        "/plugins",
        "查看插件状态与贡献，或 reload 热重载扩展快照",
        "[reload]",
        aliases=("/plugin",),
        complete=lambda _ctx, args, prefix: [] if args else _filter(["reload"], prefix),
    ),
    _spec(
        "/clear",
        "开启新会话（继承权限、名称与模型）",
        aliases=("/new", "/reset"),
    ),
    _spec("/exit", "退出 xSgent", aliases=("/quit",)),
    _spec("/help", "输出完整命令说明"),
    _spec(
        "/prompt",
        "查看当前会话的系统提示词，或 reload 清空冻结快照",
        "[reload]",
        complete=_complete_prompt,
    ),
    _spec(
        "/stats",
        "效率统计：实时上下文与阈值告警 + 审计增量摘要（multi 看近 7 天总览）",
        "[multi]",
        aliases=("/usage", "/cost"),
        complete=lambda _ctx, args, prefix: [] if args else _filter(["multi"], prefix),
    ),
    _spec("/checkpoints", "列出本会话的 git 检查点"),
    _spec(
        "/rewind",
        "把工作区文件恢复到某个回合开始前",
        "<#序号>",
        complete=_complete_rewind,
    ),
    _spec("/history", "本会话期间的 git 提交与工作区变化"),
    _spec(
        "/branch",
        "查看分支树/信号/路由日志；带标题或 fork [标题] 时从当前会话分出新会话",
        "[status|signals|graph|fork [标题]|标题]",
        handler=_handle_branch,
    ),
    _spec(
        "/swarm",
        "多分支协同快捷预设（默认 context=fork）",
        "[-n 人数] [--budget TOKENS] [--context clean|summary|fork] <目标>"
        "|board|model [模型名|reset]",
        complete=_complete_swarm,
    ),
    _spec(
        "/jobs",
        "后台命令列表，可结束",
        "[kill <job-id>]",
        aliases=("/tasks", "/bashes"),
        complete=_complete_jobs,
    ),
    _spec(
        "/remote",
        "连接或管理远程工作区",
        "[账号@IP[:目录]|cd <目录>|status|off]",
        complete=_complete_remote,
    ),
    _spec(
        "/ssh",
        "在终端面板里打开 SSH（TUI / Web）",
        "[账号@主机|local]",
        complete=_complete_ssh,
    ),
    _spec(
        "/download",
        "把工作区文件下载到本机",
        "[序号|路径]",
        complete=_complete_download,
    ),
    _spec(
        "/effort",
        "查看或设置本会话的思考强度",
        "[档位|auto|default]",
        handler=_handle_effort,
        complete=_complete_effort,
    ),
    _spec(
        "/providers",
        "查看模型来源，或测试连通性",
        "[test [id]]",
        handler=_handle_providers,
        complete=_complete_providers,
    ),
    # 设计 0009 §8 新命令
    _spec(
        "/status",
        "查看版本、会话、工作区、模型、权限与扩展状态",
        handler=_handle_status,
    ),
    _spec(
        "/config",
        "查看生效配置摘要；TUI / Web 打开设置页",
        handler=_handle_config,
        aliases=("/settings",),
    ),
    _spec(
        "/theme",
        "切换 TUI / Web 配色主题",
        "[名字]",
        handler=_handle_theme,
        complete=_complete_theme,
    ),
    _spec(
        "/context",
        "估算系统提示词、工具定义与历史占用的 Token",
        handler=_handle_context,
    ),
    _spec(
        "/memory",
        "列出生效的 AGENTS.md 与人设文件",
        handler=_handle_memory,
    ),
    _spec(
        "/doctor",
        "诊断环境、配置、模型来源与扩展状态",
        handler=_handle_doctor,
    ),
    _spec(
        "/export",
        "导出会话（默认 Markdown，支持 --format json|html|bundle 审计包）",
        "[文件名] [--format md|json|html|bundle]",
        handler=_handle_export,
    ),
    _spec(
        "/audit",
        "查看会话日志审计、安全摘要、跨会话统计、版本对比、审核留痕、转回归用例或导出报表",
        "[summary|full|security|rsi|export|multi|compare|review|to-eval] [选项]",
        handler=_handle_audit,
        complete=_complete_audit,
    ),
    _spec(
        "/copy",
        "复制最近第 N 条助手回答（OSC 52）",
        "[N]",
        handler=_handle_copy,
    ),
    _spec(
        "/resume",
        "恢复本工作区的其他会话",
        "[序号|id]",
        handler=_handle_resume,
        complete=_complete_resume,
    ),
    _spec(
        "/rename",
        "修改当前会话标题",
        "<标题>",
        handler=_handle_rename,
    ),
    _spec(
        "/plan",
        "只读调研并拆解任务方案（确认后可并行派子代理执行并汇总）",
        "[任务目标]",
        prompt=_prompt_plan,
    ),
    _spec(
        "/init",
        "生成或更新 AGENTS.md",
        prompt=_prompt_init,
    ),
    _spec(
        "/review",
        "审查未提交改动或指定范围",
        "[范围]",
        prompt=_prompt_review,
        aliases=("/code-review",),
    ),
    _spec(
        "/security-review",
        "对改动或指定范围做安全审查",
        "[范围]",
        prompt=_prompt_security_review,
    ),
    _spec(
        "/diff",
        "查看工作区 git 状态与改动统计",
        handler=_handle_diff,
    ),
    _spec(
        "/freeze",
        "暂停当前会话进程（冻结回合循环与运行中子进程）",
        "[暂停原因]",
        handler=_handle_freeze,
    ),
    _spec(
        "/unfreeze",
        "恢复已暂停的当前会话进程",
        handler=_handle_unfreeze,
    ),
    _spec(
        "/diagnose",
        "运行项目静态检查与类型诊断（execution-result-v2）",
        "[--all] [--brief|--full] [--adapter <名>] [路径...]",
        handler=_handle_diagnose,
    ),
    _spec(
        "/verify",
        "运行项目验证闭环（lint / 类型 / 测试，execution-result-v2）",
        "[--brief|--full] [--check <名>] [目标...]",
        handler=_handle_verify,
    ),
    _spec(
        "/hooks",
        "列出配置的钩子",
        handler=_handle_hooks,
    ),
    _spec(
        "/agents",
        "列出内置与自定义专家",
        handler=_handle_agents,
    ),
    _spec(
        "/skills",
        "列出发现的 skill 及启用状态",
        handler=_handle_skills,
    ),
    _spec(
        "/schedule",
        "查看或管理定时任务（cron / 间隔 / 单次）",
        "[list|enable|disable|delete]",
        handler=_handle_schedule,
        aliases=("/cron",),
    ),
)

COMMANDS: dict[str, CommandSpec] = {spec.name: spec for spec in _SPECS}

_ALIASES: dict[str, str] = {
    alias: spec.name for spec in COMMANDS.values() for alias in spec.aliases
}


# ---------------------------------------------------------------------------
# 公共接口
# ---------------------------------------------------------------------------


def resolve(name: str, extra_commands: ExtraCommands | None = None) -> str:
    """别名→正式名；内置命令优先，其次插件命令；未知或已是正式名时原样返回。"""
    cleaned = name.strip()
    canonical = _ALIASES.get(cleaned)
    if canonical is not None:
        return canonical
    if cleaned in COMMANDS:
        return cleaned
    if extra_commands:
        by_name, aliases = _extra_maps(extra_commands)
        found = _resolve_extra(cleaned, by_name, aliases)
        if found is not None:
            return found
    return name


def bind(name: str, handler: CommandHandler) -> None:
    """把 handler 装进命令表（支持传别名），供后续模块挂载实现。"""
    canonical = resolve(name)
    spec = COMMANDS.get(canonical)
    if spec is None:
        raise KeyError(f"未知命令：{name}")
    COMMANDS[canonical] = replace(spec, handler=handler)


async def dispatch(
    line: str, ctx: CommandContext, extra_commands: ExtraCommands | None = None
) -> CommandResult | None:
    """解析并执行斜杠命令；内置命令优先，其次插件 handler 命令。

    未知命令或未挂载 handler 时返回 None 交回旧流程。
    """
    text = line.strip()
    name, _, argument = text.partition(" ")
    builtin = _resolve_builtin(name)
    spec = COMMANDS.get(builtin)
    if spec is not None:
        if spec.handler is None:
            return None
        return await spec.handler(ctx, argument.strip())
    by_name, aliases = _extra_maps(
        extra_commands,
        context_extra=ctx.extra_commands,
        extensions=ctx.extensions,
    )
    plugin_canonical = _resolve_extra(name, by_name, aliases)
    if plugin_canonical is None:
        return None
    plugin_spec = by_name[plugin_canonical]
    if plugin_spec.handler is None:
        return None
    try:
        result = plugin_spec.handler(argument.strip(), ctx.root)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:  # 插件处理器 bug 不应拖垮主循环
        ctx.renderer.error(f"插件命令 {plugin_spec.name} 执行失败：{type(exc).__name__}：{exc}")
        return CommandResult(ctx.session)
    if result is not None and str(result).strip():
        ctx.renderer.info(str(result))
    return CommandResult(ctx.session)


def prompt_for(
    name: str,
    argument: str,
    root: Path,
    extra_commands: ExtraCommands | None = None,
) -> str | None:
    """提示词命令的展开结果；内置命令优先，其次插件 prompt_template 命令。"""
    builtin = _resolve_builtin(name)
    spec = COMMANDS.get(builtin)
    if spec is not None:
        if spec.prompt is None:
            return None
        return spec.prompt(argument, root)
    if not extra_commands:
        return None
    by_name, aliases = _extra_maps(extra_commands)
    canonical = _resolve_extra(name, by_name, aliases)
    if canonical is None:
        return None
    plugin_spec = by_name[canonical]
    template = plugin_spec.prompt_template
    if template is None:
        return None
    return template.replace("{args}", argument.strip()).replace("{root}", str(root))


def names(extra_commands: ExtraCommands | None = None) -> tuple[str, ...]:
    """全部正式命令名（不含别名，含旧命令与未冲突的插件命令）。"""
    result = list(COMMANDS)
    by_name, _ = _extra_maps(extra_commands)
    result.extend(name for name in by_name if name not in COMMANDS)
    return tuple(result)


def describe(extra_commands: ExtraCommands | None = None) -> dict[str, tuple[str, str]]:
    """正式命令名 → (summary, usage)。"""
    described = {name: (spec.summary, spec.usage) for name, spec in COMMANDS.items()}
    by_name, _ = _extra_maps(extra_commands)
    for name, spec in by_name.items():
        if name not in described:
            described[name] = (spec.summary, spec.usage)
    return described


def slash_skills(
    root: Path | None, extensions: ExtensionRuntime | None
) -> dict[str, features.Skill]:
    """补全和执行共用的 skill。文件式定义即使停用也保留名称，防止插件接管。"""
    local = features.discover_skills(root) if root is not None else []
    found = {skill.name: skill for skill in local}
    if extensions is not None:
        for skill in extensions.skills:
            if skill.enabled:
                found.setdefault(skill.name, skill)
    return {f"/{name}": skill for name, skill in found.items() if skill.enabled}


def command_matches(
    prefix: str, ctx: CompletionContext, extra_commands: ExtraCommands | None = None
) -> dict[str, tuple[str, str]]:
    """首词候选按显示顺序映射到 (说明, 用法)，正式命令优先，别名按需显示。"""
    plugins, plugin_aliases = _extra_maps(
        extra_commands, context_extra=ctx.extra_commands, extensions=ctx.extensions
    )
    formal = describe(plugins)
    aliases = {**_ALIASES, **plugin_aliases}
    matches = {name: info for name, info in formal.items() if name.startswith(prefix)}
    show_aliases = not matches
    skills = slash_skills(ctx.root, ctx.extensions)
    for name in [*(f"/{item}" for item in ctx.skills), *skills]:
        if name.startswith(prefix) and name not in aliases and name not in matches:
            matches[name] = (skills[name].description if name in skills else "", "")
    if show_aliases:
        for alias, target in aliases.items():
            if alias.startswith(prefix):
                matches[alias] = formal[target]
    return matches


def candidates(
    line: str,
    ctx: CompletionContext | None = None,
    extra_commands: ExtraCommands | None = None,
) -> list[str]:
    """按当前输入行给出补全候选（与 cli 兼容的 readline / 前端浮层协议）。"""
    if not line.startswith("/"):
        return []
    context = ctx if ctx is not None else CompletionContext()
    if " " not in line:
        return list(command_matches(line, context, extra_commands))
    by_name, extra_aliases = _extra_maps(
        extra_commands, context_extra=context.extra_commands, extensions=context.extensions
    )

    command, _, rest = line.partition(" ")
    arguments = rest.split()
    if line.endswith(" "):
        prefix = ""
    else:
        prefix = arguments[-1] if arguments else ""
        arguments = arguments[:-1]
    builtin = _resolve_builtin(command)
    spec = COMMANDS.get(builtin)
    if spec is not None:
        if spec.complete is None:
            return []
        return spec.complete(context, arguments, prefix)
    plugin_canonical = _resolve_extra(command, by_name, extra_aliases)
    if plugin_canonical is None:
        return []
    return []
