"""后台命令（H7）：``run_command(background=true)`` 启动，``command_output`` 读输出，
``command_kill`` 结束。

适合开发服务器、长时间编译/测试、``tail -f`` 一类不会自己结束的命令：调用立即返回 job id，
输出持续收集在内存环形缓冲里（只保留最近 MAX_BUFFER_LINES 行，另全量写到临时文件），
模型可随时读取增量或等待一段时间看新输出。进程沿用 run_command 的沙箱包装。
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import shutil
import tempfile
import time
import weakref
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, Field

MAX_BUFFER_LINES = 5000
MAX_JOBS = 32
MAX_READ_CHARS = 30_000


@dataclass
class Job:
    id: str
    command: str
    proc: asyncio.subprocess.Process
    log_path: Path
    description: str = ""
    started: float = field(default_factory=time.monotonic)
    lines: deque[tuple[int, str]] = field(default_factory=lambda: deque(maxlen=MAX_BUFFER_LINES))
    total: int = 0  # 收到的总行数（行号从 1 开始）
    reader: asyncio.Task[None] | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    killed_by_user: bool = False
    on_exit: Callable[[Job], None] | None = None
    timeout: float | None = None
    timed_out: bool = False
    timeout_task: asyncio.Task[None] | None = None
    session_id: str | None = None

    @property
    def returncode(self) -> int | None:
        return self.proc.returncode

    @property
    def label(self) -> str:
        """优先显示任务描述，未填写时回退到命令原文。"""
        return self.description.strip() or self.command

    def status(self) -> str:
        elapsed = time.monotonic() - self.started
        if self.returncode is None:
            state = "运行中"
        elif self.timed_out:
            state = f"已退出（退出码 {self.returncode}，超时终止）"
        else:
            state = f"已退出（退出码 {self.returncode}）"
        if self.description.strip():
            return (
                f"{self.id} {state}，{elapsed:.0f}s，{self.total} 行输出："
                f"{self.description.strip()}（{self.command}）"
            )
        return f"{self.id} {state}，{elapsed:.0f}s，{self.total} 行输出：{self.command}"

    def payload(self) -> dict[str, object]:
        """供界面展示的结构化后台任务摘要。"""
        return {
            "id": self.id,
            "description": self.description.strip(),
            "label": self.label,
            "command": self.command,
            "running": self.returncode is None,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "elapsed": round(time.monotonic() - self.started, 1),
            "lines": self.total,
        }


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self._seq = 0
        self._dir = Path(tempfile.mkdtemp(prefix="xsgent-jobs-"))
        self._finalizer = weakref.finalize(self, shutil.rmtree, self._dir, ignore_errors=True)

    def _ensure_dir(self) -> Path:
        self._dir.mkdir(parents=True, exist_ok=True)
        return self._dir

    async def start(
        self,
        command: str,
        proc: asyncio.subprocess.Process,
        *,
        description: str = "",
        on_exit: Callable[[Job], None] | None = None,
        timeout: float | None = None,
        session_id: str | None = None,
    ) -> Job:
        running = [job for job in self.jobs.values() if job.returncode is None]
        if len(running) >= MAX_JOBS:
            from xsgent.agent.tools import terminate_process_tree

            await terminate_process_tree(proc)
            with contextlib.suppress(ProcessLookupError, TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5)
            raise RuntimeError(f"后台命令已达上限 {MAX_JOBS}，先用 command_kill 结束一些")
        self._seq += 1
        job_id = f"job-{self._seq}"
        job = Job(
            job_id,
            command,
            proc,
            self._ensure_dir() / f"{job_id}.log",
            description=description.strip(),
            on_exit=on_exit,
            timeout=timeout,
            session_id=session_id,
        )
        job.reader = asyncio.create_task(self._pump(job), name=f"xsgent:{job_id}")
        self.jobs[job_id] = job
        if timeout is not None and timeout > 0:
            job.timeout_task = asyncio.create_task(
                self._enforce_timeout(job), name=f"xsgent:{job_id}:timeout"
            )
        return job

    def list_jobs(self) -> list[dict[str, object]]:
        """返回已转入后台的任务列表（优先显示 description）。"""
        return [job.payload() for job in self.jobs.values()]

    async def _pump(self, job: Job) -> None:
        async def read(stream: asyncio.StreamReader | None, prefix: str) -> None:
            if stream is None:
                return
            with job.log_path.open("a", encoding="utf-8") as log:
                while True:
                    raw = await stream.readline()
                    if not raw:
                        return
                    text = prefix + raw.decode("utf-8", "replace").rstrip("\n")
                    job.total += 1
                    job.lines.append((job.total, text))
                    log.write(text + "\n")
                    log.flush()
                    job.changed.set()

        try:
            await asyncio.gather(
                read(job.proc.stdout, ""),
                read(job.proc.stderr, "[stderr] "),
            )
            await job.proc.wait()
        finally:
            # 仅在进程确实退出后停止计时器并注销冻结 PID 跟踪
            if job.returncode is not None:
                from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

                if job.proc.pid is not None:
                    DEFAULT_FREEZE_REGISTRY.unregister_pid(job.session_id, job.proc.pid)
                await self._stop_timeout_task(job)
        job.changed.set()
        if job.on_exit is not None:
            with contextlib.suppress(Exception):
                job.on_exit(job)

    async def _stop_timeout_task(self, job: Job) -> None:
        """进程已结束时取消尚未触发的超时守候任务。"""
        task = job.timeout_task
        if task is None or task is asyncio.current_task() or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _enforce_timeout(self, job: Job) -> None:
        """后台任务超时：标记 timed_out 并终止整棵进程树（沿用 run_command 的超时语义）。"""
        if job.timeout is None or job.timeout <= 0:
            return
        try:
            await asyncio.sleep(job.timeout)
        except asyncio.CancelledError:
            return
        if job.returncode is not None or job.killed_by_user:
            return
        job.timed_out = True
        from xsgent.agent.tools import terminate_process_tree  # 复用进程树终止逻辑

        with contextlib.suppress(Exception):
            await terminate_process_tree(job.proc)

    def get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            known = ", ".join(self.jobs) or "无"
            raise KeyError(f"没有后台命令 {job_id}（现有：{known}）")
        return job

    async def output(self, job_id: str, *, since: int, wait: float, tail: int) -> str:
        job = self.get(job_id)
        if wait > 0 and job.returncode is None and job.total <= since:
            job.changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(job.changed.wait(), timeout=wait)
        lines = [(n, text) for n, text in job.lines if n > since]
        dropped = ""
        if since == 0 and lines and lines[0][0] > 1:
            dropped = f"（更早的 {lines[0][0] - 1} 行只在日志文件 {job.log_path}）\n"
        if tail and len(lines) > tail:
            dropped += f"（省略 {len(lines) - tail} 行，只显示最后 {tail} 行）\n"
            lines = lines[-tail:]
        body = "\n".join(f"{n:>6}\t{text}" for n, text in lines)[-MAX_READ_CHARS:]
        hint = f"\n下次增量读取传 since={job.total}" if job.returncode is None else ""
        return f"{job.status()}\n{dropped}{body or '（没有新输出）'}{hint}"

    async def kill(self, job_id: str) -> str:
        job = self.get(job_id)
        if job.returncode is None:
            from xsgent.agent.tools import terminate_process_tree  # 复用进程树终止逻辑

            job.killed_by_user = True
            await self._stop_timeout_task(job)
            await terminate_process_tree(job.proc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(job.proc.wait(), timeout=5)
        return job.status()

    def summary(self) -> str:
        if not self.jobs:
            return "没有后台命令。"
        return "\n".join(job.status() for job in self.jobs.values())

    def cleanup(self, *, remove_all: bool = False) -> None:
        """清理已结束任务（或全部任务）的日志文件；目录变空或全清时移除临时目录。"""
        for job_id, job in list(self.jobs.items()):
            if remove_all or job.returncode is not None:
                with contextlib.suppress(OSError):
                    job.log_path.unlink(missing_ok=True)
                if remove_all:
                    self.jobs.pop(job_id, None)
        if remove_all or not any(job.returncode is None for job in self.jobs.values()):
            shutil.rmtree(self._dir, ignore_errors=True)

    async def close(self) -> None:
        for job in list(self.jobs.values()):
            if job.returncode is None:
                with contextlib.suppress(Exception):
                    await self.kill(job.id)
            if job.reader is not None and not job.reader.done():
                try:
                    await asyncio.wait_for(asyncio.shield(job.reader), timeout=2)
                except (TimeoutError, Exception):
                    job.reader.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await job.reader
        self.cleanup(remove_all=True)

    async def aclose(self) -> None:
        """异步关闭并清理全部后台任务与临时目录。"""
        await self.close()


JOBS = JobManager()


def _atexit_cleanup_jobs() -> None:
    """进程退出时兜底清理后台任务临时目录。"""
    JOBS.cleanup(remove_all=False)
    shutil.rmtree(JOBS._dir, ignore_errors=True)


atexit.register(_atexit_cleanup_jobs)


class CommandOutputArgs(BaseModel):
    job_id: str
    since: int = Field(default=0, description="只返回行号大于 since 的输出（增量读取）")
    wait_seconds: float = Field(
        default=0, description="没有新输出时最多等多少秒（≤120），适合等服务启动或编译推进"
    )
    tail: int = Field(default=200, description="最多返回最后多少行")


class CommandKillArgs(BaseModel):
    job_id: str
