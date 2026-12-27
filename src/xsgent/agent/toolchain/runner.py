"""公共执行层：权限/沙箱包装、超时终止、输出解码与版本探测。

适配器不自己起进程；所有检查统一经这里执行，沿用 ``run_command`` 的沙箱策略与
进程组终止思路，但没有 shell 拼接（argv 数组直接执行）。超时、工具缺失、权限拒绝
都以结构化 :class:`RawExecution` 返回，由上层转换为 ``execution-result-v2``。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import (
    ConfinedArgv,
    ConfinedFailure,
    SandboxUnavailable,
    classify_failure,
)
from xsgent.agent.tools import ToolContext
from xsgent.winconsole import hidden_window_kwargs

IS_WINDOWS = os.name == "nt"


@dataclass(frozen=True)
class ExecSpec:
    """一次受控检查执行请求。"""

    name: str
    source: str
    argv: list[str]
    timeout_seconds: float


@dataclass
class RawExecution:
    """执行层返回的原始结果，供适配器解析与证据留底。"""

    argv: list[str] = field(default_factory=list)
    cwd: str = ""
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    missing: bool = False
    denied: bool = False
    error: str | None = None
    duration_ms: int = 0


class CheckRunner(Protocol):
    """可注入的执行器协议：真实实现走沙箱子进程，测试可注入确定性 fake。"""

    async def run(self, spec: ExecSpec, context: ToolContext) -> RawExecution:
        """执行一次检查并返回结构化原始结果。"""
        ...

    async def probe_version(self, name: str, prefix: Sequence[str], root: Path) -> str | None:
        """探测工具版本，用于基线可比性标识。"""
        ...


def _spawn_options() -> dict[str, object]:
    """子进程独立进程组参数（便于超时整组终止）。"""
    if IS_WINDOWS:
        return hidden_window_kwargs(new_process_group=True)
    return {"start_new_session": True}


def _windows_oem_encoding() -> str:
    import ctypes

    kernel32 = ctypes.windll.kernel32  # pyright: ignore[reportAttributeAccessIssue]
    return f"cp{kernel32.GetOEMCP()}"


def _decode(data: bytes | None) -> str:
    """把子进程输出解码成文本；Windows 先试 UTF-8，失败再回退 OEM 代码页。"""
    if not data:
        return ""
    if IS_WINDOWS:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode(_windows_oem_encoding(), errors="replace")
    return data.decode("utf-8", errors="replace")


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    """超时后终止命令及其子进程；进程已退出时忽略。"""
    if IS_WINDOWS:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(proc.pid),
                "/T",
                "/F",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                **hidden_window_kwargs(),
            )
            await asyncio.wait_for(killer.wait(), timeout=5)
        except (OSError, TimeoutError):
            pass
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)


class SandboxedRunner:
    """默认执行器：经当前权限/沙箱策略运行 argv，并控制超时。"""

    async def run(self, spec: ExecSpec, context: ToolContext) -> RawExecution:
        policy = context.effective_policy
        raw = RawExecution(argv=list(spec.argv), cwd=str(context.root))
        started = time.monotonic()
        confined: ConfinedArgv | None = None
        exec_argv = list(spec.argv)
        if not exec_argv:
            raw.missing = True
            raw.error = "执行参数为空"
            return raw
        if policy.mode is not SandboxMode.DANGER_FULL_ACCESS:
            provider = context.provider
            if provider is None:
                raw.denied = True
                raw.error = (
                    f"[sandbox: unavailable under {policy.mode.value}] "
                    "没有可用的沙箱后端，检查未执行。"
                )
                return raw
            try:
                confined = provider.confine(exec_argv, policy)
            except SandboxUnavailable as exc:
                raw.denied = True
                raw.error = f"[sandbox: unavailable under {policy.mode.value}] {exc}"
                return raw
            exec_argv = list(confined.argv)

        common: dict[str, object] = {
            "cwd": context.root,
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            **_spawn_options(),
        }
        try:
            proc = await asyncio.create_subprocess_exec(*exec_argv, **common)  # type: ignore[arg-type]
        except FileNotFoundError as exc:
            raw.missing = True
            raw.error = f"未找到可执行文件：{exec_argv[0]}（{exc}）"
            raw.duration_ms = int((time.monotonic() - started) * 1000)
            return raw
        except OSError as exc:
            raw.error = f"无法启动检查命令：{exc}"
            raw.duration_ms = int((time.monotonic() - started) * 1000)
            return raw

        try:
            raw_stdout, raw_stderr = await asyncio.wait_for(
                proc.communicate(), timeout=spec.timeout_seconds
            )
        except TimeoutError:
            await _terminate_process_tree(proc)
            await proc.wait()
            raw.timed_out = True
            raw.duration_ms = int((time.monotonic() - started) * 1000)
            return raw
        except BaseException:
            await _terminate_process_tree(proc)
            with contextlib.suppress(ProcessLookupError, TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5)
            raise

        raw.stdout = _decode(raw_stdout)
        raw.stderr = _decode(raw_stderr)
        raw.exit_code = proc.returncode if proc.returncode is not None else 1
        raw.duration_ms = int((time.monotonic() - started) * 1000)

        if raw.exit_code != 0 and confined is not None:
            detail_text = raw.stderr if not IS_WINDOWS else f"{raw.stdout}\n{raw.stderr}"
            failure = classify_failure(confined, raw.exit_code, detail_text)
            if failure is ConfinedFailure.RUNNER_FAILURE:
                raw.error = f"沙箱启动失败，检查未执行：{raw.stderr.strip() or raw.exit_code}"
                raw.exit_code = None
            elif failure is ConfinedFailure.DENIED:
                raw.denied = True
                raw.error = (
                    f"[sandbox: command-write-denied under {policy.mode.value}] "
                    f"退出码：{raw.exit_code}"
                )
        return raw

    async def probe_version(self, name: str, prefix: Sequence[str], root: Path) -> str | None:
        """运行 ``<tool> --version`` 获取版本字符串，失败返回 None。"""
        del name
        if not prefix:
            return None
        argv = [*prefix, "--version"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=root,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **_spawn_options(),  # type: ignore[arg-type]
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        except (OSError, TimeoutError):
            return None
        if proc.returncode != 0:
            return None
        text = _decode(stdout).strip() or _decode(stderr).strip()
        if not text:
            return None
        return text.splitlines()[0].strip()[:120]
