"""工具审批：审批结果、审批服务与终端应答者。

一次审批请求由 ApprovalService 发给应答者链，结果是封闭枚举：

- allowed-once：只授权当前这一次工具调用；
- allowed-session：允许，并记住规则（同一工具 / 命令前缀 / 升权目标），本会话后续直接放行；
- rejected：被拒绝；
- cancelled：请求被取消；
- unavailable：没有应答者、应答者异常或返回了非法值（fail-closed）。

``approval/policy == never`` 时不询问任何应答者，直接返回 rejected。
所有请求都按 request_id 配对写入 ``approval/asked`` / ``approval/decided``
审计事件（只记日志，不进入模型 transcript）。
"""

from __future__ import annotations

import asyncio  # 在后台线程里运行阻塞的终端确认
import contextlib  # contextlib.suppress：取消路径写审计失败时忽略
import json  # 解析/格式化模型给的 JSON 参数
import secrets  # 生成审批请求 id
from collections.abc import Sequence  # 应答者链
from dataclasses import dataclass  # 定义请求/结果对象
from enum import StrEnum  # 封闭结果枚举
from typing import Literal, Protocol  # 应答者接口

import click  # click.confirm：在终端询问 y/n

from xsgent.agent.permissions import ApprovalPolicy, SandboxMode  # 审批策略与升权目标
from xsgent.agent.session import Session, SessionError  # 审计事件写入会话日志
from xsgent.llm import ToolCall  # 工具调用的数据结构（format_tool_call 使用）


class ApprovalOutcome(StrEnum):
    """审批的封闭结果；只有 allowed-once 表示继续执行。"""

    ALLOWED_ONCE = "allowed-once"
    ALLOWED_SESSION = "allowed-session"  # 允许，并在本会话内记住同类调用（审批记忆）
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    UNAVAILABLE = "unavailable"


def _new_request_id() -> str:
    """每次审批请求一个独立 id，用来配对 asked / decided 审计事件。"""
    return f"apr_{secrets.token_hex(6)}"


def is_allowed(outcome: ApprovalOutcome) -> bool:
    """allowed-once 与 allowed-session 都表示放行本次调用。"""
    return outcome in (ApprovalOutcome.ALLOWED_ONCE, ApprovalOutcome.ALLOWED_SESSION)


# 命令前缀取到第几个词：git status / cmake --build 这类常见“程序 + 子命令”
_SUBCOMMAND_PROGRAMS = {
    "git",
    "cargo",
    "npm",
    "pnpm",
    "yarn",
    "uv",
    "pip",
    "docker",
    "kubectl",
    "go",
    "make",
    "cmake",
    "ctest",
    "meson",
    "ninja",
    "python",
    "python3",
    "pytest",
    "apt",
    "brew",
    "systemctl",
}


def command_prefix(command: str) -> str:
    """把一条 shell 命令归一成审批记忆用的前缀：程序名（+ 子命令）。

    含管道、重定向、命令替换、多条命令连接时返回空串：这类命令不做记忆，每次都问。
    """
    import shlex

    if any(token in command for token in ("|", ";", "&&", "||", "`", "$(", ">", "<", "\n")):
        return ""
    try:
        words = shlex.split(command)
    except ValueError:
        return ""
    # 跳过开头的环境变量赋值 FOO=1
    while words and "=" in words[0] and not words[0].startswith("-"):
        words = words[1:]
    if not words:
        return ""
    program = words[0].rsplit("/", 1)[-1]
    if program in _SUBCOMMAND_PROGRAMS and len(words) > 1 and not words[1].startswith("/"):
        return f"{program} {words[1]}"
    return program


def argv_command_prefix(argv: Sequence[str]) -> str:
    """根据实际 exec argv 提取前缀，不使用 shell 拆词或省略程序名。"""
    if not argv:
        return ""
    program = argv[0].replace("\\", "/").rsplit("/", 1)[-1]
    if program in _SUBCOMMAND_PROGRAMS and len(argv) > 1 and not argv[1].startswith("/"):
        return f"{program} {argv[1]}"
    return program


def command_call_prefix(arguments: str) -> str:
    """使用执行器采用的唯一命令表示；非法、歧义输入没有可记忆的审批规则。"""
    from xsgent.agent.tools import validate_run_command_payload

    try:
        args = validate_run_command_payload(arguments)
    except ValueError:
        return ""
    if args.argv is not None:
        return argv_command_prefix(args.argv)
    return command_prefix(args.command or "")


def approval_rule_for(
    tool_name: str, arguments: str, requested_mode: SandboxMode | None
) -> str | None:
    """为一次调用生成审批记忆规则；返回 None 表示这类调用不提供“始终允许”。

    规则格式：``工具名[@升权目标][:命令前缀]``，例如 ``run_command@danger-full-access:git push``。
    """
    target = f"@{requested_mode.value}" if requested_mode is not None else ""
    if tool_name == "run_command":
        prefix = command_call_prefix(arguments)
        return f"run_command{target}:{prefix}" if prefix else None
    if tool_name == "ssh_exec":
        from xsgent.agent.ssh_tool import parse_ssh_target
        from xsgent.agent.tools import ToolError

        try:
            parsed = json.loads(arguments or "{}")
            host = parsed.get("host", "")
            port = parsed.get("port")
        except (json.JSONDecodeError, AttributeError):
            return None
        if not isinstance(host, str):
            return None
        if port is not None and (isinstance(port, bool) or not isinstance(port, int)):
            return None
        try:
            target_host, target_port = parse_ssh_target(host, port)
        except ToolError:
            return None
        if target_port is None:
            return f"ssh_exec{target}:{target_host}"
        user, sep, addr = target_host.rpartition("@")
        rule_host = (
            f"{user}{sep}[{addr}]:{target_port}" if ":" in addr else f"{target_host}:{target_port}"
        )
        return f"ssh_exec{target}:{rule_host}"
    return f"{tool_name}{target}"


def write_grant_rule_for(
    tool_name: str, arguments: str, requested_roots: tuple[str, ...]
) -> str | None:
    """为作用域化目录写授权生成会话级审批记忆规则（设计 0025 Phase 3）。

    规则格式：``工具名@roots(<排序后目录列表>)[:命令前缀]``；
    ``run_command`` 绑定命令前缀，防止放行某目录后任意命令都绕过审批。
    """
    if not requested_roots:
        return None
    roots_key = ",".join(sorted(set(requested_roots)))
    if tool_name == "run_command":
        prefix = command_call_prefix(arguments)
        return f"run_command@roots({roots_key}):{prefix}" if prefix else None
    return f"{tool_name}@roots({roots_key})"


@dataclass(frozen=True)
class ApprovalRequest:
    """一次只读的同进程权限询问。"""

    request_id: str
    session_id: str
    tool_name: str
    call_id: str | None = None
    agent: str = "main"
    reason: str | None = None
    display_reason: str | None = None
    requested_mode: SandboxMode | None = None  # 升权目标；普通审批为 None
    requested_roots: tuple[str, ...] = ()  # 申请开放的单次可写目录（设计 0025）
    grant_kind: Literal["mode", "roots"] | None = None  # 升权类型：整档或目录授权
    rule: str | None = None  # 可记住的审批规则；None 表示不提供“本会话始终允许”


class ApprovalResponder(Protocol):
    """应答者：返回结果表示接管；返回 None 表示不负责，继续下一个。"""

    async def __call__(self, request: ApprovalRequest) -> ApprovalOutcome | None: ...


def format_tool_call(call: ToolCall, max_chars: int = 800) -> str:
    """把工具调用整理成便于人阅读的一行文本；参数太长时截断显示。"""
    try:
        parsed = json.loads(call.arguments or "{}")  # JSON 字符串 → Python 对象
        # 重新序列化成紧凑文本，中文不转义，方便直接看
        args_text = json.dumps(parsed, ensure_ascii=False)
    except json.JSONDecodeError:
        # 模型偶尔给出不合法 JSON；没关系，原样显示，后面校验会报错
        args_text = call.arguments
    if len(args_text) > max_chars:  # 防止把整篇文件内容都打印出来
        args_text = args_text[:max_chars] + "…（参数较长，显示已截断）"
    return f"{call.name} {args_text}"


class ApprovalService:
    """按会话策略分发审批请求，并写入成对的审计事件。"""

    def __init__(
        self,
        session: Session,
        responders: Sequence[ApprovalResponder] = (),
        *,
        _dispatch_lock: asyncio.Lock | None = None,
    ) -> None:
        self._session = session
        self._responders = list(responders)
        self._turn_open = False  # 只有 Agent 回合打开时才允许审批
        # 同一个委派树共用分发锁：并发子代理同时请求审批时一次只弹一个提示
        self._dispatch_lock = _dispatch_lock if _dispatch_lock is not None else asyncio.Lock()

    def child(self, session: Session) -> ApprovalService:
        """为子会话创建独立回合窗口、共用应答者与分发锁的审批服务。"""
        return ApprovalService(
            session,
            responders=self._responders,
            _dispatch_lock=self._dispatch_lock,
        )

    def begin_turn(self) -> None:
        """Agent 回合开始：打开审批窗口。"""
        self._turn_open = True

    def end_turn(self) -> None:
        """Agent 回合结束：关闭审批窗口。"""
        self._turn_open = False

    def create_request(
        self,
        *,
        tool_name: str,
        call_id: str | None = None,
        reason: str | None = None,
        display_reason: str | None = None,
        requested_mode: SandboxMode | None = None,
        requested_roots: tuple[str, ...] = (),
        grant_kind: Literal["mode", "roots"] | None = None,
        session_id: str | None = None,
        agent: str = "main",
        rule: str | None = None,
    ) -> ApprovalRequest:
        """构造一条带新 request_id 的审批请求。"""
        resolved_kind = grant_kind
        if resolved_kind is None:
            if requested_roots:
                resolved_kind = "roots"
            elif requested_mode is not None:
                resolved_kind = "mode"
        return ApprovalRequest(
            request_id=_new_request_id(),
            session_id=session_id if session_id is not None else self._session.id,
            tool_name=tool_name,
            call_id=call_id,
            agent=agent,
            reason=reason,
            display_reason=display_reason,
            requested_mode=requested_mode,
            requested_roots=requested_roots,
            grant_kind=resolved_kind,
            rule=rule,
        )

    def _append_audit(self, event: dict[str, object]) -> None:
        """写一条审计事件；写入失败时让调用方按 fail-closed 处理。"""
        self._session.append_audit_event(event)

    def _decide_event(self, request: ApprovalRequest, outcome: ApprovalOutcome) -> None:
        """写审批结果事件。"""
        self._append_audit(
            {
                "type": "approval/decided",
                "request_id": request.request_id,
                "outcome": outcome.value,
            }
        )

    def record_rule_denied(
        self, request: ApprovalRequest, *, reason: str = "permission_rule_deny"
    ) -> ApprovalOutcome:
        """权限规则 deny 直接拒绝：不弹窗，写配对审计事件（不可被 trust/记忆覆盖）。"""
        asked: dict[str, object] = {
            "type": "approval/asked",
            "request_id": request.request_id,
            "call_id": request.call_id,
            "tool": request.tool_name,
            "agent": request.agent,
            "reason": reason,
        }
        if request.requested_mode is not None:
            asked["requested_mode"] = request.requested_mode.value
        if request.requested_roots:
            asked["writable_roots"] = list(request.requested_roots)
        with contextlib.suppress(SessionError):
            self._append_audit(asked)
            self._append_audit(
                {
                    "type": "approval/decided",
                    "request_id": request.request_id,
                    "outcome": ApprovalOutcome.REJECTED.value,
                    "reason": reason,
                }
            )
        return ApprovalOutcome.REJECTED

    async def request(
        self, request: ApprovalRequest, *, ignore_memory: bool = False
    ) -> ApprovalOutcome:
        """处理一次审批请求，返回封闭结果。

        ``ignore_memory=True`` 时跳过本会话审批记忆（权限规则 ``ask`` 用于强制逐次确认）。
        """
        if not self._turn_open:
            # 回合没有打开：拒绝且不写事件（没有可配对的审计边界）
            return ApprovalOutcome.UNAVAILABLE

        asked: dict[str, object] = {
            "type": "approval/asked",
            "request_id": request.request_id,
            "call_id": request.call_id,
            "tool": request.tool_name,
            "agent": request.agent,
            "reason": request.reason,
        }
        if request.requested_mode is not None:
            asked["requested_mode"] = request.requested_mode.value
        if request.requested_roots:
            asked["writable_roots"] = list(request.requested_roots)
        remembered = (
            not ignore_memory
            and request.rule is not None
            and request.rule in self._session.approval_rules
            and self._session.permission.approval is not ApprovalPolicy.NEVER
        )
        if remembered:
            asked["rule"] = request.rule
        try:
            self._append_audit(asked)
        except SessionError:
            # 审计写不进去就不能分发审批，也不能返回允许
            return ApprovalOutcome.UNAVAILABLE

        outcome: ApprovalOutcome | None = None
        if remembered:
            # 审批记忆命中：不打扰用户，直接放行（审计里记为 allowed-session）
            try:
                self._decide_event(request, ApprovalOutcome.ALLOWED_SESSION)
            except SessionError:
                return ApprovalOutcome.UNAVAILABLE
            return ApprovalOutcome.ALLOWED_SESSION
        try:
            if self._session.permission.approval is ApprovalPolicy.NEVER:
                # 策略在应答者分发之前生效，后来的应答者也无法绕过
                outcome = ApprovalOutcome.REJECTED
            else:
                async with self._dispatch_lock:  # 同一棵树一次只发一个审批请求
                    for responder in self._responders:
                        try:
                            result = await responder(request)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            outcome = ApprovalOutcome.UNAVAILABLE
                            break
                        if result is None:
                            continue  # 这个应答者不负责，继续后面的
                        if isinstance(result, ApprovalOutcome):
                            outcome = result
                        else:
                            outcome = ApprovalOutcome.UNAVAILABLE  # 非法返回值
                        break
                    if outcome is None:
                        outcome = ApprovalOutcome.UNAVAILABLE
        except asyncio.CancelledError:
            # 取消也要留下配对记录，然后继续向上传播取消
            with contextlib.suppress(SessionError):
                self._decide_event(request, ApprovalOutcome.CANCELLED)
            raise

        try:
            self._decide_event(request, outcome)
        except SessionError:
            # 失败时只影响“允许”：写不下决定就不能放行
            if is_allowed(outcome):
                return ApprovalOutcome.UNAVAILABLE
        if outcome is ApprovalOutcome.ALLOWED_SESSION:
            if request.rule is None:
                outcome = ApprovalOutcome.ALLOWED_ONCE  # 没有可记的规则：只放行这一次
            else:
                # 记不住只影响以后，本次仍然放行
                with contextlib.suppress(SessionError):
                    self._session.add_approval_rule(request.rule)
        return outcome


def terminal_responder() -> ApprovalResponder:
    """返回终端应答者：在后台线程里显示 y/n 提示，默认拒绝。"""

    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        # 子代理的审批请求带来源标签，避免用户不知道是谁在申请
        source = f"[{request.agent}] " if request.agent not in ("", "main") else ""
        prompt = f"{source}允许执行 {request.tool_name}？"
        if request.requested_mode is None and request.display_reason:
            prompt = f"{source}{request.display_reason}。{prompt}"
        if request.requested_roots:
            reason = request.display_reason or request.reason or "未说明理由"
            roots_text = "、".join(request.requested_roots)
            prompt = f"{source}申请为本次调用开放写入目录：{roots_text}（{reason}）。{prompt}"
        elif request.requested_mode is not None:
            reason = request.display_reason or request.reason or "未说明理由"
            prompt = (
                f"{source}申请将 {request.tool_name} 的权限提升到 "
                f"{request.requested_mode.value}：{reason}。{prompt}"
            )
        if request.rule is None:
            try:
                approved = await asyncio.to_thread(click.confirm, prompt, default=False)
            except (click.Abort, EOFError, OSError):
                # 标准输入关闭或不是可交互终端：没有可用的审批通道
                return ApprovalOutcome.UNAVAILABLE
            except KeyboardInterrupt:
                return ApprovalOutcome.CANCELLED
            return ApprovalOutcome.ALLOWED_ONCE if approved else ApprovalOutcome.REJECTED
        prompt += f"（y 允许一次 / a 本会话始终允许「{request.rule}」 / n 拒绝）"
        try:
            answer = await asyncio.to_thread(
                click.prompt,
                prompt,
                default="n",
                type=click.Choice(["y", "a", "n"], case_sensitive=False),
                show_choices=False,
            )
        except (click.Abort, EOFError, OSError):
            return ApprovalOutcome.UNAVAILABLE
        except KeyboardInterrupt:
            return ApprovalOutcome.CANCELLED
        return {
            "y": ApprovalOutcome.ALLOWED_ONCE,
            "a": ApprovalOutcome.ALLOWED_SESSION,
        }.get(str(answer).lower(), ApprovalOutcome.REJECTED)

    return respond
