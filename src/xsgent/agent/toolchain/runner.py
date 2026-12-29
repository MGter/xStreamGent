"""公共执行层：权限/沙箱包装、超时终止、输出解码与版本探测。

适配器不自己起进程；所有检查统一经这里执行，沿用 ``run_command`` 的沙箱策略与
进程组终止思路，但没有 shell 拼接（argv 数组直接执行）。超时、工具缺失、权限拒绝
都以结构化 :class:`RawExecution` 返回，由上层转换为 ``execution-result-v2``。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import (
    ConfinedArgv,
    ConfinedFailure,
    SandboxUnavailable,
    classify_failure,
    require_strict_capabilities,
)
from xsgent.agent.tools import ToolContext, read_process_streams_bounded, restore_windows_labels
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
    cancelled: bool = False


class CheckRunner(Protocol):
    """可注入的执行器协议：真实实现走沙箱子进程，测试可注入确定性 fake。"""

    async def run(self, spec: ExecSpec, context: ToolContext) -> RawExecution:
        """执行一次检查并返回结构化原始结果。"""
        ...

    async def probe_version(
        self, name: str, prefix: Sequence[str], context: ToolContext
    ) -> str | None:
        """探测工具版本，用于基线可比性标识。"""
        ...


def _spawn_options() -> dict[str, object]:
    """子进程独立进程组参数（便于超时整组终止）。"""
    if IS_WINDOWS:
        return hidden_window_kwargs(new_process_group=True)
    return {"start_new_session": True}


def _windows_oem_encoding() -> str:
    from xsgent.agent.text_codec import windows_oem_encoding

    return windows_oem_encoding()


def _decode(data: bytes | None) -> str:
    """把子进程输出解码成文本；委托 process_runtime 统一处理。"""
    from xsgent.agent.process_runtime import decode_process_output

    return decode_process_output(data, is_windows=IS_WINDOWS, oem_encoding_fn=_windows_oem_encoding)


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    """超时后终止命令及其子进程；委托 process_runtime 统一处理。"""
    from xsgent.agent.process_runtime import terminate_process_tree

    await terminate_process_tree(proc, is_windows=IS_WINDOWS)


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
        if policy.strict_isolation:
            try:
                backend = context.provider.describe() if context.provider is not None else None
                require_strict_capabilities(policy, backend)
            except SandboxUnavailable as exc:
                raw.denied = True
                raw.error = str(exc)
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

        from xsgent.agent.process_environment import build_launcher_env, build_target_env

        env_result = build_target_env(
            profile="toolchain",
            env_tmp_dir=policy.env_tmp_dir,
            strict_home=bool(getattr(policy, "strict_isolation", False)),
            private_home=policy.env_tmp_dir if getattr(policy, "strict_isolation", False) else None,
            is_windows=IS_WINDOWS,
        )
        common: dict[str, object] = {
            "cwd": context.root,
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": build_launcher_env()
            if policy.strict_isolation and not IS_WINDOWS
            else env_result.env,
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
            raw_stdout, raw_stderr, truncated = await read_process_streams_bounded(
                proc, timeout=spec.timeout_seconds
            )
        except TimeoutError:
            await _terminate_process_tree(proc)
            with contextlib.suppress(ProcessLookupError, TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5)
            raw.timed_out = True
            raw.duration_ms = int((time.monotonic() - started) * 1000)
            return raw
        except BaseException:
            await _terminate_process_tree(proc)
            with contextlib.suppress(ProcessLookupError, TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5)
            raise
        finally:
            if IS_WINDOWS and confined is not None and proc.returncode is not None:
                restore_windows_labels(context)

        raw.stdout = _decode(raw_stdout)
        raw.stderr = _decode(raw_stderr)
        raw.exit_code = proc.returncode if proc.returncode is not None else 1
        raw.duration_ms = int((time.monotonic() - started) * 1000)
        if truncated:
            raw.error = "检查输出已截断，无法确认完整结果"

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

    async def probe_version(
        self, name: str, prefix: Sequence[str], context: ToolContext
    ) -> str | None:
        """版本探测与正式检查走同一受控执行路径；失败仅表示版本未知。"""
        if not prefix:
            return None
        raw = await self.run(
            ExecSpec(f"{name}:version", name, [*prefix, "--version"], 10.0), context
        )
        if raw.exit_code != 0 or raw.error or raw.denied or raw.timed_out or raw.missing:
            return None
        text = raw.stdout.strip() or raw.stderr.strip()
        return text.splitlines()[0].strip()[:120] if text else None
