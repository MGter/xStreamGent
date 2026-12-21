"""工具审批：审批结果、审批服务与终端应答者。

一次审批请求由 ApprovalService 发给应答者链，结果是封闭枚举：

- allowed-once：只授权当前这一次工具调用；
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
from typing import Protocol  # 应答者接口

import click  # click.confirm：在终端询问 y/n

from xsgent.agent.permissions import ApprovalPolicy, SandboxMode  # 审批策略与升权目标
from xsgent.agent.session import Session, SessionError  # 审计事件写入会话日志
from xsgent.llm import ToolCall  # 工具调用的数据结构（format_tool_call 使用）


class ApprovalOutcome(StrEnum):
    """审批的封闭结果；只有 allowed-once 表示继续执行。"""

    ALLOWED_ONCE = "allowed-once"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    UNAVAILABLE = "unavailable"


def _new_request_id() -> str:
    """每次审批请求一个独立 id，用来配对 asked / decided 审计事件。"""
    return f"apr_{secrets.token_hex(6)}"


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
        session_id: str | None = None,
        agent: str = "main",
    ) -> ApprovalRequest:
        """构造一条带新 request_id 的审批请求。"""
        return ApprovalRequest(
            request_id=_new_request_id(),
            session_id=session_id if session_id is not None else self._session.id,
            tool_name=tool_name,
            call_id=call_id,
            agent=agent,
            reason=reason,
            display_reason=display_reason,
            requested_mode=requested_mode,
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

    async def request(self, request: ApprovalRequest) -> ApprovalOutcome:
        """处理一次审批请求，返回封闭结果。"""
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
        try:
            self._append_audit(asked)
        except SessionError:
            # 审计写不进去就不能分发审批，也不能返回允许
            return ApprovalOutcome.UNAVAILABLE

        outcome: ApprovalOutcome | None = None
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
            if outcome is ApprovalOutcome.ALLOWED_ONCE:
                return ApprovalOutcome.UNAVAILABLE
        return outcome


def terminal_responder() -> ApprovalResponder:
    """返回终端应答者：在后台线程里显示 y/n 提示，默认拒绝。"""

    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        # 子代理的审批请求带来源标签，避免用户不知道是谁在申请
        source = f"[{request.agent}] " if request.agent not in ("", "main") else ""
        prompt = f"{source}允许执行 {request.tool_name}？"
        if request.requested_mode is None and request.display_reason:
            prompt = f"{source}{request.display_reason}。{prompt}"
        if request.requested_mode is not None:
            reason = request.display_reason or request.reason or "未说明理由"
            prompt = (
                f"{source}申请将 {request.tool_name} 的权限提升到 "
                f"{request.requested_mode.value}：{reason}。{prompt}"
            )
        try:
            approved = await asyncio.to_thread(click.confirm, prompt, default=False)
        except (click.Abort, EOFError, OSError):
            # 标准输入关闭或不是可交互终端：没有可用的审批通道
            return ApprovalOutcome.UNAVAILABLE
        except KeyboardInterrupt:
            return ApprovalOutcome.CANCELLED
        if approved:
            return ApprovalOutcome.ALLOWED_ONCE
        return ApprovalOutcome.REJECTED

    return respond
