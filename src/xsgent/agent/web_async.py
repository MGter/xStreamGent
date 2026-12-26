"""异步网页检索与抓取回注管理器（设计 0021 §2.8 层 2，Phase D）。

提供单会话在飞并发上限、后台执行快照隔离、失败必回注、跨回合 ``request_id``
隔离、回合收尾等待守卫与取消清理能力。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from xsgent.agent.branch.models import InboxEnvelope
from xsgent.agent.tools import ToolError, bind_user_prompt, bind_web_digest
from xsgent.agent.web_common import EXTERNAL_WEB_CONTENT_NOTICE, EXTERNAL_WEB_FETCH_NOTICE

DEFAULT_WEB_ASYNC_MAX_INFLIGHT = 3

WebAsyncKind = Literal["web_search", "web_fetch"]


@dataclass(frozen=True)
class WebAsyncOutcome:
    """后台网页任务执行成功后的结果载荷。"""

    text: str
    spill_ref: str | None = None


@dataclass(frozen=True)
class WebAsyncJob:
    """单个在飞异步网页任务的元数据。"""

    job_id: str
    kind: WebAsyncKind
    summary: str
    request_id: str | None
    owner_branch_id: str
    task: asyncio.Task[None]
    created_at: float


@dataclass(frozen=True)
class WebAsyncContext:
    """经 ContextVar 注入到 ``ToolContext.web_async`` 的绑定对象。"""

    manager: WebAsyncManager
    request_id: str | None = None
    owner_branch_id: str = "trunk"


def _notice_for_kind(kind: WebAsyncKind) -> str:
    return EXTERNAL_WEB_FETCH_NOTICE if kind == "web_fetch" else EXTERNAL_WEB_CONTENT_NOTICE


def _format_success_envelope_text(
    *,
    job_id: str,
    kind: WebAsyncKind,
    summary: str,
    outcome: WebAsyncOutcome,
) -> str:
    notice = _notice_for_kind(kind)
    ref_line = f"ref={outcome.spill_ref}" if outcome.spill_ref else "ref=none"
    lines = [
        f"job_id={job_id} | status=completed | {summary}",
        ref_line,
    ]
    body = outcome.text.strip()
    if notice not in body:
        lines.append(notice)
    if body:
        lines.append("")
        lines.append(body)
    return "\n".join(lines)


def _format_failure_envelope_text(
    *,
    job_id: str,
    kind: WebAsyncKind,
    summary: str,
    reason: str,
    spill_ref: str | None = None,
) -> str:
    notice = _notice_for_kind(kind)
    cleaned_reason = reason.strip() or "未知错误"
    ref_line = f"ref={spill_ref}" if spill_ref else "ref=none"
    return "\n".join(
        [
            f"job_id={job_id} | status=failed | {summary}",
            ref_line,
            notice,
            f"失败原因：{cleaned_reason}",
        ]
    )


class WebAsyncManager:
    """管理单会话/单执行体的后台网页搜索与抓取任务。

    五条硬边界：
    1. 回合收尾守卫：主循环在准备结束回合时检查 :meth:`has_inflight` 并调用 :meth:`wait_all`；
    2. 归属路由：结果统一经 ``deliver`` 投递给发起方自身信箱，子分支绝不污染 Trunk；
    3. 失败必回注 + 跨回合隔离：除 ``CancelledError`` 外任何异常均投递失败信封；
       信封携带提交时的 ``request_id`` 供消费侧丢弃过期回合结果；
    4. 独立信封类型：统一使用 ``InboxEnvelope(kind="web_result")``，携带 ``job_id``、
       请求摘要、``ref=out-N`` 与不可信外部内容标记；
    5. 并发上限：在 :meth:`submit` 内同步原子校验 ``max_inflight``，超限立即抛中文 ``ToolError``。
    """

    def __init__(
        self,
        *,
        deliver: Callable[[InboxEnvelope], None],
        max_inflight: int = DEFAULT_WEB_ASYNC_MAX_INFLIGHT,
        next_envelope_id: Callable[[], str] | None = None,
        on_notice: Callable[[str], None] | None = None,
        owner_branch_id: str = "trunk",
    ) -> None:
        self._deliver = deliver
        self._max_inflight = max(1, max_inflight)
        self._next_envelope_id = next_envelope_id
        self._on_notice = on_notice
        self._owner_branch_id = owner_branch_id
        self._job_seq = 0
        self._env_seq = 0
        self._jobs: dict[str, WebAsyncJob] = {}

    @property
    def max_inflight(self) -> int:
        return self._max_inflight

    @property
    def inflight_count(self) -> int:
        return len(self._jobs)

    @property
    def owner_branch_id(self) -> str:
        return self._owner_branch_id

    def has_inflight(self, *, request_id: str | None = None) -> bool:
        if request_id is None:
            return bool(self._jobs)
        return any(job.request_id == request_id for job in self._jobs.values())

    def inflight_jobs(self) -> tuple[WebAsyncJob, ...]:
        return tuple(self._jobs.values())

    def _allocate_job_id(self) -> str:
        self._job_seq += 1
        return f"web-{self._job_seq}"

    def _allocate_envelope_id(self) -> str:
        if self._next_envelope_id is not None:
            with contextlib.suppress(Exception):
                return self._next_envelope_id()
        self._env_seq += 1
        return f"webenv-{self._env_seq}"

    def _deliver_safe(self, env: InboxEnvelope) -> None:
        try:
            self._deliver(env)
        except Exception as exc:
            if self._on_notice is not None:
                with contextlib.suppress(Exception):
                    self._on_notice(f"异步网页结果投递失败（{env.sender}）：{exc}")

    def submit(
        self,
        runner: Callable[[], Awaitable[WebAsyncOutcome | str]],
        *,
        kind: WebAsyncKind,
        summary: str,
        request_id: str | None = None,
        owner_branch_id: str | None = None,
        user_prompt: str | None = None,
        web_digest: Any | None = None,
        max_inflight: int | None = None,
    ) -> str:
        """同步原子检查并发上限并启动后台任务，立即返回 ``job_id``（如 ``web-1``）。"""
        limit = max(1, max_inflight) if max_inflight is not None else self._max_inflight
        if len(self._jobs) >= limit:
            raise ToolError(
                f"当前会话在飞的异步网页任务已达上限（{limit}），"
                "请等待已有任务完成后再发起新的 wait=false 请求。"
            )
        job_id = self._allocate_job_id()
        effective_owner = owner_branch_id or self._owner_branch_id
        clean_summary = " ".join(summary.split()).strip() or kind
        snap_prompt = user_prompt
        snap_digest = web_digest

        async def _run_job() -> None:
            try:
                # 显式恢复提交时的上下文快照，不受发起方 ContextVar 退出影响
                with bind_user_prompt(snap_prompt), bind_web_digest(snap_digest):
                    raw_outcome = await runner()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = str(exc).strip() or type(exc).__name__
                text = _format_failure_envelope_text(
                    job_id=job_id,
                    kind=kind,
                    summary=clean_summary,
                    reason=reason,
                )
                env = InboxEnvelope(
                    id=self._allocate_envelope_id(),
                    kind="web_result",
                    sender=job_id,
                    text=text,
                    urgency="soft",
                    wake=False,
                    request_id=request_id,
                )
                self._deliver_safe(env)
            else:
                outcome = (
                    raw_outcome
                    if isinstance(raw_outcome, WebAsyncOutcome)
                    else WebAsyncOutcome(text=str(raw_outcome))
                )
                text = _format_success_envelope_text(
                    job_id=job_id,
                    kind=kind,
                    summary=clean_summary,
                    outcome=outcome,
                )
                env = InboxEnvelope(
                    id=self._allocate_envelope_id(),
                    kind="web_result",
                    sender=job_id,
                    text=text,
                    urgency="soft",
                    wake=False,
                    request_id=request_id,
                )
                self._deliver_safe(env)
            finally:
                self._jobs.pop(job_id, None)

        task = asyncio.create_task(_run_job(), name=f"xsgent-web-async-{job_id}")
        self._jobs[job_id] = WebAsyncJob(
            job_id=job_id,
            kind=kind,
            summary=clean_summary,
            request_id=request_id,
            owner_branch_id=effective_owner,
            task=task,
            created_at=time.monotonic(),
        )
        return job_id

    async def wait_all(self, *, timeout: float | None = None) -> None:
        """等待当前所有在飞的异步网页任务结算（取消会直接向外传播）。"""
        tasks = [job.task for job in self._jobs.values() if not job.task.done()]
        if not tasks:
            return
        coro = asyncio.gather(*tasks, return_exceptions=True)
        if timeout is not None:
            await asyncio.wait_for(coro, timeout=timeout)
        else:
            await coro

    def cancel_all(self) -> int:
        """同步取消所有在飞异步网页任务，返回被取消的任务数。"""
        cancelled = 0
        for job in tuple(self._jobs.values()):
            if not job.task.done():
                job.task.cancel()
                cancelled += 1
        return cancelled

    async def aclose(self) -> None:
        """取消并等待全部在飞任务结束，释放槽位。"""
        tasks = [job.task for job in tuple(self._jobs.values()) if not job.task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._jobs.clear()
