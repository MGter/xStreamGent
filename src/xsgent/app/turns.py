"""回合编排、斜杠命令执行与共用会话辅助（L3 应用服务层，不依赖 cli/tui/web/textual）。"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from xsgent.agent.approval import (
    ApprovalResponder,
    ApprovalService,
    terminal_responder,
)
from xsgent.agent.ask import (
    AskResponder,
    AskService,
    terminal_ask_responder,
)
from xsgent.agent.auto_review import AutoReviewRuntime
from xsgent.agent.branch import (
    TERMINAL_STATES,
    ContextMode,
    branch_tool_schemas,
    parse_swarm_preset,
    render_graph_ascii,
)
from xsgent.agent.compaction import CompactionError, compact_session
from xsgent.agent.goal import (
    TERMINAL_GOAL_STATUSES,
    GoalStatus,
    continuation_message,
)
from xsgent.agent.loop import Agent, compose_system_prompt
from xsgent.agent.permissions import (
    PRESETS,
    NetworkEnforcementView,
    PermissionDecision,
    PermissionState,
    SandboxMode,
    confines_to_workspace,
    decide_permission,
    describe_network_enforcement,
)
from xsgent.agent.sandbox_linux import SandboxBackend, SandboxProvider
from xsgent.agent.session import Session, SessionError, SessionStore
from xsgent.agent.title import ensure_session_title
from xsgent.agent.tools import ToolRegistry
from xsgent.app import commands, downloads, zmodem
from xsgent.app import providers as provider_service
from xsgent.app.renderer import ChatRenderer
from xsgent.app.view.display import format_count
from xsgent.app.zmodem import TransferResult
from xsgent.config import (
    DEFAULT_PROVIDER_ID,
    Settings,
    all_providers,
    find_model_price,
    model_display,
    model_label,
    normalize_model_name,
    policy_from_settings,
    resolve_aux_model,
    resolve_model,
    xsgent_home,
)
from xsgent.extensions.mcp_client import McpManager, McpServerState
from xsgent.extensions.runtime import ExtensionRuntime, preview_registry
from xsgent.llm import LLM, TokenUsage, validate_model_ready
from xsgent.remote.active import origin_for, workspace_for, workspace_registry
from xsgent.status import StatusPhase

if TYPE_CHECKING:
    from xsgent.agent.instruction_cleaning import InstructionCleaning
    from xsgent.attachments import Attachment

LLMFactory = Callable[[Settings], Any]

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

GOAL_CLEAR_ALIASES = frozenset({"clear", "stop", "off", "reset", "none", "cancel"})
GOAL_ARGUMENT_COMPLETIONS = ("clear", "pause", "resume", "budget")

_REASONING_LINE_CHARS = 80  # 状态行与折叠摘要里展示的思考过程末行长度上限

_MCP_STATE_LABELS = {
    McpServerState.DISABLED: "已禁用",
    McpServerState.PENDING: "未连接",
    McpServerState.CONNECTING: "连接中",
    McpServerState.READY: "已连接",
    McpServerState.FAILED: "失败",
}


def _default_is_interactive() -> bool:
    return sys.stdin.isatty()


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


class ReasoningFolder:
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


def effective_effort(settings: Settings, session: Session) -> str | None:
    """这个会话实际生效的思考强度：会话指定的优先，否则是全局设置；None 表示不发参数。"""
    if session.reasoning_effort is None:
        return settings.reasoning_effort
    return None if session.reasoning_effort == "auto" else session.reasoning_effort


def model_with_effort(model: str, effort: str | None) -> str:
    """状态栏与脚注里的模型名：指定了思考强度时带上档位。"""
    return f"{model} · {effort}" if effort else model


def instruction_cleaning(settings: Settings, model: str) -> InstructionCleaning | None:
    """按配置得出项目指令清洗参数；未设阈值时返回 None（关闭）。"""
    from xsgent.agent.instruction_cleaning import InstructionCleaning

    if settings.instructions_clean_threshold is None:
        return None
    return InstructionCleaning(
        threshold=settings.instructions_clean_threshold,
        model=resolve_aux_model(settings, "instructions_clean", fallback=model),
    )


def preview_notes(
    settings: Settings,
    session: Session,
    root: Path,
    registry: ToolRegistry,
    extensions: ExtensionRuntime | None,
) -> tuple[list[str], bool]:
    """预览用的扩展提示词片段（与回合里拼装的一致），并注册 skill 工具。"""
    from xsgent.extensions.features import load_features

    features = load_features(
        root,
        extra_hooks=extensions.hooks if extensions is not None else (),
        extra_skills=extensions.skills if extensions is not None else (),
    )
    for tool in features.tools:
        if registry.get(tool.name) is None:
            registry.register(tool)
    notes = extensions.current_prompt_notes() if extensions is not None else []
    can_delegate = session.depth < settings.max_branch_depth
    expert_note = features.agent.expert_note() if can_delegate else None
    notes = [*notes, *features.notes, *([expert_note] if expert_note else [])]
    return notes, can_delegate


def system_prompt_preview(
    settings: Settings,
    session: Session,
    root: Path,
    provider: SandboxProvider | None,
    extensions: ExtensionRuntime | None,
) -> str:
    """当前会话此刻会发给模型的系统提示词：首行是摘要，其余是全文（TUI 里首行折叠显示）。"""
    from xsgent.agent.context import estimate_tokens

    registry = workspace_registry(
        root,
        confine_to_root=confines_to_workspace(session.permission),
        provider=provider,
        web_search=settings.web_search,
    )
    notes, can_delegate = preview_notes(settings, session, root, registry, extensions)
    prompt = compose_system_prompt(
        session,
        registry,
        extension_notes=notes,
        can_delegate=can_delegate,
        instruction_cleaning=instruction_cleaning(settings, session.model or settings.model),
    )
    summary = f"系统提示词（{len(prompt)} 字符，约 {estimate_tokens(prompt)} tokens）"
    return f"{summary}\n{prompt}"


def swarm_kwargs(
    workers: int | None,
    *,
    budget: int | None = None,
    context: ContextMode | None = None,
) -> dict[str, Any]:
    """只在 /swarm 预设时才传 swarm_* 参数（保持普通回合的调用形状不变）。"""
    out: dict[str, Any] = {}
    if workers is not None:
        out["swarm_workers"] = workers
    if budget is not None:
        out["swarm_budget"] = budget
    if context is not None:
        out["swarm_context"] = context
    return out


def print_permission_warning(
    state: PermissionState,
    renderer: ChatRenderer,
    provider: SandboxProvider | None,
    *,
    show_backend: bool = True,
    auto_review_enabled: bool | None = None,
) -> None:
    """启动时说明危险模式、auto 评审、沙箱后端缺失或部分强制执行。"""
    if state.preset_name == "auto":
        renderer.warning(
            "实验性 auto 预设：沙箱轴为 danger-full-access，但每个非只读工具调用由 LLM 评审"
            "（low 放行 / medium 审批 / high 拒绝，评审器失败按 fail-closed 拒绝）。"
        )
        if auto_review_enabled is False:
            renderer.warning(
                "auto_review 评审器未启用（[auto_review] enabled = true）："
                "所有工具调用将按 fail-closed 拒绝。"
            )
        return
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


_INACTIVE_SUBAGENT_STATES: frozenset[str] = TERMINAL_STATES | frozenset({"unknown"})


def format_child_permission_notice(
    session: Session,
    *,
    updated: Sequence[Session] = (),
    clamped: Sequence[Session] = (),
) -> str:
    """生成权限切换时活跃子分支的同步/钳制提示（无活跃受影响分支时返回空串）。"""

    def _is_active(child: Session) -> bool:
        row = session.subagents.get(child.id)
        if row is None:
            return True
        return str(row.get("status") or "") not in _INACTIVE_SUBAGENT_STATES

    active_updated = [child for child in updated if _is_active(child)]
    active_clamped_ro = [
        child
        for child in clamped
        if child.sandbox_cap is SandboxMode.READ_ONLY and _is_active(child)
    ]
    parts: list[str] = []
    if active_updated:
        names = ", ".join(child.label or child.id for child in active_updated)
        parts.append(f"已同步 {len(active_updated)} 个活跃分支（{names}）")
    if active_clamped_ro:
        names = ", ".join(child.label or child.id for child in active_clamped_ro)
        parts.append(
            f"另有 {len(active_clamped_ro)} 个只读分支（{names}）保持 read-only"
            "（如需写临时目录仍会按次审批）"
        )
    return "；".join(parts)


def sandbox_backend_text(provider: SandboxProvider | None) -> str:
    """给 /permission、/tools、/session 展示的后端说明。"""
    backend: SandboxBackend | None = provider.describe() if provider is not None else None
    if backend is None:
        return "不可用（命令会 fail-closed）"
    return backend.label


def resolve_network_status(
    state: PermissionState,
    provider: SandboxProvider | None,
) -> NetworkEnforcementView:
    """统一计算 CLI/TUI/Web 展示用的网络请求意图与实际生效状态。"""
    backend: SandboxBackend | None = provider.describe() if provider is not None else None
    return describe_network_enforcement(state, backend)


def format_network_status(
    state: PermissionState,
    provider: SandboxProvider | None,
) -> str:
    """格式化网络策略与实际执行状态，避免兼容模式下把默认 deny 误读为已禁网。"""
    view = resolve_network_status(state, provider)
    return (
        f"请求网络：{view.requested_network}；"
        f"有效网络状态：{view.effective_network}（{view.summary}）"
    )


def permission_limits_text(state: PermissionState, provider: SandboxProvider | None) -> str:
    """解释普通写、升权、`/tmp` 后端差异、读写边界与网络范围。"""
    backend: SandboxBackend | None = provider.describe() if provider is not None else None
    backend_name = backend.name if backend is not None else ""
    parts: list[str] = []
    net_view = describe_network_enforcement(state, backend)
    if state.strict_isolation:
        return (
            "严格隔离：只运行已验证能力的沙箱与工具；"
            f"请求网络={net_view.requested_network}，实际网络={net_view.effective_network}"
            f"（{net_view.summary}）；不支持的操作拒绝执行，禁止自动退回兼容模式。"
        )
    if state.preset_name == "auto":
        parts.append(
            "实验性 auto 预设：非只读工具由 LLM 评审（low 放行 / medium 审批 / high 拒绝，"
            "评审器失败按 fail-closed 拒绝）；只读工具直接放行"
        )
        parts.append("read_file 与 shell 读取不受工作区限制；网络不在沙箱范围内")
        return "；".join(parts) + "。"
    if state.sandbox is SandboxMode.READ_ONLY:
        parts.append("普通写不询问但全部被拒绝；命令可执行但写入被沙箱拒绝（不授予 /tmp 写权限）")
    elif state.sandbox is SandboxMode.WORKSPACE_WRITE:
        if backend_name == "bwrap":
            tmp_note = "bwrap 的 /tmp 是私有 tmpfs，命令退出即消失"
        elif backend_name == "landlock":
            tmp_note = "Landlock 放行宿主 /tmp"
        elif backend_name == "windows-acl":
            tmp_note = "私有临时目录可写"
        else:
            tmp_note = "bwrap 的 /tmp 是私有 tmpfs（退出即消失），Landlock 放行宿主 /tmp"
        parts.append(f"普通写不再询问；{tmp_note}")
    else:
        parts.append("跳过沙箱与审批，可访问工作区外路径")
    if state.sandbox is not SandboxMode.DANGER_FULL_ACCESS:
        parts.append("越权时用 sandbox_permissions 与 justification 申请一次性升权")
        parts.append("沙箱只管写：read_file 限制在活跃工作区，shell 读取不受限")
        parts.append("网络不在沙箱范围内")
    return "；".join(parts) + "。"


def format_time(value: str) -> str:
    """把 ISO 时间显示成易读的本地时间；解析失败时原样返回。"""
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return value


def first_line(text: str, limit: int = 120) -> str:
    """列表展示用：只取描述的首行并截断（MCP 工具描述常有多段）。"""
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else line[:limit] + "…"


def format_model_picker(settings: Settings, current: str) -> list[str]:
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


def resolve_model_argument(settings: Settings, argument: str) -> str:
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


def request_turn_cancel(session: Any, *, reason: str = "user_stop", source: str = "user") -> None:
    """设计 0030：取消发起方在发出 cancel 前登记原因，L1 Agent 收尾时消费为 turn/completed 字段。"""
    session.request_cancel(reason, source)


async def run_agent_turn(
    settings: Settings,
    question: str,
    registry: ToolRegistry,
    session: Session,
    printer: ChatRenderer,
    *,
    attachments: Sequence[Attachment] = (),
    responders: Sequence[ApprovalResponder] | None = None,
    ask_responders: Sequence[AskResponder] | None = None,
    extensions: ExtensionRuntime | None = None,
    take_interjections: Callable[[], list[str]] | None = None,
    swarm_workers: int | None = None,
    swarm_budget: int | None = None,
    swarm_context: ContextMode | None = None,
    output_schema: dict[str, Any] | None = None,
    read_only_turn: bool = False,
    on_schedules_changed: Callable[[], None] | None = None,
    llm_cls: LLMFactory | None = None,
    is_interactive: Callable[[], bool] | None = None,
    unlocked_runner: Callable[..., Awaitable[str | None]] | None = None,
    request_id: str = "",
    max_turns_override: int | None = None,
    max_budget_usd: float | None = None,
) -> str | None:
    """运行一个回合前先占住会话（跨进程租约），并同步别处（TUI / Web / 命令行）写入的改动。

    会话正被别的进程占用时抛 SessionBusyError，不在两处同时跑回合。
    """
    lease = session.store.acquire_lease(session) if session.store is not None else None
    try:
        change = session.sync_external()
        if change is not None:
            printer.info(f"⚠ 此会话在别处有更新，已同步后再继续：{change.describe()}")
        extra_kwargs: dict[str, Any] = swarm_kwargs(
            swarm_workers, budget=swarm_budget, context=swarm_context
        )
        if max_turns_override is not None:
            extra_kwargs["max_turns_override"] = max_turns_override
        if max_budget_usd is not None:
            extra_kwargs["max_budget_usd"] = max_budget_usd
        if read_only_turn:
            extra_kwargs["read_only_turn"] = True
        if on_schedules_changed is not None:
            extra_kwargs["on_schedules_changed"] = on_schedules_changed
        if unlocked_runner is not None:
            runner_kwargs: dict[str, Any] = {
                "attachments": attachments,
                "responders": responders,
                "extensions": extensions,
                "take_interjections": take_interjections,
                "output_schema": output_schema,
                **extra_kwargs,
            }
            if request_id:
                runner_kwargs["request_id"] = request_id
            if ask_responders is not None:
                # 兼容旧 hook（如 cli._run_agent_turn_unlocked）尚未声明 ask_responders 参数；
                # ask_responders=None 时省略关键字，行为仍由 unlocked 侧回退规则决定。
                runner_kwargs["ask_responders"] = ask_responders
            return await unlocked_runner(
                settings,
                question,
                registry,
                session,
                printer,
                **runner_kwargs,
            )
        return await run_agent_turn_unlocked(
            settings,
            question,
            registry,
            session,
            printer,
            attachments=attachments,
            responders=responders,
            ask_responders=ask_responders,
            extensions=extensions,
            take_interjections=take_interjections,
            output_schema=output_schema,
            llm_cls=llm_cls,
            is_interactive=is_interactive,
            request_id=request_id,
            **extra_kwargs,
        )
    finally:
        if lease is not None:
            lease.release()


async def run_agent_turn_unlocked(
    settings: Settings,
    question: str,
    registry: ToolRegistry,
    session: Session,
    printer: ChatRenderer,
    *,
    attachments: Sequence[Attachment] = (),
    responders: Sequence[ApprovalResponder] | None = None,
    ask_responders: Sequence[AskResponder] | None = None,
    extensions: ExtensionRuntime | None = None,
    take_interjections: Callable[[], list[str]] | None = None,
    swarm_workers: int | None = None,
    swarm_budget: int | None = None,
    swarm_context: ContextMode | None = None,
    output_schema: dict[str, Any] | None = None,
    read_only_turn: bool = False,
    on_schedules_changed: Callable[[], None] | None = None,
    llm_cls: LLMFactory | None = None,
    is_interactive: Callable[[], bool] | None = None,
    request_id: str = "",
    max_turns_override: int | None = None,
    max_budget_usd: float | None = None,
) -> str | None:
    """运行一次用户提问（一个 Agent 回合），共用传入的会话；返回模型的最终回答。

    responders 为 None 时沿用终端逻辑（真 TTY 才挂 y/n 应答者）；
    传入序列时只用这些应答者（TUI/Web 传自己的弹窗应答者）。
    ask_responders 为 None 时只有纯行模式（既没传 responders 也没传 ask_responders）
    且 stdin 可交互才挂终端提问应答者；传了 responders 却漏传 ask_responders 时保持空链，
    避免终端提示污染 TUI/Web 全屏界面（ask_user 返回 unavailable）。
    extensions 不为 None 时先确保 MCP 服务器已连接，把它们的工具加入本回合的注册表，
    并把插件/服务器的使用说明追加到系统提示词。
    """
    make_llm: LLMFactory = LLM if llm_cls is None else llm_cls
    stdin_interactive = _default_is_interactive if is_interactive is None else is_interactive
    from xsgent.app.privacy import privacy_policy_for_session_async
    from xsgent.privacy_proxy import PrivacyProxyError

    try:
        privacy_policy = await privacy_policy_for_session_async(
            settings,
            session,
            roots=(str(registry.root), *(str(path) for path in registry.additional_roots)),
        )
    except PrivacyProxyError as exc:
        from xsgent.llm import LLMError

        raise LLMError(str(exc), kind=exc.code, retryable=False) from None
    # 会话显式指定了模型就用会话模型，否则用全局默认配置
    model = session.model or settings.model
    # 真正使用内置 LLM 客户端时，在任何耗时准备（MCP 握手、检查点、系统提示词、思考状态）之前
    # 先做亚毫秒级 API key 与来源可用性校验，缺 key 时立刻报错而不是长时间卡在「思考中」。
    if make_llm is LLM:
        validate_model_ready(settings, model)
    # 默认中断源：交互会话取消（Ctrl-C / 中断按钮 / 关服）前可被更具体原因覆盖
    session.request_cancel("user_stop", "user")

    extension_notes: list[str] = []
    mcp_notes: dict[str, str] = {}
    snapshot_for_turn = extensions.snapshot if extensions is not None else None
    catalog_for_turn: tuple[dict[str, object], ...] = ()
    turn_state_ready = False
    if settings.web_search is not None:
        from xsgent.agent.web_search import register_web_tools

        register_web_tools(registry, settings.web_search)
    if extensions is not None:
        if hasattr(extensions, "prepare_turn_state"):
            turn_state = await extensions.prepare_turn_state(
                registry,
                printer.notice,
                startup_grace_seconds=settings.mcp_startup_grace_seconds,
            )
            turn_state_ready = True
            snapshot_for_turn = turn_state.snapshot
            extension_notes = list(turn_state.plugin_notes)
            mcp_notes = dict(turn_state.mcp_notes)
            catalog_for_turn = turn_state.mcp_catalog
        else:
            prepared = await extensions.prepare_turn(
                registry,
                printer.notice,
                startup_grace_seconds=settings.mcp_startup_grace_seconds,
            )
            snapshot_for_turn = extensions.snapshot
            if hasattr(extensions, "plugin_prompt_notes") and hasattr(
                extensions, "mcp_prompt_notes"
            ):
                extension_notes = extensions.plugin_prompt_notes()
                mcp_notes = extensions.mcp_prompt_notes()
            else:
                extension_notes = prepared
    # skill / 钩子 / 专家：每回合按文件重新装配，设置界面改完下一回合生效；
    # 插件贡献的钩子与 skill 固定使用本回合 Prepare 时的同一代快照，避免与热重载混代
    from xsgent.extensions.features import load_features

    features = load_features(
        registry.root,
        extra_hooks=snapshot_for_turn.hooks if snapshot_for_turn is not None else (),
        extra_skills=snapshot_for_turn.skills if snapshot_for_turn is not None else (),
    )
    if turn_state_ready:
        features.agent.mcp_catalog = catalog_for_turn
    elif extensions is not None and hasattr(extensions, "mcp_catalog"):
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
    llm = make_llm(turn_settings)  # 真正的模型客户端（每回合新建：见 0004 决策记录）
    # 用户额度（默认256K）与已知提供方能力分别保留；比例配置只在新回合生效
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
    compact_llm: Any = None
    if (compact_model, compact_effort) != (model, effort):
        compact_llm = make_llm(
            turn_settings.model_copy(
                update={"model": compact_model, "reasoning_effort": compact_effort}
            )
        )
    # 配了 judge 模型且与当前有效模型不同时，评估器单独用一个模型客户端；否则复用主客户端
    judge_model = resolve_aux_model(settings, "judge", fallback=model)
    judge_llm: Any = None
    if judge_model != model:
        judge_llm = make_llm(turn_settings.model_copy(update={"model": judge_model}))
    # 过长项目指令的清洗：模型未单独配置时跟随本回合有效模型
    cleaning = instruction_cleaning(settings, model)
    cleaning_llm: Any = None
    if cleaning is not None and cleaning.model != model:
        cleaning_llm = make_llm(turn_settings.model_copy(update={"model": cleaning.model}))
    # web_digest 隔离裁剪：统一走 [aux_models].web_digest，未配置时跟随本回合有效模型
    digest_llm: Any = None
    digest_model: str | None = None
    if settings.web_search is not None and settings.web_search.digest:
        digest_model = resolve_aux_model(settings, "web_digest", fallback=model)
        if digest_model != model:
            digest_llm = make_llm(turn_settings.model_copy(update={"model": digest_model}))
    # 实验性 auto 评审器：仅在 [auto_review] enabled = true 时装配；预设非 auto 时不会生效
    auto_review_runtime: AutoReviewRuntime | None = None
    if settings.auto_review.enabled:
        review_model = resolve_aux_model(settings, "auto_review", fallback=model)
        review_llm: Any = llm
        if review_model != model:
            review_llm = make_llm(turn_settings.model_copy(update={"model": review_model}))

        def _on_auto_review_usage(
            usage: TokenUsage, model_name: str | None, latency_ms: int
        ) -> None:
            session.record_usage(
                usage,
                duration_ms=latency_ms,
                model=model_name or review_model,
                purpose="auto_review",
            )
            printer.usage(usage, session.usage)

        auto_review_runtime = AutoReviewRuntime(
            llm=review_llm,
            model=review_model,
            timeout_seconds=settings.auto_review.timeout_seconds,
            on_usage=_on_auto_review_usage,
            on_event=session.record_telemetry,
            on_audit=lambda event: session.append_audit_event(event),
        )
    printer.set_context(
        model=model_with_effort(model, effort), permission=session.permission.describe()
    )
    approval_responders: list[ApprovalResponder] = []
    if responders is None:
        if stdin_interactive():
            approval_responders.append(terminal_responder())
    else:
        approval_responders.extend(responders)
    approval = ApprovalService(session, responders=approval_responders)
    ask_chain: list[AskResponder] = []
    if ask_responders is None:
        # 只有纯行模式（既没传审批应答者也没传提问应答者）才回退终端提示；
        # TUI/Web 传了审批 responders 却漏传 ask_responders 时保持空链，避免污染全屏界面。
        if responders is None and stdin_interactive():
            ask_chain.append(terminal_ask_responder())
    else:
        ask_chain.extend(ask_responders)
    ask = AskService(session, responders=ask_chain)
    reasoning = ReasoningFolder(printer)
    effective_registry = (
        registry.fork(include=lambda tool: tool.read_only) if read_only_turn else registry
    )
    from xsgent.agent.runtime_config import (
        AgentCallbacks,
        AgentDependencies,
        AgentOptions,
        BranchOptions,
        ContextOptions,
        TurnLimits,
    )

    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,
            compact_llm=compact_llm,
            context_budget_for=lambda child_model: model_catalog.effective_context_budget(
                settings, child_model
            )[0],
            context_policy_for=lambda child_model: (
                model_catalog.configured_context_budget(settings, child_model)[0],
                model_catalog.model_context_ratios(settings, child_model),
                model_catalog.configured_context_budget(settings, child_model)[1],
            ),
            judge_llm=judge_llm,
            instruction_cleaning=cleaning,
            cleaning_llm=cleaning_llm,
            web_digest_llm=digest_llm,
            web_digest_model=digest_model,
            registry=effective_registry,
            approval_service=approval,
            auto_review=auto_review_runtime,
            ask_service=ask,
            features=features.agent,
            llm_factory=lambda child_model: make_llm(
                turn_settings.model_copy(update={"model": child_model})
            ),
            llm_effort_factory=lambda child_model, child_effort: make_llm(
                turn_settings.model_copy(
                    update={"model": child_model, "reasoning_effort": child_effort}
                )
            ),
            effort_resolver=lambda m, e: model_catalog.resolve_effective_effort(settings, m, e),
            live_effort_getter=lambda live_session: model_catalog.resolve_effective_effort(
                settings, model, effective_effort(settings, live_session)
            ),
        ),
        options=AgentOptions(
            model=model,
            reasoning_effort=effort,
            limits=TurnLimits(
                max_turns=(
                    max_turns_override if max_turns_override is not None else settings.max_turns
                ),
                goal_max_rounds=settings.goal_max_rounds,
                max_budget_usd=max_budget_usd,
                model_price=(
                    find_model_price(settings, session.model or settings.model)
                    if max_budget_usd is not None
                    else None
                ),
                max_parallel_tools=settings.max_parallel_tools,
                structured_max_attempts=settings.structured_max_attempts,
                output_schema=output_schema,
            ),
            context=ContextOptions(
                max_context_tokens=effective_max_context,
                configured_context_tokens=model_catalog.configured_context_budget(settings, model)[
                    0
                ],
                ratio_profile=model_catalog.model_context_ratios(settings, model),
                window_source=model_catalog.configured_context_budget(settings, model)[1],
                compact_keep_tokens=explicit_keep,
                supports_vision=model_catalog.model_supports_vision(settings, model),
                extra_prompt_notes=extension_notes,
                mcp_prompt_notes=mcp_notes,
            ),
            branch=BranchOptions(
                max_branch_depth=0 if read_only_turn else settings.max_branch_depth,
                max_active_branches=settings.max_active_branches,
                max_idle_branches=settings.max_idle_branches,
                branch_max_turns=settings.branch_max_turns,
                branch_timeout_seconds=settings.branch_timeout_seconds,
                branch_model=session.branch_model or settings.branch_model,
                branch_reasoning_effort=settings.branch_reasoning_effort,
                branch_default_context=cast(ContextMode, settings.branch_default_context),
                branch_inherit_mcp=settings.branch_inherit_mcp,
                branch_router_enabled=settings.branch_router_enabled,
                branch_router_model=settings.branch_router_model,
                branch_router_effort=settings.branch_router_effort,
                branch_max_active_routers=settings.branch_max_active_routers,
                branch_router_debounce_ms=settings.branch_router_debounce_ms,
                branch_prune_policy=cast(Any, settings.branch_prune_policy),
                branch_verifier_timeout_seconds=settings.branch_verifier_timeout_seconds,
                branch_verifier_max_turns=settings.branch_verifier_max_turns,
                branch_verifier_token_limit=settings.branch_verifier_token_limit,
                branch_require_review_items=settings.branch_require_review_items,
                branch_require_verifier_checks=settings.branch_require_verifier_checks,
            ),
            policy=policy_from_settings(settings),
            worktree_post_apply_cmd=settings.worktree_post_apply_cmd,
            defer_builtin_tools=settings.defer_builtin_tools,
            defer_tool_groups=settings.deferred_tool_groups,
            tool_exposure_profile=settings.tool_exposure_profile,
            permission_rules=settings.permissions.rules,
            checkpoints=False if read_only_turn else settings.checkpoints,
        ),
        callbacks=AgentCallbacks(
            take_interjections=take_interjections,
            on_effort_changed=lambda new_effort: printer.set_context(
                model=model_with_effort(model, new_effort),
                permission=session.permission.describe(),
            ),
            on_text=reasoning.wrap(printer.text),
            on_reasoning=reasoning.add,
            on_tool_call=reasoning.wrap(printer.tool_call),
            on_tool_result=printer.tool_result,
            on_usage=printer.usage,
            on_notice=printer.notice,
            on_status=printer.status,
            on_schedules_changed=on_schedules_changed,
        ),
    )
    from xsgent.agent.privacy_context import bind_session_privacy_async

    privacy_emit = getattr(printer, "privacy_event", None)
    if callable(privacy_emit):
        privacy_emit({"type": "privacy/status", "enabled": privacy_policy.enabled})
    async with bind_session_privacy_async(
        session,
        privacy_policy,
        event_sink=cast(Callable[[dict[str, Any]], None] | None, privacy_emit),
    ):
        completed = False
        answer: str | None = None
        printer.start_status()  # 开始本轮状态行与计时
        try:
            answer = await agent.run(
                session,
                question,
                attachments=attachments,
                trigger="swarm_preset" if swarm_workers is not None else None,
                request_id=request_id,
                **swarm_kwargs(swarm_workers, budget=swarm_budget, context=swarm_context),
            )
            completed = True
        finally:
            printer.finish(completed=completed)  # 收掉状态行、出错或被取消时也收好行尾
            try:
                if completed and session.title is None and max_budget_usd is None:
                    title_model = resolve_aux_model(settings, "title", fallback=model)
                    title_llm: Any = None
                    try:
                        # 标题生成属于轻量辅助调用：默认关闭思考，复用主连接避免额外建连
                        if title_model != model:
                            title_llm = make_llm(
                                turn_settings.model_copy(
                                    update={"model": title_model, "reasoning_effort": "off"}
                                )
                            )
                            title = await ensure_session_title(title_llm, session)
                        else:
                            cm: contextlib.AbstractContextManager[None] = (
                                llm.override_reasoning_effort("off")
                                if hasattr(llm, "override_reasoning_effort")
                                and turn_settings.reasoning_effort != "off"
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
                    await agent.aclose(
                        preserve_branches=session.depth == 0
                    )  # 保留未完成分支，下一回合新 Agent 按模型配置恢复
                finally:
                    if compact_llm is not None:
                        await compact_llm.aclose()
                    if judge_llm is not None:
                        await judge_llm.aclose()  # 单独的评估器客户端也要关闭
                    if cleaning_llm is not None:
                        await cleaning_llm.aclose()
                    await llm.aclose()  # 关闭 HTTP 客户端，释放连接
    return answer


def print_mcp_status(mcp: McpManager | None, renderer: ChatRenderer) -> None:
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
            renderer.info(f"  - {tool.qualified_name} [{approval}]：{first_line(tool.description)}")
    renderer.info("用法：/mcp 查看状态；/mcp restart [名字] 重新连接。")


def print_plugins(extensions: ExtensionRuntime | None, renderer: ChatRenderer) -> None:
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
        if plugin.hooks:
            renderer.info(f"  钩子：{'、'.join(plugin.hooks)}")
        if plugin.commands:
            renderer.info(f"  命令：{'、'.join(plugin.commands)}")
        if plugin.skills:
            renderer.info(f"  Skill：{'、'.join(plugin.skills)}")
        for line in plugin.summary:
            renderer.info(f"  {line}")


async def handle_mcp_command(argument: str, mcp: McpManager | None, renderer: ChatRenderer) -> None:
    """处理 /mcp 与 /mcp restart [名字]。"""
    if not argument:
        if mcp is not None:
            await mcp.start()
        print_mcp_status(mcp, renderer)
        return
    action, _, target = argument.partition(" ")
    target = target.strip()
    if action != "restart":
        renderer.info("用法：/mcp 查看状态；/mcp restart [名字] 重新连接。")
        return
    if mcp is None:
        print_mcp_status(mcp, renderer)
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


async def compact_session_turn(
    settings: Settings,
    session: Session,
    renderer: ChatRenderer,
    instruction: str,
    *,
    llm_cls: LLMFactory | None = None,
) -> None:
    """手动 /compact：用一次模型调用把较早历史压成交接摘要。"""
    from xsgent import model_catalog

    make_llm: LLMFactory = LLM if llm_cls is None else llm_cls
    model = session.model or settings.model
    compact_model = resolve_aux_model(settings, "compaction", fallback=model)
    if make_llm is LLM:
        validate_model_ready(settings, compact_model)
    effort = effective_effort(settings, session)
    compact_effort = model_catalog.compaction_reasoning_effort(settings, compact_model, effort)
    turn_settings = settings
    if (compact_model, compact_effort) != (settings.model, settings.reasoning_effort):
        turn_settings = settings.model_copy(
            update={"model": compact_model, "reasoning_effort": compact_effort}
        )
    effective_budget, _ = model_catalog.effective_context_budget(settings, model)
    effective_keep = model_catalog.effective_compact_keep(settings, effective_budget, model)
    llm = make_llm(turn_settings)
    renderer.start_status()
    renderer.status(StatusPhase.COMPACTING, "")
    succeeded = False
    try:
        try:
            try:
                from xsgent.agent.privacy_context import bind_session_privacy_async
                from xsgent.app.privacy import privacy_policy_for_session_async

                privacy_policy = await privacy_policy_for_session_async(settings, session)
                async with bind_session_privacy_async(
                    session,
                    privacy_policy,
                    call_site="compaction",
                    event_sink=getattr(renderer, "privacy_event", None),
                ):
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


def git_state_command(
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
    argument: str = "",
) -> str:
    """/stats：实时用量与上下文阈值告警 + 审计层增量摘要；multi 展示近 7 天跨会话摘要。"""
    arg = argument.strip().lower()
    if arg in ("multi", "--multi"):
        from xsgent.agent.session import SessionStore
        from xsgent.app.audit import build_multi_session_audit, format_multi_text

        store = session.store if session.store is not None else SessionStore()
        from xsgent.app.audit.economics import effective_model_prices

        multi_doc = build_multi_session_audit(
            store, since_days=7.0, cwd=root, prices=effective_model_prices(settings)
        )
        return format_multi_text(multi_doc)

    from xsgent.agent.stats import build_metrics_snapshot
    from xsgent.agent.todo import todo_tool_schema
    from xsgent.app.view.stats_view import format_stats

    registry = workspace_registry(
        root,
        confine_to_root=confines_to_workspace(session.permission),
        provider=provider,
        web_search=settings.web_search,
    )
    notes, can_delegate = preview_notes(settings, session, root, registry, extensions)
    prompt = compose_system_prompt(
        session,
        registry,
        extension_notes=notes,
        can_delegate=can_delegate,
        instruction_cleaning=instruction_cleaning(settings, session.model or settings.model),
    )
    visible = preview_registry(registry, extensions, settings)
    escalation = session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
    schemas: list[Any] = [*visible.schemas(include_escalation=escalation), todo_tool_schema()]
    if can_delegate:
        schemas.extend(
            branch_tool_schemas(
                "trunk" if session.depth == 0 else "branch",
                depth=session.depth,
                max_branch_depth=settings.max_branch_depth,
            )
        )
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
    snap = build_metrics_snapshot(
        session,
        max_context_tokens=budget,
        system_prompt=prompt,
        tool_schemas=schemas,
        price=price,
    )
    ratio = (snap.get("context") or {}).get("ratio")
    if isinstance(ratio, int | float) and not isinstance(ratio, bool):
        if ratio >= 0.90:
            base += (
                f"\n\n⚠ 高危告警：上下文窗口已占用 {ratio:.1%}（≥ 90%），"
                "建议立即执行 /compact 压缩，避免截断或上下文丢失。"
            )
        elif ratio >= 0.80:
            base += (
                f"\n\n⚠ 注意：上下文窗口已占用 {ratio:.1%}（≥ 80%），建议适时执行 /compact 压缩。"
            )
    if session.store is not None and session.path is not None and session.path.is_file():
        try:
            from xsgent.app.audit import build_session_audit
            from xsgent.app.audit.charts_text import format_audit_increment_text
            from xsgent.app.audit.economics import effective_model_prices

            audit = build_session_audit(
                session.store, session.id, prices=effective_model_prices(settings)
            )
            return base + "\n\n" + format_audit_increment_text(audit)
        except Exception:
            return base
    return base


def skill_command(
    name: str,
    argument: str,
    root: Path,
    *,
    session: Session | None = None,
    extensions: ExtensionRuntime | None = None,
) -> str | None:
    """``/<skill 名> [要求]``：带上该 skill 的正文作为本次提问；不是 skill 返回 None。

    提示词命令（/init、/review、/security-review 等）先由命令表展开成提问文本；
    插件 prompt_template 命令与插件 skill 也在这里统一展开。
    """
    extra = extensions.commands if extensions is not None else None
    prompt = commands.prompt_for(name, argument, root, extra)
    if prompt is not None:
        return prompt
    if commands.resolve(name, extra) in commands.names(extra):
        return None
    skill = commands.slash_skills(root, extensions).get(name)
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


def swarm_command(
    argument: str, session: Session, renderer: ChatRenderer
) -> tuple[str, int, int | None, ContextMode] | None:
    """解析 /swarm 预设；查看类子命令输出分支树与事实账本摘要并返回 None。"""
    argument = argument.strip()
    parts = argument.split()
    if parts and parts[0] == "model":
        if len(parts) > 2:
            renderer.error("用法：/swarm model [模型名|reset]")
            return None
        if len(parts) == 2:
            try:
                session.set_branch_model(None if parts[1] == "reset" else parts[1])
            except ValueError as exc:
                renderer.error(str(exc))
                return None
        renderer.info(f"本会话新分支默认模型：{session.branch_model or '跟随全局配置'}")
        return None
    if argument in ("", "board", "status"):
        engine = session.branch_engine or session.swarm
        if engine is not None and hasattr(engine, "graph") and hasattr(engine, "ledger"):
            events = engine.graph.events_since(0)
            lines = [render_graph_ascii(events)]
            facts_text = engine.ledger.render_summary(1500)
            if facts_text:
                lines.append("\n事实账本：\n" + facts_text)
            renderer.info("\n".join(lines))
            return None
        from xsgent.agent.branch import load_branch_graph_offline, load_branch_signals_offline

        graph_data = load_branch_graph_offline(session_id=session.id)
        sig_data = load_branch_signals_offline(session_id=session.id)
        if graph_data["event_count"] == 0:
            renderer.info(
                "用法：/swarm [-n 人数] [--budget TOKENS] [--context clean|summary|fork] <目标>——"
                "以多分支协同预设启动 Trunk（默认 context=fork）；"
                "/swarm board 查看当前会话分支树与事实账本摘要。"
            )
        else:
            lines = [str(graph_data["ascii"])]
            if sig_data["facts"]:
                lines.append("\n事实账本：")
                for fact in sig_data["facts"][-10:]:
                    lines.append(f"- [{fact['key']}] (r{fact['revision']}) {fact['value']}")
            renderer.info("\n".join(lines))
        return None
    try:
        return parse_swarm_preset(argument)
    except ValueError as exc:
        renderer.error(str(exc))
        return None


def print_goal_status(session: Session, renderer: ChatRenderer) -> None:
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
        f"创建时间：{_format_goal_time(goal.created_at)}；"
        f"更新时间：{_format_goal_time(goal.updated_at)}"
    )


def _format_goal_time(value: str) -> str:
    return format_time(value)


def handle_goal_command(
    argument: str,
    *,
    session: Session,
    renderer: ChatRenderer,
    max_rounds: int,
) -> str | None:
    """处理 /goal 命令；返回要立即运行的提问文本（条件或续跑消息），否则 None。"""
    text = argument.strip()
    if not text:
        print_goal_status(session, renderer)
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

    from xsgent.agent.goal import split_goal_options

    try:
        objective, check, verify_mode = split_goal_options(text)
        goal = session.set_goal(objective, check_command=check, verify_mode=verify_mode)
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
        suffix = "，且须通过语义验收" if goal.verify_mode == "check-then-llm" else ""
        return f"{goal.objective}\n\n完成标准：命令 `{goal.check_command}` 退出码为 0{suffix}。"
    return goal.objective


def successor_session(store: SessionStore, root: Path, session: Session) -> Session:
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


async def handle_slash_command(
    command: str,
    *,
    settings: Settings,
    session: Session,
    store: SessionStore,
    root: Path,
    renderer: ChatRenderer,
    provider: SandboxProvider | None,
    extensions: ExtensionRuntime | None = None,
    llm_cls: LLMFactory | None = None,
) -> tuple[Session, bool]:
    """处理 /tools、/session、/clear、/exit 等命令，返回 (会话, 是否继续)。"""
    from xsgent import persona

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
        extra = extensions.commands if extensions is not None else None
        descriptions = commands.describe(extra)
        lines = ["命令："]
        for item in commands.names(extra):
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
        await handle_mcp_command(argument, mcp, renderer)
        return session, True

    if name == "/plugins":
        if argument.strip().lower() == "reload":
            if extensions is None:
                renderer.info("当前没有扩展运行时（未配置 MCP 或插件），无需重载。")
                return session, True
            report = extensions.reload(settings, root)
            if report.applied:
                renderer.info(f"扩展快照已重载：v{report.version}")
            else:
                renderer.info(
                    f"扩展重载失败，保留 v{report.version} 旧快照：{'；'.join(report.errors)}"
                )
            for message in report.notices:
                renderer.notice(message)
            return session, True
        print_plugins(extensions, renderer)
        return session, True

    if name == "/prompt":
        sub = argument.strip().lower()
        if not sub:
            renderer.info(system_prompt_preview(settings, session, root, provider, extensions))
        elif sub == "reload":
            session.clear_prompt_snapshots(reason="manual")
            renderer.info(
                "已清空本会话的系统提示词冻结快照；"
                "下一回合将重新读取 AGENTS.md、人设、环境与权限状态并重建前缀缓存。"
            )
        else:
            renderer.info(
                "用法：/prompt 查看当前系统提示词；/prompt reload 清空冻结快照并在下轮重新加载。"
            )
        return session, True

    if name in ("/checkpoints", "/rewind", "/history"):
        await asyncio.to_thread(git_state_command, name, argument, session, root, renderer)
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
        renderer.info(
            session_stats_text(settings, session, root, provider, extensions, argument=argument)
        )
        return session, True

    if name == "/compact":
        try:
            await compact_session_turn(settings, session, renderer, argument, llm_cls=llm_cls)
        except KeyboardInterrupt:
            renderer.info("已取消压缩。", style="yellow")
        return session, True

    if name == "/permission":
        state = session.permission
        if not argument:
            renderer.info(f"当前权限预设：{state.describe()}")
            renderer.info(f"沙箱模式：{state.sandbox.value}；审批策略：{state.approval.value}")
            renderer.info(f"沙箱后端：{sandbox_backend_text(provider)}")
            renderer.info(permission_limits_text(state, provider))
            available = [name for name in PRESETS if name != "auto" or settings.auto_review.enabled]
            preset_line = f"可选预设：{'、'.join(available)}"
            if not settings.auto_review.enabled and "auto" in PRESETS:
                preset_line += "（auto 需先启用 [auto_review] enabled = true）"
            renderer.info(preset_line)
            renderer.info(
                "隔离："
                + ("strict" if state.strict_isolation else "兼容写隔离（不保证禁网/读隔离）")
                + "；"
                + format_network_status(state, provider)
                + "；/permission strict-on|strict-off|network-allow|network-deny"
            )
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
        if argument == "auto" and not settings.auto_review.enabled:
            renderer.info(
                "auto 预设是实验性功能，需要先在配置文件启用 [auto_review] enabled = true。"
            )
            return session, True
        try:
            changed = session.set_permission(argument, propagate=False)
        except ValueError as exc:
            renderer.info(str(exc))
            return session, True
        if changed:
            updated, clamped = session.propagate_permission_to_children()
            extra = format_child_permission_notice(session, updated=updated, clamped=clamped)
            suffix = f"；{extra}" if extra else ""
            renderer.info(f"权限已切换为：{session.permission.describe()}{suffix}")
            if argument == "auto":
                renderer.warning(
                    "实验性 auto 预设：每个非只读工具调用由 LLM 评审"
                    "（low 放行 / medium 审批 / high 拒绝，评审器失败按 fail-closed 拒绝）。"
                )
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
            from xsgent.app.settings_cas import run_settings_cas_transaction

            run_settings_cas_transaction(
                lambda: persona.update_identity(key, getattr(session, key))
            )
        except (OSError, ValueError) as exc:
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
            lines = format_model_picker(settings, current)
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
                resolved = resolve_model_argument(settings, argument)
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
        renderer.info(f"沙箱后端：{sandbox_backend_text(provider)}")
        for tool in registry.list_tools():
            decision = decide_permission(state, tool_name=tool.name)
            renderer.info(f"  - {tool.name} [{labels[decision]}]：{tool.description}")
        from xsgent.agent.sleep_tool import SLEEP_TOOL_DESCRIPTION, SLEEP_TOOL_NAME

        renderer.info(f"  - {SLEEP_TOOL_NAME} [允许]：{SLEEP_TOOL_DESCRIPTION}")
        if session.depth == 0:
            from xsgent.agent.scheduler import SCHEDULE_TOOL_DESCRIPTION, SCHEDULE_TOOL_NAME

            sched_label = (
                "仅 list"
                if state.sandbox is SandboxMode.READ_ONLY
                else labels[PermissionDecision.ALLOW]
            )
            renderer.info(f"  - {SCHEDULE_TOOL_NAME} [{sched_label}]：{SCHEDULE_TOOL_DESCRIPTION}")
        if session.depth < settings.max_branch_depth:
            for schema in branch_tool_schemas(
                "trunk" if session.depth == 0 else "branch",
                depth=session.depth,
                max_branch_depth=settings.max_branch_depth,
                read_only=state.sandbox is SandboxMode.READ_ONLY,
            ):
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
                renderer.info(f"  - {tool.name} [{label}]：{first_line(tool.description)}")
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
        renderer.info(f"创建时间：{_format_goal_time(session.created_at)}")
        renderer.info(f"最新更新：{_format_goal_time(session.updated_at)}")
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
        renderer.info(f"沙箱后端：{sandbox_backend_text(provider)}")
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
        new_session = successor_session(store, root, session)  # 旧会话文件保留在磁盘上
        renderer.info(f"已开始新会话：{new_session.id}")
        return new_session, True

    renderer.info(f"未知命令：{name}；输入 /help 查看可用命令。")
    return session, True
