"""命令行入口：子命令 chat / run / resume / sessions，以及流式输出与工具循环。"""

from __future__ import annotations

import asyncio  # asyncio.run：创建事件循环并运行异步函数
import contextlib  # nullcontext：标题生成复用主连接时的上下文管理
import functools  # --remote 包装子命令
import json  # run --output-format json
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

from xsgent import (
    __version__,  # 启动横幅显示的版本号
    persona,  # /name 保存全局名称
)
from xsgent.agent.approval import (  # 审批服务与终端应答者
    ApprovalResponder,
    ApprovalService,
    terminal_responder,
)
from xsgent.agent.compaction import CompactionError, compact_session  # 手动压缩上下文
from xsgent.agent.cost import calculate_cost, cost_to_dict  # Token 费用折算
from xsgent.agent.goal import (  # 长任务目标状态与续跑消息
    TERMINAL_GOAL_STATUSES,
    GoalStatus,
    continuation_message,
)
from xsgent.agent.loop import (  # Agent 主循环、循环错误与系统提示词
    Agent,
    AgentError,
    compose_system_prompt,
)
from xsgent.agent.permissions import (  # 权限状态、预设与单次调用的处理决定
    PRESETS,
    PermissionDecision,
    PermissionState,
    SandboxMode,
    confines_to_workspace,
    decide_permission,
)
from xsgent.agent.sandbox_linux import (  # 沙箱后端探测与展示
    SandboxBackend,
    SandboxProvider,
    select_sandbox_provider,
)
from xsgent.agent.session import Session, SessionError, SessionStore  # 会话与持久化
from xsgent.agent.subagent import delegation_schemas
from xsgent.agent.title import ensure_session_title  # 首次对话后生成会话标题
from xsgent.agent.tools import ToolRegistry  # 工具注册表
from xsgent.app import commands, downloads, zmodem
from xsgent.app import providers as provider_service
from xsgent.app.zmodem import TransferResult
from xsgent.config import (  # 配置加载与模型名校验
    DEFAULT_PROVIDER_ID,
    ConfigError,
    Settings,
    all_providers,
    find_model_price,
    load_settings,
    model_display,
    model_label,
    normalize_model_name,
    resolve_aux_model,
    resolve_model,
    xsgent_home,
)
from xsgent.extensions.mcp_client import McpManager, McpServerState  # MCP 连接状态
from xsgent.extensions.runtime import ExtensionRuntime, preview_registry  # 插件与 MCP 扩展运行时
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
from xsgent.status import StatusPhase  # 任务活动阶段

if TYPE_CHECKING:
    from xsgent.agent.instruction_cleaning import InstructionCleaning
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
    output_schema: dict[str, Any] | None = None,
    read_only_turn: bool = False,
) -> str | None:
    """运行一个回合前先占住会话（跨进程租约），并同步别处（TUI / Web / 命令行）写入的改动。

    会话正被别的进程占用时抛 SessionBusyError，不在两处同时跑回合。
    """
    lease = session.store.acquire_lease(session) if session.store is not None else None
    try:
        change = session.sync_external()
        if change is not None:
            printer.info(f"⚠ 此会话在别处有更新，已同步后再继续：{change.describe()}")
        extra_kwargs: dict[str, Any] = _swarm_kwargs(swarm_workers)
        if read_only_turn:
            extra_kwargs["read_only_turn"] = True
        return await _run_agent_turn_unlocked(
            settings,
            question,
            registry,
            session,
            printer,
            attachments=attachments,
            responders=responders,
            extensions=extensions,
            take_interjections=take_interjections,
            output_schema=output_schema,
            **extra_kwargs,
        )
    finally:
        if lease is not None:
            lease.release()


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
    output_schema: dict[str, Any] | None = None,
    read_only_turn: bool = False,
) -> str | None:
    """运行一次用户提问（一个 Agent 回合），共用传入的会话；返回模型的最终回答。

    responders 为 None 时沿用终端逻辑（真 TTY 才挂 y/n 应答者）；
    传入序列时只用这些应答者（TUI 传自己的弹窗应答者）。
    extensions 不为 None 时先确保 MCP 服务器已连接，把它们的工具加入本回合的注册表，
    并把插件/服务器的使用说明追加到系统提示词。
    """
    extension_notes: list[str] = []
    mcp_notes: dict[str, str] = {}
    if settings.web_search is not None and registry.get("web_search") is None:
        from xsgent.agent.web_search import register_web_search_tool

        register_web_search_tool(registry, settings.web_search)
    if extensions is not None:
        prepared = await extensions.prepare_turn(registry, printer.notice)
        if hasattr(extensions, "plugin_prompt_notes") and hasattr(extensions, "mcp_prompt_notes"):
            extension_notes = extensions.plugin_prompt_notes()
            mcp_notes = extensions.mcp_prompt_notes()
        else:
            extension_notes = prepared
    # skill / 钩子 / 专家：每回合按文件重新装配，设置界面改完下一回合生效
    from xsgent.extensions.features import load_features

    features = load_features(registry.root)
    if extensions is not None and hasattr(extensions, "mcp_catalog"):
        features.agent.mcp_catalog = extensions.mcp_catalog()
    for tool in features.tools:
        if registry.get(tool.name) is None:
            registry.register(tool)
    extension_notes = [*extension_notes, *features.notes]
    # 上下文预算与思考强度校验：依赖模型目录缓存
    from xsgent import model_catalog
    from xsgent.config import DEFAULT_COMPACT_KEEP_TOKENS

    # 会话显式指定了模型就用会话模型，否则用全局默认配置
    model = session.model or settings.model
    requested_effort = effective_effort(settings, session)
    effort, effort_notice = model_catalog.resolve_effective_effort(
        settings, model, requested_effort
    )
    if effort_notice is not None:
        printer.notice(effort_notice)
    turn_settings = settings
    if (model, effort) != (settings.model, settings.reasoning_effort):
        turn_settings = settings.model_copy(update={"model": model, "reasoning_effort": effort})
    llm = LLM(turn_settings)  # 真正的模型客户端（每回合新建：见 0004 决策记录）
    # 上下文预算：显式配置 > 模型目录上报窗口 > 默认兜底；压缩保留量未显式配置时按比例计算
    effective_max_context, _ = model_catalog.effective_context_budget(settings, model)
    explicit_keep = (
        settings.compact_keep_tokens
        if (
            settings.compact_keep_tokens_explicit
            or settings.compact_keep_tokens != DEFAULT_COMPACT_KEEP_TOKENS
        )
        else None
    )
    compact_model = resolve_aux_model(settings, "compaction", fallback=model)
    compact_effort = model_catalog.compaction_reasoning_effort(settings, compact_model, effort)
    compact_llm: LLM | None = None
    if (compact_model, compact_effort) != (model, effort):
        compact_llm = LLM(
            turn_settings.model_copy(
                update={"model": compact_model, "reasoning_effort": compact_effort}
            )
        )
    # 配了 judge 模型且与当前有效模型不同时，评估器单独用一个模型客户端；否则复用主客户端
    judge_model = resolve_aux_model(settings, "judge", fallback=model)
    judge_llm: LLM | None = None
    if judge_model != model:
        judge_llm = LLM(turn_settings.model_copy(update={"model": judge_model}))
    # 过长项目指令的清洗：模型未单独配置时跟随本回合有效模型
    cleaning = _instruction_cleaning(settings, model)
    cleaning_llm: LLM | None = None
    if cleaning is not None and cleaning.model != model:
        cleaning_llm = LLM(turn_settings.model_copy(update={"model": cleaning.model}))
    printer.set_context(
        model=model_with_effort(model, effort), permission=session.permission.describe()
    )
    approval_responders: list[ApprovalResponder] = []
    if responders is None:
        if _stdin_is_interactive():
            approval_responders.append(terminal_responder())
    else:
        approval_responders.extend(responders)
    approval = ApprovalService(session, responders=approval_responders)
    reasoning = _ReasoningFolder(printer)
    effective_registry = (
        registry.fork(include=lambda tool: tool.read_only) if read_only_turn else registry
    )
    agent = Agent(
        llm=llm,
        compact_llm=compact_llm,  # 上下文压缩用客户端（模型支持 low 思考时自动降级提速）
        context_budget_for=lambda child_model: model_catalog.effective_context_budget(
            settings, child_model
        )[0],
        judge_llm=judge_llm,  # /goal 评估器客户端（None 时用 llm）
        instruction_cleaning=cleaning,  # 过长 AGENTS.md 先清洗再注入（None 关闭）
        cleaning_llm=cleaning_llm,  # 清洗用客户端（None 时用 llm）
        supports_vision=model_catalog.model_supports_vision(settings, model),
        registry=effective_registry,
        approval_service=approval,  # 写文件/执行命令时按会话策略询问
        max_context_tokens=effective_max_context,  # 上下文预算（自动跟随模型目录窗口）
        compact_keep_tokens=explicit_keep,  # None 时按上下文预算比例自动留足最近原文
        goal_max_rounds=settings.goal_max_rounds,  # 单个目标最多自动推进轮数
        max_turns=settings.max_turns,  # 单个回合内最多请求模型多少次
        subagent_max_turns=settings.subagent_max_turns,  # 子代理单回合上限
        max_subagent_depth=0 if read_only_turn else settings.max_subagent_depth,
        max_active_subagents=settings.max_active_subagents,  # 同时活跃子代理上限
        subagent_timeout_seconds=settings.subagent_timeout_seconds,  # 子代理超时（秒）
        subagent_model=settings.subagent_model,  # 子代理默认模型（None 继承父会话）
        subagent_reasoning_effort=settings.subagent_reasoning_effort,  # 子代理默认思考强度
        subagent_inherit_mcp=settings.subagent_inherit_mcp,  # 子代理默认不传 MCP
        max_parallel_tools=settings.max_parallel_tools,  # 并发只读工具上限（信号量）
        defer_builtin_tools=settings.defer_builtin_tools,  # 按需延迟暴露低频内置工具
        output_schema=output_schema,  # 最终回答的 JSON Schema（run --output-schema）
        structured_max_attempts=settings.structured_max_attempts,  # 结构化输出最多尝试次数
        model=model,  # 当前有效模型（子代理默认继承）
        reasoning_effort=effort,  # 当前有效思考强度（子代理可继承或单独指定）
        extra_prompt_notes=extension_notes,  # 插件/skill 说明
        mcp_prompt_notes=mcp_notes,  # MCP 服务器说明（按服务器隔离，子代理默认不继承）
        take_interjections=take_interjections,  # 回合中用户插话（TUI）
        checkpoints=False if read_only_turn else settings.checkpoints,  # 回合前 git 检查点
        features=features.agent,  # 专家、skill 加载器、钩子
        llm_factory=lambda child_model: LLM(  # 子代理按需切换模型时创建客户端
            turn_settings.model_copy(update={"model": child_model})
        ),
        llm_effort_factory=lambda child_model, child_effort: LLM(
            turn_settings.model_copy(
                update={"model": child_model, "reasoning_effort": child_effort}
            )
        ),
        effort_resolver=lambda child_model, child_effort: model_catalog.resolve_effective_effort(
            settings, child_model, child_effort
        ),
        on_text=reasoning.wrap(printer.text),  # 模型文本 → 直接打印（先收起思考过程）
        on_reasoning=reasoning.add,  # 推理模型的思考过程 → 折叠成一条
        on_tool_call=reasoning.wrap(printer.tool_call),  # 工具调用 → 打印提示
        on_tool_result=printer.tool_result,  # 工具结果 → 打印预览
        on_usage=printer.usage,  # Token 用量 → 打印本次/累计
        on_notice=printer.notice,  # 上下文裁剪等提示
        on_status=printer.status,  # 阶段/工具状态 → 瞬态状态行
    )
    completed = False
    answer: str | None = None
    printer.start_status()  # 开始本轮状态行与计时
    try:
        if swarm_workers is not None:  # /swarm：协调者 + 常驻 worker + 任务板
            answer = await agent.run_swarm(session, question, max_workers=swarm_workers)
        else:
            answer = await agent.run(session, question, attachments=attachments)  # 跑完整的多轮循环
        completed = True
    finally:
        printer.finish(completed=completed)  # 收掉状态行、出错或被取消时也收好行尾
        try:
            if completed and session.title is None:
                title_model = resolve_aux_model(settings, "title", fallback=model)
                title_llm: LLM | None = None
                try:
                    # 标题生成属于轻量辅助调用：默认关闭思考，复用主连接避免额外建连
                    if title_model != model:
                        title_llm = LLM(
                            turn_settings.model_copy(
                                update={"model": title_model, "reasoning_effort": "off"}
                            )
                        )
                        title = await ensure_session_title(title_llm, session)
                    else:
                        cm = (
                            llm.override_reasoning_effort("off")
                            if isinstance(llm, LLM) and turn_settings.reasoning_effort != "off"
                            else contextlib.nullcontext()
                        )
                        with cm:
                            title = await ensure_session_title(llm, session)
                except Exception:
                    title = None
                finally:
                    if title_llm is not None:
                        await title_llm.aclose()
                if title:
                    printer.info(f"会话标题：{title}")
        finally:
            try:
                await agent.aclose()  # 关闭子代理切模型时由工厂创建的额外客户端
            finally:
                if compact_llm is not None:
                    await compact_llm.aclose()
                if judge_llm is not None:
                    await judge_llm.aclose()  # 单独的评估器客户端也要关闭
                if cleaning_llm is not None:
                    await cleaning_llm.aclose()
                await llm.aclose()  # 关闭 HTTP 客户端，释放连接
    return answer


_MCP_STATE_LABELS = {
    McpServerState.DISABLED: "已禁用",
    McpServerState.PENDING: "未连接",
    McpServerState.CONNECTING: "连接中",
    McpServerState.READY: "已连接",
    McpServerState.FAILED: "失败",
}


def _print_mcp_status(mcp: McpManager | None, renderer: ChatRenderer) -> None:
    """/mcp：列出 MCP 服务器、状态与工具。"""
    if mcp is None:
        renderer.info(
            f"没有配置 MCP 服务器。在 {xsgent_home() / 'config.toml'} 中添加 "
            "[mcp_servers.<名字>]（command/args 或 url）后重新启动。"
        )
        return
    for status in mcp.statuses():
        label = _MCP_STATE_LABELS[status.state]
        info = f"；{status.server_info}" if status.server_info else ""
        origin = f"（来自插件 {status.source}）" if status.source else ""
        renderer.info(f"{status.name} [{label}]{origin} {status.transport}：{status.target}{info}")
        if status.error:
            renderer.info(f"  错误：{status.error}")
        if status.state is McpServerState.FAILED and status.log_path is not None:
            renderer.info(f"  日志：{status.log_path}")
        for tool in status.tools:
            approval = "免审批" if tool.trusted else "需确认"
            renderer.info(
                f"  - {tool.qualified_name} [{approval}]：{_first_line(tool.description)}"
            )
    renderer.info("用法：/mcp 查看状态；/mcp restart [名字] 重新连接。")


def _first_line(text: str, limit: int = 120) -> str:
    """列表展示用：只取描述的首行并截断（MCP 工具描述常有多段）。"""
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else line[:limit] + "…"


def _print_plugins(extensions: ExtensionRuntime | None, renderer: ChatRenderer) -> None:
    """/plugins：列出可用/启用的插件、激活状态与贡献的 MCP 服务器。"""
    plugins = extensions.plugins if extensions is not None else []
    if not plugins:
        renderer.info(
            f"没有启用任何插件。在 {xsgent_home() / 'config.toml'} 中添加 "
            "[plugins.<名字>] 启用，例如 [plugins.openviking]。"
        )
        return
    for plugin in plugins:
        if plugin.active:
            state = "已启用"
        elif plugin.error:
            state = "失败" if plugin.enabled else "不可用"
        else:
            state = "未启用"
        renderer.info(f"{plugin.name} [{state}] {plugin.source}：{plugin.description}")
        if plugin.error:
            renderer.info(f"  错误：{plugin.error}")
        if plugin.mcp_servers:
            renderer.info(f"  MCP 服务器：{'、'.join(plugin.mcp_servers)}（/mcp 查看连接）")
        if plugin.tools:
            renderer.info(f"  工具：{'、'.join(plugin.tools)}")
        for line in plugin.summary:
            renderer.info(f"  {line}")


async def _handle_mcp_command(
    argument: str, mcp: McpManager | None, renderer: ChatRenderer
) -> None:
    """处理 /mcp 与 /mcp restart [名字]。"""
    if not argument:
        if mcp is not None:
            await mcp.start()
        _print_mcp_status(mcp, renderer)
        return
    action, _, target = argument.partition(" ")
    target = target.strip()
    if action != "restart":
        renderer.info("用法：/mcp 查看状态；/mcp restart [名字] 重新连接。")
        return
    if mcp is None:
        _print_mcp_status(mcp, renderer)
        return
    try:
        statuses = await mcp.restart(target or None)
    except KeyError:
        renderer.info(f"未知 MCP 服务器：{target}")
        return
    except ValueError as exc:
        renderer.info(str(exc))
        return
    for status in statuses:
        if status.state is McpServerState.READY:
            renderer.info(f"MCP 服务器 {status.name} 已重新连接：{len(status.tools)} 个工具")
        else:
            renderer.info(f"MCP 服务器 {status.name} 重连失败：{status.error or '未知错误'}")


async def _compact_session_turn(
    settings: Settings,
    session: Session,
    renderer: ChatRenderer,
    instruction: str,
) -> None:
    """手动 /compact：用一次模型调用把较早历史压成交接摘要。"""
    from xsgent import model_catalog

    model = session.model or settings.model
    compact_model = resolve_aux_model(settings, "compaction", fallback=model)
    effort = effective_effort(settings, session)
    compact_effort = model_catalog.compaction_reasoning_effort(settings, compact_model, effort)
    turn_settings = settings
    if (compact_model, compact_effort) != (settings.model, settings.reasoning_effort):
        turn_settings = settings.model_copy(
            update={"model": compact_model, "reasoning_effort": compact_effort}
        )
    effective_budget, _ = model_catalog.effective_context_budget(settings, model)
    effective_keep = model_catalog.effective_compact_keep(settings, effective_budget)
    llm = LLM(turn_settings)
    renderer.start_status()
    renderer.status(StatusPhase.COMPACTING, "")
    succeeded = False
    try:
        try:
            try:
                result = await compact_session(
                    llm,
                    session,
                    max_context_tokens=effective_budget,
                    keep_tokens=effective_keep,
                    trigger="manual",
                    instruction=instruction or None,
                    force=True,
                )
            except (CompactionError, ValueError) as exc:
                renderer.error(f"压缩失败：{exc}")
                return
            if result is None:
                renderer.info("没有可压缩的对话历史。")
                return
            focus = f"（关注点：{instruction.strip()}）" if instruction.strip() else ""
            renderer.info(
                f"已压缩上下文：{result.summarized_messages} 条消息 → 摘要"
                f"（{result.summary_chars} 字符），保留最近 {result.kept_messages} 条消息原文。"
                f"{focus}"
            )
            if result.usage is not None:
                renderer.info(
                    f"压缩用量：输入 {format_count(result.usage.prompt_tokens)} / "
                    f"输出 {format_count(result.usage.completion_tokens)} / "
                    f"合计 {format_count(result.usage.total_tokens)}"
                )
            succeeded = True
        finally:
            renderer.stop_status(completed=succeeded, show_elapsed=succeeded)
    finally:
        await llm.aclose()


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


def _format_time(value: str) -> str:
    """把 ISO 时间显示成易读的本地时间；解析失败时原样返回。"""
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return value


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


def _format_model_picker(settings: Settings, current: str) -> list[str]:
    """把可选模型格式化成带序号的列表：配置的 [[model_picker]] 在前，其后是接口返回的。"""
    from xsgent.model_catalog import model_choices

    options = {option.model: option for option in settings.model_picker}
    lines: list[str] = []
    for index, model in enumerate(model_choices(settings), start=1):
        option = options.get(model)
        marker = "（当前）" if model == current else ""
        provider = resolve_model(settings, model).provider
        if provider.id != DEFAULT_PROVIDER_ID:  # 其他来源的模型：写明来自哪里
            marker = f" · {provider.label}{marker}"
        if option is None:
            lines.append(f"  {index}. {model}{marker}")
            continue
        label = option.label if option.label != option.model else option.model
        model_part = f" [{option.model}]" if option.label != option.model else ""
        description = f" — {option.description}" if option.description else ""
        lines.append(f"  {index}. {label}{model_part}{description}{marker}")
    return lines


def _resolve_model_argument(settings: Settings, argument: str) -> str:
    """解析 /model 参数：原始模型名 > 选择器标签 > 列表序号（与 /model 的列表一致）。"""
    from xsgent.model_catalog import model_choices

    text = argument.strip()
    choices = model_choices(settings)
    if text in choices:
        return text
    for option in settings.model_picker:
        if option.label == text:
            return option.model
    if choices and text.isdigit():
        index = int(text)
        if 1 <= index <= len(choices):
            return choices[index - 1]
        raise ValueError(f"模型序号超出范围：{text}（可选 1-{len(choices)}）")
    # 只写了模型 id、而它只在一个其他来源里出现：补上来源前缀
    owners = [name for name in choices if resolve_model(settings, name).model == text]
    if len(owners) == 1:
        return owners[0]
    return text


def _print_permission_warning(
    state: PermissionState,
    renderer: ChatRenderer,
    provider: SandboxProvider | None,
    *,
    show_backend: bool = True,
) -> None:
    """启动时说明危险模式、沙箱后端缺失或部分强制执行。"""
    if state.sandbox is SandboxMode.DANGER_FULL_ACCESS:
        renderer.warning(f"{state.describe()}：已跳过所有审批，工具可以访问工作目录外的路径。")
        return
    backend = provider.describe() if provider is not None else None
    if backend is None:
        renderer.warning(
            "沙箱后端不可用（Linux bwrap/Landlock、Windows ACL 探测失败）："
            "受约束模式下的命令会 fail-closed，拒绝执行；"
            "可在单次调用中申请 danger-full-access 升权。"
        )
        return
    if show_backend:
        renderer.info(f"沙箱后端：{backend.label}")
    if backend.enforcement != "full":
        renderer.warning(
            f"沙箱后端 {backend.label} 只能部分强制执行："
            "硬链接别名、共享可写目录等边界可能绕过写限制。"
        )


def _sandbox_backend_text(provider: SandboxProvider | None) -> str:
    """给 /permission、/tools、/session 展示的后端说明。"""
    backend: SandboxBackend | None = provider.describe() if provider is not None else None
    if backend is None:
        return "不可用（命令会 fail-closed）"
    return backend.label


def _apply_permission_option(session: Session, permission: str | None) -> None:
    """显式传入 --permission 时切换会话权限；未传时沿用会话已保存的状态。"""
    if permission is None:
        return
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


def _instruction_cleaning(settings: Settings, model: str) -> InstructionCleaning | None:
    """按配置得出项目指令清洗参数；未设阈值时返回 None（关闭）。"""
    from xsgent.agent.instruction_cleaning import InstructionCleaning

    if settings.instructions_clean_threshold is None:
        return None
    return InstructionCleaning(
        threshold=settings.instructions_clean_threshold,
        model=resolve_aux_model(settings, "instructions_clean", fallback=model),
    )


def _preview_notes(
    settings: Settings,
    session: Session,
    root: Path,
    registry: ToolRegistry,
    extensions: ExtensionRuntime | None,
) -> tuple[list[str], bool]:
    """预览用的扩展提示词片段（与回合里拼装的一致），并注册 skill 工具。"""
    from xsgent.extensions.features import load_features

    features = load_features(root)
    for tool in features.tools:
        if registry.get(tool.name) is None:
            registry.register(tool)
    notes = extensions.current_prompt_notes() if extensions is not None else []
    can_delegate = session.depth < settings.max_subagent_depth
    expert_note = features.agent.expert_note() if can_delegate else None
    notes = [*notes, *features.notes, *([expert_note] if expert_note else [])]
    return notes, can_delegate


def system_prompt_preview(
    settings: Settings,
    session: Session,
    root: Path,
    provider: SandboxProvider | None,
    extensions: ExtensionRuntime | None,
    *,
    hint: str = "",
) -> str:
    """当前会话此刻会发给模型的系统提示词：首行是摘要，其余是全文（TUI 里首行折叠显示）。"""
    from xsgent.agent.context import estimate_tokens

    registry = workspace_registry(
        root,
        confine_to_root=confines_to_workspace(session.permission),
        provider=provider,
        web_search=settings.web_search,
    )
    notes, can_delegate = _preview_notes(settings, session, root, registry, extensions)
    prompt = compose_system_prompt(
        session,
        registry,
        extension_notes=notes,
        can_delegate=can_delegate,
        instruction_cleaning=_instruction_cleaning(settings, session.model or settings.model),
    )
    summary = f"系统提示词（{len(prompt)} 字符，约 {estimate_tokens(prompt)} tokens{hint}）"
    return f"{summary}\n{prompt}"


def _git_state_command(
    name: str, argument: str, session: Session, root: Path, renderer: ChatRenderer
) -> None:
    """/checkpoints、/rewind、/history：基于 git 的检查点与历史（H9）。"""
    from xsgent.agent.git_state import GitStateError, changed_files, history, restore

    if workspace_for(root) is not None:
        # 这些命令在本机跑 git；本机碰巧有同名路径时绝不能去改它
        renderer.info(f"{name} 暂不支持远程工作区。")
        return
    checkpoints = session.checkpoints
    try:
        if name == "/history":
            text = history(root, session.created_at)
            renderer.info(
                "本会话期间的提交（git log --stat）：\n" + text
                if text
                else "本会话期间没有新的提交（或工作区不是 git 仓库）。"
            )
            if checkpoints:
                first = checkpoints[0]
                files = changed_files(root, str(first["commit"]))
                renderer.info(
                    f"相对会话第一个检查点（#{first['index']}）工作区变化 {len(files)} 个文件"
                    + ("：\n  " + "\n  ".join(files[:40]) if files else "。")
                )
            return
        if not checkpoints:
            renderer.info(
                "本会话还没有检查点（每个回合开始前自动创建；需要安装 git，"
                "配置 checkpoints = false 或 XSGENT_CHECKPOINTS=0 会关闭）。"
            )
            return
        if name == "/checkpoints" or not argument:
            lines = [
                f"  #{cp['index']}  {str(cp.get('at', ''))[5:16]}  "
                f"{cp['commit'][:8]}  {cp['label']}"
                for cp in checkpoints[-30:]
            ]
            renderer.info(
                "检查点（回合开始前的工作区快照）：\n"
                + "\n".join(lines)
                + "\n/rewind <#序号> 把文件恢复到该回合开始前；恢复前的状态会另存为 rewind-backup。"
            )
            return
        target = argument.strip().lstrip("#")
        chosen = next((cp for cp in checkpoints if str(cp["index"]) == target), None)
        if chosen is None:
            renderer.info(f"没有检查点 #{target}；/checkpoints 查看。")
            return
        backup, changes = restore(root, str(chosen["commit"]), session.id)
        renderer.info(
            f"已把工作区文件恢复到检查点 #{chosen['index']}（{chosen['label']}）之前，"
            f"涉及 {len(changes)} 个文件"
            + ("：\n  " + "\n  ".join(changes[:40]) if changes else "。")
            + f"\n恢复前的状态已保存为提交 {backup[:10]}，"
            f"需要撤销可执行：git checkout {backup[:10]} -- .（对话历史不变）"
        )
        session.append_audit_event(
            {"type": "rewind", "checkpoint": chosen["index"], "backup": backup}
        )
    except GitStateError as exc:
        renderer.info(f"git 操作失败：{exc}")


def session_stats_text(
    settings: Settings,
    session: Session,
    root: Path,
    provider: SandboxProvider | None,
    extensions: ExtensionRuntime | None,
) -> str:
    """/stats：用量与缓存命中、上下文构成、工具输出量、前缀缓存诊断。"""
    from xsgent.agent.stats import format_stats
    from xsgent.agent.todo import todo_tool_schema

    registry = workspace_registry(
        root,
        confine_to_root=confines_to_workspace(session.permission),
        provider=provider,
        web_search=settings.web_search,
    )
    notes, can_delegate = _preview_notes(settings, session, root, registry, extensions)
    prompt = compose_system_prompt(
        session,
        registry,
        extension_notes=notes,
        can_delegate=can_delegate,
        instruction_cleaning=_instruction_cleaning(settings, session.model or settings.model),
    )
    visible = preview_registry(registry, extensions)
    escalation = session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
    schemas: list[Any] = [*visible.schemas(include_escalation=escalation), todo_tool_schema()]
    if can_delegate:
        schemas.extend(delegation_schemas(session.depth))
    from xsgent import model_catalog

    model_name = session.model or settings.model
    price = find_model_price(settings, model_name)
    budget, _ = model_catalog.effective_context_budget(settings, model_name)
    base = format_stats(
        session,
        prompt,
        schemas,
        price=price,
        max_context_tokens=budget,
    )
    if session.store is not None and session.path is not None and session.path.is_file():
        try:
            from xsgent.app.audit import build_session_audit, format_audit_text

            audit = build_session_audit(session.store, session.id, price=price)
            return base + "\n\n" + format_audit_text(audit, full=False)
        except Exception:
            return base
    return base


# 交互模式里 /help 列出的斜杠命令；补全候选按命令表顺序展示
SLASH_COMMANDS = commands.names()
REMOTE_SUBCOMMANDS = ("cd", "status", "off")


def _slash_candidates(
    line: str,
    settings: Settings | None = None,
    context: commands.CompletionContext | None = None,
) -> list[str]:
    """按当前输入行给出要替换“当前词”的斜杠命令候选（委托命令表）。"""
    if context is None:
        effective = commands.CompletionContext(settings=settings)
    elif settings is not None:
        effective = replace(context, settings=settings)
    else:
        effective = context
    return commands.candidates(line, effective)


def _make_slash_completer(readline_module: Any, settings: Settings | None = None) -> Any:
    """创建 readline 补全器：state==0 时按整行重算候选，后续 state 依次返回。"""
    matches: list[str] = []

    def complete(text: str, state: int) -> str | None:
        nonlocal matches
        if state == 0:
            matches = [
                candidate
                for candidate in _slash_candidates(readline_module.get_line_buffer(), settings)
                if candidate.startswith(text)
            ]
        return matches[state] if state < len(matches) else None

    return complete


def _enable_slash_completion(readline_module: Any, settings: Settings | None = None) -> None:
    """在交互输入里启用斜杠命令补全；失败只影响体验，不影响聊天。"""
    try:
        # 只按空白切词，否则默认分隔符会把 / 和 - 当成词边界
        readline_module.set_completer_delims(" \t\n")
        readline_module.set_completer(_make_slash_completer(readline_module, settings))
        readline_module.parse_and_bind("tab: complete")
    except (AttributeError, ValueError):
        pass


def _input_history_path() -> Path:
    """readline 历史文件：~/.xsgent/history。"""
    return xsgent_home() / "history"


def _load_input_history(settings: Settings | None = None) -> Any | None:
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
    _enable_slash_completion(readline, settings)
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


GOAL_CLEAR_ALIASES = frozenset({"clear", "stop", "off", "reset", "none", "cancel"})
GOAL_ARGUMENT_COMPLETIONS = ("clear", "pause", "resume", "budget")


def _print_goal_status(session: Session, renderer: ChatRenderer) -> None:
    """展示当前 /goal 目标的状态、轮数、用量与最近评估。"""
    goal = session.goal
    if goal is None:
        renderer.info(
            "当前没有目标。用法：/goal <完成条件>、/goal pause|resume|clear、/goal budget <正整数>"
        )
        return
    used = session.goal_tokens_used
    budget = (
        f"预算 {format_count(goal.token_budget)}" if goal.token_budget is not None else "未设预算"
    )
    renderer.info(f"目标：{goal.objective}")
    renderer.info(
        f"状态：{goal.status.value}；已评估轮数：{goal.rounds}；"
        f"本目标用量：{format_count(used)}（{budget}）"
    )
    if goal.last_verdict is not None:
        renderer.info(f"最近评估：{goal.last_verdict.value}：{goal.last_reason or '（无说明）'}")
    renderer.info(
        f"创建时间：{_format_time(goal.created_at)}；更新时间：{_format_time(goal.updated_at)}"
    )


_REASONING_LINE_CHARS = 80  # 状态行与折叠摘要里展示的思考过程末行长度上限


def _last_line(text: str) -> str:
    """最后一个非空行（过长时截断），用于不展开也能看到思考到了哪里。"""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line:
            return (
                line
                if len(line) <= _REASONING_LINE_CHARS
                else line[: _REASONING_LINE_CHARS - 1] + "…"
            )
    return ""


class _ReasoningFolder:
    """把推理模型的思考过程攒起来，在正文/工具调用出现前折叠成一条提示（TUI 点击展开）。

    思考进行中把最新一行实时显示在活动状态行；折叠后的摘要也带上最后一行。
    """

    def __init__(self, printer: ChatRenderer) -> None:
        self._printer = printer
        self._parts: list[str] = []
        self._shown = ""

    def add(self, chunk: str) -> None:
        self._parts.append(chunk)
        line = _last_line("".join(self._parts))
        if line and line != self._shown:
            self._shown = line
            self._printer.status(StatusPhase.THINKING, line)

    def flush(self) -> None:
        if not self._parts:
            return
        text = "".join(self._parts).strip()
        self._parts.clear()
        self._shown = ""
        if text:
            tail = _last_line(text)
            # 和正文一样直接展开显示（界面里可点击收起）；摘要行留着末行，收起后也看得到想到哪了
            self._printer.info(f"💭 思考过程（{len(text)} 字）· {tail}\n{text}")

    def wrap(self, fn: Callable[..., None]) -> Callable[..., None]:
        def wrapped(*args: Any) -> None:
            self.flush()
            fn(*args)

        return wrapped


def skill_command(
    name: str, argument: str, root: Path, *, session: Session | None = None
) -> str | None:
    """``/<skill 名> [要求]``：带上该 skill 的正文作为本次提问；不是 skill 返回 None。

    提示词命令（/init、/review、/security-review 等）先由命令表展开成提问文本。
    """
    prompt = commands.prompt_for(name, argument, root)
    if prompt is not None:
        return prompt
    from xsgent.extensions.features import discover_skills

    skill = next((s for s in discover_skills(root) if s.enabled and f"/{s.name}" == name), None)
    if skill is None:
        return None
    body = skill.body()
    if session is not None:
        session.record_telemetry(
            "skill/used",
            {
                "skill_name": skill.name,
                "source": skill.source,
                "channel": "slash_command",
                "agent": "user",
                "body_chars": len(body),
                "ok": True,
                "error": None,
            },
        )
    request = argument.strip() or "按这个 skill 的流程开始，先确认需要的信息。"
    return f"[使用 skill：{skill.name}]\n{body}\n\n---\n任务：{request}"


EFFORT_LABELS = {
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


def effective_effort(settings: Settings, session: Session) -> str | None:
    """这个会话实际生效的思考强度：会话指定的优先，否则是全局设置；None 表示不发参数。"""
    if session.reasoning_effort is None:
        return settings.reasoning_effort
    return None if session.reasoning_effort == "auto" else session.reasoning_effort


def model_with_effort(model: str, effort: str | None) -> str:
    """状态栏与脚注里的模型名：指定了思考强度时带上档位。"""
    return f"{model} · {effort}" if effort else model


def effort_command(
    argument: str, *, settings: Settings, session: Session, renderer: ChatRenderer
) -> None:
    """/effort：查看或设置本会话的思考强度；default 清除会话指定，回到全局设置。"""
    from xsgent import model_catalog

    text = argument.strip().lower()
    model_name = session.model or settings.model
    supported = model_catalog.model_reasoning_efforts(settings, model_name)
    has_caps = model_catalog.has_model_reasoning_efforts(settings, model_name)
    if not text:
        current = effective_effort(settings, session) or "auto"
        source = "全局设置" if session.reasoning_effort is None else "本会话指定"
        option_text = " / ".join(["auto", *supported])
        cap_hint = (
            f"当前模型 {model_name} 声明支持：{' / '.join(supported)}。"
            if has_caps
            else "不是所有模型都支持每个档位，服务端不接受时会原样报错。"
        )
        renderer.info(
            f"思考强度：{current}（{EFFORT_LABELS.get(current, current)}；{source}）\n"
            f"可选：{option_text}；/effort default 回到全局设置。{cap_hint}"
        )
        return
    target = (
        None if text in ("default", "reset", "inherit") else ("off" if text == "none" else text)
    )
    try:
        changed = session.set_reasoning_effort(target)
    except ValueError as exc:
        renderer.error(str(exc))
        return
    current = effective_effort(settings, session) or "auto"
    state = "已设为" if changed else "已经是"
    renderer.info(
        f"思考强度{state} {current}（{EFFORT_LABELS.get(current, current)}），"
        "下一次模型请求起生效。"
    )
    if has_caps and current != "auto" and current not in supported:
        renderer.warning(
            f"注意：当前模型 {model_name} 仅声明支持 {' / '.join(supported)}，"
            "下一次请求时将自动回退为服务端默认（auto），切换支持该档位的模型后生效。"
        )


async def providers_command(argument: str, *, settings: Settings, renderer: ChatRenderer) -> None:
    """/providers：列出模型来源；``test [id]`` 做连通性测试（列模型，再真正说一句话）。"""
    action, _, rest = argument.strip().partition(" ")
    if action != "test":
        renderer.info(provider_service.describe_providers(settings))
        return
    wanted = rest.strip()
    targets = [
        provider
        for provider in all_providers(settings, include_disabled=True)
        if not wanted or provider.id == wanted
    ]
    if not targets:
        renderer.error(f"没有这个模型来源：{wanted}（/providers 查看全部）")
        return
    for provider in targets:
        renderer.info(f"正在测试 {provider.id}（{provider.base_url}）…")
        result = await provider_service.test_provider(settings, provider)
        lines = "\n".join(f"  {step}" for step in result.steps)
        (renderer.info if result.ok else renderer.warning)(
            f"{provider.id}：{result.summary}\n{lines}"
        )


def download_command(
    argument: str,
    *,
    session: Session,
    root: Path,
    renderer: ChatRenderer,
    send: Callable[[Path, str], TransferResult] | None = None,
) -> None:
    """/download：把工作区里的文件经终端的 ZMODEM（sz）发到本机；目录先打成 zip。

    不带参数时列出对话里提到的文件。``send(root, 路径)`` 由 TUI 传入（发送前要先让出终端）。
    """
    target, listing = downloads.choose(root, session.messages, argument)
    if target is None:
        renderer.info(listing)
        return
    try:
        if send is not None:
            result = send(root, target)
        else:
            with downloads.materialize(root, downloads.plan(root, target)) as path:
                result = zmodem.send(path)
    except (ValueError, OSError) as exc:
        renderer.error(f"无法下载：{exc}")
        return
    if result.ok:
        renderer.info(f"{result.message}：{target}")
    else:
        renderer.warning(result.message)


def _swarm_kwargs(workers: int | None) -> dict[str, Any]:
    """只在 /swarm 时才传 swarm_workers（保持普通回合的调用形状不变）。"""
    return {"swarm_workers": workers} if workers else {}


def swarm_command(
    argument: str, session: Session, renderer: ChatRenderer
) -> tuple[str, int] | None:
    """解析 /swarm；查看类子命令直接输出并返回 None，否则返回 (目标, worker 上限)。"""
    from xsgent.agent.swarm import parse_swarm_args

    argument = argument.strip()
    if argument in ("", "board", "status"):
        runtime = session.swarm
        if runtime is None:
            renderer.info(
                "用法：/swarm [-n 人数] <目标>——当前会话作为协调者拆任务、派常驻 worker "
                "领取执行、验收员复核；/swarm board 查看最近一次蜂群的任务板。"
            )
        else:
            renderer.info(runtime.status())
        return None
    return parse_swarm_args(argument)


def _handle_goal_command(
    argument: str,
    *,
    session: Session,
    renderer: ChatRenderer,
    max_rounds: int,
) -> str | None:
    """处理 /goal 命令；返回要立即运行的提问文本（条件或续跑消息），否则 None。"""
    text = argument.strip()
    if not text:
        _print_goal_status(session, renderer)
        return None

    lowered = text.lower()
    if lowered in GOAL_CLEAR_ALIASES:
        goal = session.goal
        if goal is None:
            renderer.info("当前没有目标。")
            return None
        session.clear_goal()
        renderer.info(f"已清除目标：{goal.objective}")
        return None

    if lowered == "pause":
        goal = session.goal
        if goal is None:
            renderer.info("当前没有目标。")
            return None
        if goal.status is not GoalStatus.ACTIVE:
            renderer.info(f"目标当前状态为 {goal.status.value}，无需暂停。")
            return None
        session.set_goal_status(GoalStatus.PAUSED)
        renderer.info(f"目标已暂停：{goal.objective}")
        return None

    if lowered == "resume":
        goal = session.goal
        if goal is None:
            renderer.info("当前没有目标。")
            return None
        if goal.status in TERMINAL_GOAL_STATUSES:
            renderer.info(f"目标已处于终态 {goal.status.value}，请用 /goal <新条件> 重新设置。")
            return None
        if goal.status is GoalStatus.PAUSED:
            goal = session.set_goal_status(GoalStatus.ACTIVE)
            renderer.info(f"目标已恢复：{goal.objective}")
        else:
            renderer.info("目标已经是 active，继续推进。")
        return continuation_message(
            goal,
            total_tokens=session.usage.total_tokens,
            max_rounds=max_rounds,
        )

    name, _, rest = text.partition(" ")
    if name.lower() == "budget":
        stripped = rest.strip()
        if not stripped:
            renderer.info("用法：/goal budget <正整数>")
            return None
        try:
            amount = int(stripped)
        except ValueError:
            pass  # 不是数字：把整句当成新的目标条件
        else:
            if amount <= 0:
                renderer.info("预算必须是正整数。")
                return None
            goal = session.goal
            if goal is None:
                renderer.info("当前没有目标；先用 /goal <条件> 设置目标。")
                return None
            if goal.status in TERMINAL_GOAL_STATUSES:
                renderer.info(
                    f"目标已处于终态 {goal.status.value}，不能再修改预算；"
                    "请用 /goal <新条件> 重新设置。"
                )
                return None
            updated = session.set_goal_budget(amount)
            renderer.info(f"目标 token 预算已设为 {format_count(amount)}。")
            if updated.status is GoalStatus.BUDGET_LIMITED:
                renderer.info(
                    "本目标已用 Token 已达到预算，状态标记为 budget_limited；"
                    "请用 /goal <新条件> 重新开始。"
                )
            return None

    from xsgent.agent.goal import split_check_option

    objective, check = split_check_option(text)
    try:
        goal = session.set_goal(objective, check_command=check)
    except ValueError as exc:
        renderer.info(str(exc))
        return None
    check_note = (
        f"；验收命令：{goal.check_command}（退出码 0 才算达成）" if goal.check_command else ""
    )
    renderer.info(
        f"目标已设置（active）：{goal.objective}{check_note}；最多自动推进 {max_rounds} 轮。"
    )
    if goal.check_command:
        return f"{goal.objective}\n\n完成标准：命令 `{goal.check_command}` 退出码为 0。"
    return goal.objective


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
    """处理 /tools、/session、/clear、/exit 等命令，返回 (会话, 是否继续)。"""
    name, _, argument = command.partition(" ")  # 取命令名和参数，例如 /tools
    argument = argument.strip()
    canonical = commands.resolve(name)
    context = commands.CommandContext(
        settings=settings,
        session=session,
        store=store,
        root=root,
        renderer=renderer,
        provider=provider,
        extensions=extensions,
        frontend="line",
    )
    result = await commands.dispatch(f"{canonical} {argument}".strip(), context)
    if result is not None:
        return result.session, result.keep_going
    name = canonical  # 旧分支按正式名匹配，别名（/quit、/permissions 等）同样生效
    mcp = extensions.mcp if extensions is not None else None

    if name == "/exit":
        return session, False  # 结束聊天循环

    if name == "/help":
        descriptions = commands.describe()
        lines = ["命令："]
        for item in commands.names():
            summary, usage = descriptions.get(item, ("", ""))
            label = f"{item} {usage}".strip() if usage else item
            lines.append(f"  {label}  {summary}")
        lines.append(
            "别名：/new、/reset → /clear；/quit → /exit；/plugin → /plugins；"
            "/permissions → /permission；/usage、/cost → /stats；"
            "/tasks、/bashes → /jobs；/settings → /config；/code-review → /review。"
        )
        renderer.info("\n".join(lines))
        return session, True

    if name == "/download":
        download_command(argument, session=session, root=root, renderer=renderer)
        return session, True

    if name == "/mcp":
        await _handle_mcp_command(argument, mcp, renderer)
        return session, True

    if name == "/plugins":
        _print_plugins(extensions, renderer)
        return session, True

    if name == "/prompt":
        renderer.info(system_prompt_preview(settings, session, root, provider, extensions))
        return session, True

    if name in ("/checkpoints", "/rewind", "/history"):
        await asyncio.to_thread(_git_state_command, name, argument, session, root, renderer)
        return session, True

    if name == "/jobs":
        from xsgent.agent.background import JOBS

        if argument.startswith("kill "):
            try:
                renderer.info(await JOBS.kill(argument.split(maxsplit=1)[1].strip()))
            except KeyError as exc:
                renderer.info(str(exc.args[0]))
        else:
            renderer.info(JOBS.summary() + "\n/jobs kill <job-id> 结束一个后台命令。")
        return session, True

    if name == "/stats":
        renderer.info(session_stats_text(settings, session, root, provider, extensions))
        return session, True

    if name == "/compact":
        try:
            await _compact_session_turn(settings, session, renderer, argument)
        except KeyboardInterrupt:
            renderer.info("已取消压缩。", style="yellow")
        return session, True

    if name == "/permission":
        state = session.permission
        if not argument:
            renderer.info(f"当前权限预设：{state.describe()}")
            renderer.info(f"沙箱模式：{state.sandbox.value}；审批策略：{state.approval.value}")
            renderer.info(f"沙箱后端：{_sandbox_backend_text(provider)}")
            renderer.info(f"可选预设：{'、'.join(PRESETS)}")
            if session.approval_rules:
                rules = "\n".join(
                    f"  {index}. {rule}" for index, rule in enumerate(session.approval_rules, 1)
                )
                renderer.info(
                    f"本会话始终允许的规则（{len(session.approval_rules)} 条）：\n{rules}\n"
                    "撤销：/permission forget <序号|all>"
                )
            return session, True
        if argument.split()[0] == "forget":
            target = argument.split(maxsplit=1)[1].strip() if " " in argument else ""
            rules = list(session.approval_rules)
            if target == "all":
                chosen = rules
            elif target.isdigit() and 1 <= int(target) <= len(rules):
                chosen = [rules[int(target) - 1]]
            else:
                renderer.info("用法：/permission forget <序号|all>（/permission 查看序号）")
                return session, True
            removed = session.remove_approval_rules(chosen)
            renderer.info(f"已撤销 {len(removed)} 条审批规则。")
            return session, True
        try:
            changed = session.set_permission(argument)
        except ValueError as exc:
            renderer.info(str(exc))
            return session, True
        if changed:
            renderer.info(f"权限已切换为：{session.permission.describe()}")
        else:
            renderer.info(f"权限未变化：{session.permission.describe()}")
        return session, True

    if name == "/name":
        if not argument:
            renderer.info(f"用户名称：{session.user_name}；助手名称：{session.agent_name}")
            renderer.info("用法：/name user <名字> 或 /name agent <名字>")
            return session, True
        parts = argument.split(maxsplit=1)
        if len(parts) != 2:
            renderer.info("用法：/name user <名字> 或 /name agent <名字>")
            return session, True
        target, new_name = parts
        try:
            if target in ("user", "me"):
                key = "user_name"
                changed = session.set_names(user_name=new_name)
            elif target in ("agent", "bot"):
                key = "agent_name"
                changed = session.set_names(agent_name=new_name)
            else:
                renderer.info(f"未知对象：{target}；用法：/name user <名字> 或 /name agent <名字>")
                return session, True
        except ValueError as exc:
            renderer.info(str(exc))
            return session, True
        if changed:
            renderer.set_names(user_name=session.user_name, agent_name=session.agent_name)
            renderer.info(f"名称已更新：用户 {session.user_name}；助手 {session.agent_name}")
        else:
            renderer.info(f"名称未变化：用户 {session.user_name}；助手 {session.agent_name}")
        # 会话名没变也要保存：全局默认可能还是旧的
        try:
            persona.update_identity(key, getattr(session, key))
        except OSError as exc:
            renderer.error(f"未能保存为全局默认，仅当前会话生效：{exc}")
            return session, True
        if env_name := persona.identity_env_override(key):
            renderer.info(f"已保存为全局默认，但环境变量 {env_name} 优先，新会话仍用它的值。")
        else:
            renderer.info("已保存为全局默认，新会话也会使用。")
        return session, True

    if name == "/model":
        current = session.model or settings.model
        if not argument:
            source = "会话指定" if session.model is not None else "全局默认"
            renderer.info(f"当前模型：{current}（来源：{source}；全局默认：{settings.model}）")
            display = model_display(settings, current)
            if display != current:
                renderer.info(f"模型显示名：{display}")
                renderer.info(f"模型标签：{model_label(settings, current)}")
            lines = _format_model_picker(settings, current)
            if lines:
                renderer.info(
                    "可选模型（/model <序号|模型名|标签> 切换；/model default 清除会话指定）："
                )
                for line in lines:
                    renderer.info(line)
            else:
                renderer.info(
                    "用法：/model <模型名> 为当前会话指定模型；"
                    "/model default 清除指定，回到全局默认。"
                    "（接口不提供 /models 时，可在 config.toml 配置 [[model_picker]]）"
                )
            return session, True
        if argument.lower() in ("default", "reset", "clear", "inherit"):
            try:
                changed = session.set_model(None)
            except ValueError as exc:
                renderer.info(str(exc))
                return session, True
        else:
            try:
                resolved = _resolve_model_argument(settings, argument)
                new_model = normalize_model_name(resolved, "模型名")
            except ValueError as exc:
                renderer.info(str(exc))
                return session, True
            try:
                changed = session.set_model(new_model)
            except ValueError as exc:
                renderer.info(str(exc))
                return session, True
        effective = session.model or settings.model
        renderer.set_context(model=effective, permission=session.permission.describe())
        display = model_display(settings, effective)
        label = model_label(settings, effective)
        label_suffix = f"（{label}）" if label != effective else ""
        if changed:
            suffix = f"（全局默认：{settings.model}）" if session.model is None else ""
            renderer.info(f"会话模型已切换为：{effective}{label_suffix}{suffix}")
        else:
            renderer.info(f"会话模型未变化：{effective}{label_suffix}")
        return session, True

    if name == "/tools":
        labels = {
            PermissionDecision.ALLOW: "允许",
            PermissionDecision.ASK: "需确认",
            PermissionDecision.DENY: "拒绝",
        }
        state = session.permission
        registry = workspace_registry(
            root,
            confine_to_root=confines_to_workspace(state),
            provider=provider,
            web_search=settings.web_search,
        )
        renderer.info(f"当前权限模式：{state.describe()}")
        renderer.info(f"沙箱模式：{state.sandbox.value}；审批策略：{state.approval.value}")
        renderer.info(f"沙箱后端：{_sandbox_backend_text(provider)}")
        for tool in registry.list_tools():
            decision = decide_permission(state, tool_name=tool.name)
            renderer.info(f"  - {tool.name} [{labels[decision]}]：{tool.description}")
        if session.depth < settings.max_subagent_depth:
            for schema in delegation_schemas(session.depth):
                function = schema["function"]
                renderer.info(f"  - {function['name']} [允许]：{function.get('description', '')}")
        if mcp is not None:
            await mcp.start()
            mcp_label = (
                labels[PermissionDecision.ALLOW]
                if state.sandbox is SandboxMode.DANGER_FULL_ACCESS
                else None
            )
            for tool in mcp.registry_tools():
                label = mcp_label or (
                    labels[PermissionDecision.ASK]
                    if tool.requires_approval
                    else labels[PermissionDecision.ALLOW]
                )
                renderer.info(f"  - {tool.name} [{label}]：{_first_line(tool.description)}")
            failed = [s.name for s in mcp.statuses() if s.state is McpServerState.FAILED]
            if failed:
                renderer.info(f"  （MCP 服务器连接失败：{'、'.join(failed)}；/mcp 查看详情）")
        return session, True

    if name == "/session":
        if argument in ("archive", "unarchive"):
            session.set_archived(argument == "archive")
            renderer.info("会话已归档" if argument == "archive" else "会话已恢复")
            return session, True
        if argument:
            action, _, title = argument.partition(" ")
            if action != "rename" or not title.strip():
                renderer.error("用法：/session rename <新标题>")
                return session, True
            try:
                session.set_title(title)
            except (SessionError, ValueError) as exc:
                renderer.error(str(exc))
            else:
                renderer.info(f"会话标题已更新：{session.title}")
            return session, True
        renderer.info(f"会话：{session.id}")
        renderer.info(f"标题：{session.title or '（未命名）'}")
        renderer.info(f"文件：{session.path if session.path is not None else '（未持久化）'}")
        renderer.info(f"创建时间：{_format_time(session.created_at)}")
        renderer.info(f"最新更新：{_format_time(session.updated_at)}")
        renderer.info(f"消息数：{len(session.messages)}")
        if session.compaction_count:
            renderer.info(
                f"压缩：{session.compaction_count} 次；较早的 "
                f"{session.compaction_boundary} 条原始消息已由摘要替换"
                "（原始记录仍保存在会话文件）"
            )
        renderer.info(
            f"Token 累计：输入 {format_count(session.usage.prompt_tokens)}"
            f" / 输出 {format_count(session.usage.completion_tokens)}"
            f" / 合计 {format_count(session.usage.total_tokens)}"
        )
        if session.subagent_usage.total_tokens:
            renderer.info(
                f"子代理累计：输入 {format_count(session.subagent_usage.prompt_tokens)}"
                f" / 输出 {format_count(session.subagent_usage.completion_tokens)}"
                f" / 合计 {format_count(session.subagent_usage.total_tokens)}"
            )
        renderer.info(f"创建时工作目录：{session.cwd}")
        effective_model = session.model or settings.model
        if session.model is not None:
            renderer.info(f"模型：{effective_model}（会话指定；全局默认：{settings.model}）")
        else:
            renderer.info(f"模型：{effective_model}（全局默认）")
        renderer.info(f"用户名称：{session.user_name}；助手名称：{session.agent_name}")
        renderer.info(f"当前权限模式：{session.permission.describe()}")
        renderer.info(
            f"沙箱模式：{session.permission.sandbox.value}；"
            f"审批策略：{session.permission.approval.value}"
        )
        renderer.info(f"沙箱后端：{_sandbox_backend_text(provider)}")
        if session.goal is not None:
            renderer.info(f"目标：{session.goal.objective}")
            renderer.info(
                f"目标状态：{session.goal.status.value}；已评估轮数："
                f"{session.goal.rounds}；本目标用量："
                f"{format_count(session.goal_tokens_used)}"
            )
        renderer.info(f"恢复命令：xsgent resume {session.id}")
        return session, True

    if name == "/ssh":  # TUI 与 Web 自己处理；走到这里的只有行模式
        renderer.info("终端面板只在 xsgent tui 和 xsgent web 里可用；行模式请另开一个终端。")
        return session, True

    if name == "/clear":
        new_session = _successor_session(store, root, session)  # 旧会话文件保留在磁盘上
        renderer.info(f"已开始新会话：{new_session.id}")
        return new_session, True

    renderer.info(f"未知命令：{name}；输入 /help 查看可用命令。")
    return session, True


def _successor_session(store: SessionStore, root: Path, session: Session) -> Session:
    """在 root 开一个新会话，继承当前会话的权限、名称与模型指定。"""
    new_session = store.create(root, remote=origin_for(root))
    new_session.set_permission_state(session.permission)
    new_session.set_names(user_name=session.user_name, agent_name=session.agent_name)
    if session.model is not None:
        new_session.set_model(session.model)
    if session.reasoning_effort is not None:
        new_session.set_reasoning_effort(session.reasoning_effort)
    return new_session


def remote_status_text() -> str:
    """/remote status：当前远程连接。"""
    from xsgent.remote.active import active

    workspace = active()
    if workspace is None:
        return "当前没有远程连接；/remote 连接。"
    return f"远程工作区：{workspace.describe()}\n目录：{workspace.root}"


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
    readline_module = _load_input_history(settings)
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
                canonical = commands.resolve(name)
                swarm_workers = None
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
                    question, swarm_workers = parsed if parsed is not None else (None, None)
                elif canonical == "/remote":
                    question = None
                    new_root = _chat_remote_command(argument.strip(), local_root, renderer)
                    if new_root is not None:
                        root, provider = new_root, workspace_provider()
                        session = _successor_session(store, root, session)
                        renderer.info(f"已开始新会话：{session.id}")
                elif (
                    spec := commands.COMMANDS.get(canonical)
                ) is not None and spec.prompt is not None:
                    # 提示词命令（/plan、/init、/review、/security-review 等）展开成提问交给模型
                    question = commands.prompt_for(canonical, argument.strip(), root)
                    if question is None:
                        question = skill_command(canonical, argument, root, session=session)
                    elif canonical == "/plan":
                        read_only_turn = True
                elif canonical not in commands.names() and (
                    skill_question := skill_command(name, argument, root, session=session)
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
                turn_kwargs = _swarm_kwargs(swarm_workers)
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
    _print_permission_warning(session.permission, renderer, provider, show_backend=False)
    extensions = ExtensionRuntime.create(settings, cwd)
    if extensions is not None:
        for message in extensions.take_notices():  # 插件激活失败等启动提示
            renderer.notice(message)
    try:
        _chat_loop(settings, cwd, store, session, renderer, provider, extensions)
    finally:
        if extensions is not None:
            extensions.close()  # 关闭 MCP 服务器子进程与连接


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
        type=click.Choice(list(PRESETS)),
        default=None,
        help=(
            "权限预设：read-only 只读（命令在沙箱中执行但写入被拒）；"
            "workspace-write 工作区和 /tmp 可写（命令在沙箱中执行）；"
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


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.pass_context
def main(ctx: click.Context) -> None:
    """从零实现的命令行 agent。

    子命令：chat 交互对话；run 单次提问；resume 恢复指定会话；sessions 列出会话；
    tui 进入全屏文本界面；web 启动浏览器界面。

    运行日志在 ~/.xsgent/logs/xsgent.log，级别与大小上限见 config.toml 的 [log]。
    """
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
    _apply_permission_option(session, permission)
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
    _apply_permission_option(session, permission)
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
) -> None:
    """单次提问，流式输出后退出。

    \b
    问题来源：命令行参数；参数写 - 时替换为 stdin 内容；没有参数且 stdin 是管道时读 stdin。
    退出码：0 成功；1 模型/Agent 错误；2 用法错误；130 被 Ctrl-C 中断。
    """
    as_json = output_format == "json"
    settings = _load_settings()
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
    _apply_permission_option(session, permission)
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
    provider = workspace_provider()
    _print_permission_warning(session.permission, renderer, provider)
    if resumed:
        _announce_session(session, renderer, resumed=True)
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

    def emit_json(result: str | None, error: str | None) -> None:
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
        payload = {
            "session_id": session.id,
            "result": result,
            "is_error": error is not None,
            "error": error,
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
            )
        )
    except (LLMError, AgentError) as exc:  # 模型请求失败 / 达到上限、响应异常等
        if as_json:
            emit_json(None, str(exc))
            sys.exit(1)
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
    from xsgent.tui.app import XsgentApp  # 惰性导入：不让其他子命令背负 TUI 依赖

    set_writer_kind("tui")  # 写入会话的每一行标明来自 TUI，别处据此说明“谁改了什么”
    from xsgent.tui.preferences import last_session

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
    _apply_permission_option(session, permission)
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
    default=("127.0.0.1",),
    show_default=True,
    help="监听地址；可重复，例如同时监听本机、局域网和 Tailscale。",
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
def web(
    hosts: tuple[str, ...],
    port: int,
    no_open: bool,
    cwd: Path,
    tls_cert: str | None,
    tls_key: str | None,
) -> None:
    """启动 Web 界面：在浏览器里使用与 TUI 相同的会话、面板与终端。

    访问需要令牌（启动时打印在地址里，保存在 ~/.xsgent/web-token）。网页可以执行命令，
    监听局域网地址时请配合 HTTPS 或可信网络（如 Tailscale）。
    """
    from xsgent.agent.session import set_writer_kind
    from xsgent.web.server import serve  # 惰性导入：不让其他子命令背负 Web 依赖

    set_writer_kind("web")  # 写入会话的每一行标明来自 Web，别处据此说明“谁改了什么”
    if (tls_cert is None) != (tls_key is None):
        raise click.UsageError("--tls-cert 与 --tls-key 要一起使用")
    settings = _load_settings()
    serve(
        settings,
        cwd,
        hosts=hosts,
        port=port,
        open_browser=not no_open,
        tls=(tls_cert, tls_key) if tls_cert and tls_key else None,
    )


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


@main.command()
def sessions() -> None:
    """列出会话（按最近使用时间排序）。"""
    console = Console(markup=False, highlight=False, soft_wrap=True)
    store = SessionStore()
    summaries = store.list_sessions()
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
        build_multi_session_audit,
        dry_run_scan,
        export_session_audit,
        format_multi_text,
        parse_since_days,
        redact_audit_payload,
        render_multi_html,
    )

    store = SessionStore()
    effective_profile = "none" if unsafe_no_redact else profile

    if multi or since is not None:
        since_days = (
            None if (since is None or since.lower() == "all") else parse_since_days(since)
        )
        since_tag = since or "all"
        raw_multi = build_multi_session_audit(
            store,
            since_days=since_days,
            cwd=cwd,
            archetype=archetype,
            correlate_runtime_log=correlate_runtime_log,
        )
        if dry_run:
            scan = dry_run_scan(
                raw_multi,
                profile=effective_profile,  # type: ignore[arg-type]
                workspace=str(cwd or ""),
            )
            click.echo(
                json.dumps(
                    {"dry_run": True, "scope": raw_multi["scope"], "redaction": scan.to_dict()},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        multi_doc, red = redact_audit_payload(
            raw_multi,
            profile=effective_profile,  # type: ignore[arg-type]
            workspace=str(cwd or ""),
        )
        if fmt == "html":
            content = render_multi_html(multi_doc)
            target = out_path or Path(f"audit-multi-{since_tag}.html")
        elif fmt == "md":
            content = format_multi_text(multi_doc, by_model=True) + "\n"
            target = out_path or Path(f"audit-multi-{since_tag}.md")
        else:
            content = json.dumps(multi_doc, ensure_ascii=False, indent=2) + "\n"
            target = out_path or Path(f"audit-multi-{since_tag}.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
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
    )
    if dry_run:
        click.echo(json.dumps(result["redaction"], ensure_ascii=False, indent=2))
        return
    red = result["redaction"]
    click.echo(
        f"已导出会话审计（{fmt}）：{result['output']} · "
        f"脱敏档位 {red['profile']}（命中 {red['hits']} 处）"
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
        since_days = (
            None if (since is None or since.lower() == "all") else parse_since_days(since)
        )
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
            raise click.UsageError(
                f"--split-date 格式须为 YYYY-MM-DD，收到：{split_date}"
            ) from exc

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
    from xsgent.agent.runtime import AgentControlError
    from xsgent.agent.worktrees import WorktreeError

    if isinstance(exc, (WorktreeError, AgentControlError)):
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
    from xsgent.agent.worktrees import WorktreeStore, _format_worktree_list

    store = WorktreeStore(cwd or Path.cwd())
    rows = store.list(include_all=include_all)
    if as_json:
        _emit_envelope(rows)
    else:
        click.echo(_format_worktree_list(rows))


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
def agent() -> None:
    """子 Agent 控制面（离线快照 list/status/logs + 在线 IPC send/wait/stop）。"""


@agent.command("list")
@click.option("--session", "session_id", default=None, help="仅列指定父会话的子代理。")
@click.option("--state", default=None, help="按状态过滤。")
@click.option("--json", "as_json", is_flag=True, help="输出统一 JSON 信封。")
def agent_list_cmd(session_id: str | None, state: str | None, as_json: bool) -> None:
    """离线读取子代理运行态快照列表。"""
    from xsgent.agent.runtime import load_agent_snapshots

    rows = load_agent_snapshots(session_id=session_id, state=state)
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
    """离线查看子代理详情快照。"""
    from xsgent.agent.runtime import AgentControlError, find_agent_snapshot

    try:
        data = find_agent_snapshot(agent_id, session_id=session_id)
    except AgentControlError as exc:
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
    """离线读取子代理子会话 JSONL 增量日志。"""
    from xsgent.agent.runtime import AgentControlError, read_agent_logs_offline

    try:
        data = read_agent_logs_offline(agent_id, since=since, tail=tail, session_id=session_id)
    except AgentControlError as exc:
        _handle_control_error(exc, as_json=as_json)
        return
    if as_json:
        _emit_envelope(data)
        return
    for evt in data["events"]:
        click.echo(f"#{evt['seq']} {evt['kind']}: {evt['summary']}")
    click.echo(f"next_since={data['next_since']}")


def _agent_ipc_call(
    op: str,
    args: dict[str, Any],
    *,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
) -> None:
    from xsgent.agent.ipc import call_session_ipc, find_active_session_socket
    from xsgent.agent.runtime import AgentControlError

    try:
        sock = find_active_session_socket(cwd or Path.cwd(), session_id=session_id)
        resp = asyncio.run(call_session_ipc(sock, op, args))
    except AgentControlError as exc:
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


@agent.command("send")
@click.argument("agent_id")
@click.argument("text")
@click.option("--no-wake", is_flag=True, help="仅写入 inbox，不触发模型调用。")
@click.option("--session", "session_id", default=None)
@click.option("--cwd", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True)
def agent_send_cmd(
    agent_id: str,
    text: str,
    no_wake: bool,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
) -> None:
    """向活跃会话中的子代理发送消息（需宿主正在运行）。"""
    _agent_ipc_call(
        "agent.send",
        {"agent_id": agent_id, "text": text, "wake": not no_wake},
        session_id=session_id,
        cwd=cwd,
        as_json=as_json,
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
def agent_stop_cmd(
    agent_id: str,
    close: bool,
    session_id: str | None,
    cwd: Path | None,
    as_json: bool,
) -> None:
    """停止或关闭活跃会话中的子代理（需宿主正在运行）。"""
    _agent_ipc_call(
        "agent.stop",
        {"agent_id": agent_id, "close": close},
        session_id=session_id,
        cwd=cwd,
        as_json=as_json,
    )
