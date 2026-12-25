"""交互式提问：提问结果、提问服务与终端应答者（设计 0019 Phase 1）。

与审批服务对称但独立，不复用 ``ApprovalService``：一次提问由
``AskService`` 发给应答者链，结果是封闭枚举：

- answered：用户从给定选项里选中一个（按宿主生成的 option id 回传）；
- custom：用户给出自定义文本回答（去首尾空白、限长）；
- skipped：用户跳过这个问题；
- cancelled：用户取消或回合被中断；
- unavailable：回合未打开、没有应答者、应答者异常或返回了非法值。

所有请求都按 request_id 配对写入 ``ask/asked`` / ``ask/decided`` 审计事件
（只进会话审计，不进入模型 transcript）；审计写入失败只记日志，不影响提问分发。
"""

from __future__ import annotations

import asyncio  # 在后台线程里运行阻塞的终端提问
import contextlib  # contextlib.suppress：取消路径写审计失败时忽略
import logging  # 审计写失败只记日志，不影响提问
import secrets  # 生成提问请求 id
import time  # 单调时钟计算等待耗时
from collections.abc import Sequence  # 应答者链
from dataclasses import dataclass  # 定义请求/选项/结果对象
from enum import StrEnum  # 封闭结果枚举
from typing import Protocol  # 应答者接口

import click  # click.echo / click.prompt：在终端显示题面与读取回答

from xsgent.agent.session import Session, SessionError  # 审计事件写入会话日志

_log = logging.getLogger(__name__)

MAX_CUSTOM_CHARS = 500  # 自定义回答最多保留的字符数


class AskOutcome(StrEnum):
    """提问的封闭结果。"""

    ANSWERED = "answered"
    CUSTOM = "custom"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    UNAVAILABLE = "unavailable"


def _new_request_id() -> str:
    """每次提问请求一个独立 id，用来配对 asked / decided 审计事件。"""
    return f"ask_{secrets.token_hex(6)}"


@dataclass(frozen=True)
class AskOption:
    """一个可选答案；id 由宿主按序生成，不信任模型输入。"""

    id: str
    label: str
    description: str = ""
    recommended: bool = False


@dataclass(frozen=True)
class AskRequest:
    """一次阻塞式提问请求。"""

    request_id: str
    session_id: str
    call_id: str | None = None
    agent: str = "main"
    header: str = ""
    question: str = ""
    options: tuple[AskOption, ...] = ()
    allow_custom: bool = True
    allow_skip: bool = True


@dataclass(frozen=True)
class AskResponse:
    """应答者返回的结果。"""

    outcome: AskOutcome
    option_id: str | None = None
    text: str = ""


class AskResponder(Protocol):
    """应答者：返回结果表示接管；返回 None 表示不负责，继续下一个。"""

    async def __call__(self, request: AskRequest) -> AskResponse | None: ...


def normalize_response(request: AskRequest, response: object) -> AskResponse | None:
    """校验并规范化应答者返回值；非法值返回 None（调用方按 unavailable 处理）。"""
    if not isinstance(response, AskResponse):
        return None
    outcome = response.outcome
    if outcome is AskOutcome.ANSWERED:
        if response.option_id not in {option.id for option in request.options}:
            return None
        return AskResponse(AskOutcome.ANSWERED, option_id=response.option_id)
    if outcome is AskOutcome.CUSTOM:
        if not request.allow_custom:
            return None
        text = response.text.strip()
        if not text:
            return None
        return AskResponse(AskOutcome.CUSTOM, text=text[:MAX_CUSTOM_CHARS])
    if outcome is AskOutcome.SKIPPED:
        if not request.allow_skip:
            return None
        return AskResponse(AskOutcome.SKIPPED)
    if outcome is AskOutcome.CANCELLED or outcome is AskOutcome.UNAVAILABLE:
        return AskResponse(outcome)
    return None


class AskService:
    """按回合窗口分发提问请求，并写入成对的审计事件。"""

    def __init__(
        self,
        session: Session,
        responders: Sequence[AskResponder] = (),
        *,
        _dispatch_lock: asyncio.Lock | None = None,
    ) -> None:
        self._session = session
        self._responders = list(responders)
        self._turn_open = False  # 只有 Agent 回合打开时才允许提问
        # 同一个委派树共用分发锁：并发请求提问时一次只弹一个
        self._dispatch_lock = _dispatch_lock if _dispatch_lock is not None else asyncio.Lock()

    def child(self, session: Session) -> AskService:
        """为子会话创建独立回合窗口、共用应答者与分发锁的提问服务。"""
        return AskService(
            session,
            responders=self._responders,
            _dispatch_lock=self._dispatch_lock,
        )

    def begin_turn(self) -> None:
        """Agent 回合开始：打开提问窗口。"""
        self._turn_open = True

    def end_turn(self) -> None:
        """Agent 回合结束：关闭提问窗口。"""
        self._turn_open = False

    def create_request(
        self,
        *,
        call_id: str | None = None,
        agent: str = "main",
        header: str = "",
        question: str = "",
        options: Sequence[AskOption] = (),
        allow_custom: bool = True,
        allow_skip: bool = True,
        session_id: str | None = None,
    ) -> AskRequest:
        """构造一条带新 request_id 的提问请求。"""
        return AskRequest(
            request_id=_new_request_id(),
            session_id=session_id if session_id is not None else self._session.id,
            call_id=call_id,
            agent=agent,
            header=header,
            question=question,
            options=tuple(options),
            allow_custom=allow_custom,
            allow_skip=allow_skip,
        )

    def _append_audit(self, event: dict[str, object]) -> None:
        self._session.append_audit_event(event)

    @staticmethod
    def _recommended_id(request: AskRequest) -> str | None:
        return next((option.id for option in request.options if option.recommended), None)

    def _decided_event(
        self,
        request: AskRequest,
        response: AskResponse,
        *,
        wait_ms: int,
    ) -> dict[str, object]:
        """构造 ask/decided 审计事件，记录是否采纳推荐项与等待耗时。"""
        selected = next(
            (option for option in request.options if option.id == response.option_id),
            None,
        )
        return {
            "type": "ask/decided",
            "request_id": request.request_id,
            "outcome": response.outcome.value,
            "option_id": response.option_id if response.outcome is AskOutcome.ANSWERED else None,
            "is_custom": response.outcome is AskOutcome.CUSTOM,
            "recommended_taken": bool(
                response.outcome is AskOutcome.ANSWERED
                and selected is not None
                and selected.recommended
            ),
            "wait_ms": max(0, wait_ms),
        }

    async def request(self, request: AskRequest) -> AskResponse:
        """处理一次提问请求，返回规范化后的结果。"""
        if not self._turn_open:
            # 回合没有打开：直接不可用且不写事件（没有可配对的审计边界）
            return AskResponse(AskOutcome.UNAVAILABLE)

        asked: dict[str, object] = {
            "type": "ask/asked",
            "request_id": request.request_id,
            "call_id": request.call_id,
            "agent": request.agent,
            "header": request.header,
            "question": request.question,
            "options": [
                {
                    "id": option.id,
                    "label": option.label,
                    "description": option.description,
                    "recommended": option.recommended,
                }
                for option in request.options
            ],
            "recommended_id": self._recommended_id(request),
        }
        try:
            self._append_audit(asked)
        except SessionError:
            # 提问不是放行权限：审计写不下只记日志，不影响分发
            _log.warning("写入 ask/asked 审计失败：%s", request.request_id, exc_info=True)

        started = time.monotonic()
        try:
            async with self._dispatch_lock:  # 同一棵树一次只发一个提问请求
                response = await self._dispatch(request)
        except asyncio.CancelledError:
            # 取消也要留下配对记录，然后继续向上传播取消
            wait_ms = max(0, round((time.monotonic() - started) * 1000))
            with contextlib.suppress(SessionError):
                self._append_audit(
                    self._decided_event(
                        request,
                        AskResponse(AskOutcome.CANCELLED),
                        wait_ms=wait_ms,
                    )
                )
            raise

        wait_ms = max(0, round((time.monotonic() - started) * 1000))
        try:
            self._append_audit(self._decided_event(request, response, wait_ms=wait_ms))
        except SessionError:
            _log.warning("写入 ask/decided 审计失败：%s", request.request_id, exc_info=True)
        return response

    async def _dispatch(self, request: AskRequest) -> AskResponse:
        """在分发锁内依次询问应答者；无结果或异常统一视为 unavailable。"""
        for responder in self._responders:
            try:
                result = await responder(request)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception("提问应答者异常：%s", request.request_id)
                return AskResponse(AskOutcome.UNAVAILABLE)
            if result is None:
                continue  # 这个应答者不负责，继续后面的
            normalized = normalize_response(request, result)
            if normalized is None:
                return AskResponse(AskOutcome.UNAVAILABLE)
            return normalized
        return AskResponse(AskOutcome.UNAVAILABLE)


def terminal_ask_responder() -> AskResponder:
    """返回真 TTY 行模式的终端应答者：编号选项、自定义回答与跳过。"""

    async def respond(request: AskRequest) -> AskResponse:
        def ask_sync() -> AskResponse:
            if request.header:
                click.echo(f"【{request.header}】")
            if request.question:
                click.echo(request.question)
            for index, option in enumerate(request.options, start=1):
                recommended = "（推荐）" if option.recommended else ""
                description = f" — {option.description}" if option.description else ""
                click.echo(f"  {index}. {option.label}{recommended}{description}")
            default_option = next(
                (option for option in request.options if option.recommended), None
            )
            hints = ["输入选项编号"]
            if default_option is not None:
                hints.append("直接回车选择推荐项")
            if request.allow_custom:
                hints.append("o 自定义回答")
            if request.allow_skip:
                hints.append("s 跳过")
            prompt = "（" + " / ".join(hints) + "）"
            while True:
                answer = str(
                    click.prompt(prompt, default="", show_default=False) or ""
                ).strip()
                lowered = answer.lower()
                if not answer:
                    if default_option is not None:
                        return AskResponse(AskOutcome.ANSWERED, option_id=default_option.id)
                    click.echo("请选择一个选项。")
                    continue
                if lowered == "o" and request.allow_custom:
                    custom = click.prompt("自定义回答", default="", show_default=False)
                    text = str(custom or "").strip()
                    if text:
                        return AskResponse(AskOutcome.CUSTOM, text=text[:MAX_CUSTOM_CHARS])
                    click.echo("自定义回答不能为空。")
                    continue
                if lowered == "s" and request.allow_skip:
                    return AskResponse(AskOutcome.SKIPPED)
                if answer.isdigit():
                    index = int(answer)
                    if 1 <= index <= len(request.options):
                        return AskResponse(
                            AskOutcome.ANSWERED,
                            option_id=request.options[index - 1].id,
                        )
                click.echo("输入无效，请重新选择。")

        try:
            return await asyncio.to_thread(ask_sync)
        except KeyboardInterrupt:
            return AskResponse(AskOutcome.CANCELLED)
        except click.Abort as exc:
            # click.prompt 捕获 Ctrl+C 会 raise click.Abort() from None，
            # 此时 __context__ 仍是 KeyboardInterrupt
            if isinstance(exc.__context__, KeyboardInterrupt):
                return AskResponse(AskOutcome.CANCELLED)
            return AskResponse(AskOutcome.UNAVAILABLE)
        except (EOFError, OSError):
            # 标准输入关闭或不是可交互终端：没有可用的提问通道
            return AskResponse(AskOutcome.UNAVAILABLE)

    return respond
