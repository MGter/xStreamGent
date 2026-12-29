"""ssh_exec 工具：执行远端 SSH 命令并自动复用 ControlMaster 连接。

针对“在本地工作区临时连接多台设备排查”的场景（不同于 ``--remote`` 把整个工作区映射到单一远端）：
- 默认开启非交互 ``BatchMode=yes``、``-T``、``-n``（stdin 接 ``/dev/null``，防止远端后台进程挂死）与
  ``ConnectTimeout``，避免模型每次重复手写长串 SSH 参数或自建 askpass wrapper；
- POSIX 非只读模式下自动启用 ``ControlMaster=auto`` / ``ControlPersist``（socket 放在私有临时目录
  ``0o700``），显著降低高频多轮 SSH 排查的握手延迟；
- ``workspace-write`` 模式下默认把 ``UserKnownHostsFile`` 指到私有临时目录，
  避免写 ``~/.ssh/known_hosts`` 被沙箱拒绝；``read-only`` 下使用 ``/dev/null`` 并关闭连接复用；
- 继续经过 OS 沙箱后端（``danger-full-access`` 除外），并支持按次申请升权与按 host 记忆审批规则。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.sandbox_linux import (
    ConfinedArgv,
    ConfinedFailure,
    SandboxMode,
    SandboxUnavailable,
    classify_failure,
)
from xsgent.agent.tools import (
    IS_WINDOWS,
    MAX_COMMAND_TIMEOUT_SECONDS,
    Tool,
    ToolContext,
    ToolError,
    ToolRegistry,
    combine_output,
    compact_command_output,
    decode_process_output,
    escalation_hint,
    read_process_streams_bounded,
    restore_windows_labels,
    spawn_options,
    terminate_process_tree,
)

SSH_DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 8
DEFAULT_CONTROL_PERSIST_SECONDS = 300
_HOST_RE = re.compile(r"^[A-Za-z0-9._:@\[\]-]+$")

StrictHostKeyMode = Literal["accept-new", "yes", "no"]


class SshExecArgs(BaseModel):
    """在远端主机上通过 SSH 执行一条命令（自动复用连接）。"""

    host: str = Field(
        description=(
            "远端目标，支持 'root@192.0.2.20'、'user@host:2222'、"
            "'ssh://user@host:2222'、'user@[ipv6]:2222' 或 SSH config 别名"
        )
    )
    command: str = Field(description="要在远端执行的 shell 命令")
    port: int | None = Field(
        default=None, ge=1, le=65535, description="SSH 端口；默认 22 或 config"
    )
    connect_timeout: int = Field(
        default=DEFAULT_CONNECT_TIMEOUT_SECONDS,
        ge=1,
        le=60,
        description=f"建连超时（秒）；默认 {DEFAULT_CONNECT_TIMEOUT_SECONDS}",
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        le=MAX_COMMAND_TIMEOUT_SECONDS,
        description=(
            f"单次命令超时（秒）；未填时默认 {SSH_DEFAULT_TIMEOUT_SECONDS:g}，"
            f"最长 {MAX_COMMAND_TIMEOUT_SECONDS:g}"
        ),
    )
    strict_host_key: StrictHostKeyMode = Field(
        default="accept-new",
        description="StrictHostKeyChecking 策略；默认 accept-new",
    )
    known_hosts_file: str | None = Field(
        default=None,
        description="自定义 UserKnownHostsFile（可选；默认在沙箱模式下使用私有临时文件）",
    )
    control_persist_seconds: int = Field(
        default=DEFAULT_CONTROL_PERSIST_SECONDS,
        ge=0,
        le=3600,
        description="POSIX 下 ControlMaster 连接复用保持秒数（0 表示关闭）；默认 300",
    )
    sandbox_permissions: SandboxMode | None = Field(
        default=None,
        description="一次性升权目标；需与 justification 同时提供",
    )
    justification: str | None = Field(
        default=None,
        description="申请一次性升权的简短理由；需与 sandbox_permissions 同时提供",
    )


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not (1 <= port <= 65535):
        raise ToolError(f"SSH 端口不合法：{port!r}（范围应为 1-65535）")
    return port


def parse_ssh_target(raw_host: str, port: int | None = None) -> tuple[str, int | None]:
    """解析并校验 SSH 目标与端口。

    支持 ``host``、``user@host``、``host:port``、``user@host:port``、
    ``[ipv6]:port``、``user@[ipv6]:port`` 与 ``ssh://[user@]host[:port][/]``，
    同时兼容裸 IPv6（如 ``::1``、``user@fe80::1``）。
    若 ``host`` 内嵌端口与 ``port`` 参数同时存在且不一致，抛出 ``ToolError``。
    """
    cleaned = raw_host.strip()
    if not cleaned:
        raise ToolError("host 不能为空")
    if port is not None:
        port = _validate_port(port)

    if cleaned.startswith("ssh://"):
        body = cleaned[len("ssh://") :]
        if body.endswith("/"):
            body = body[:-1]
        if not body or "/" in body or "?" in body or "#" in body:
            raise ToolError(f"host 格式不合法：{raw_host!r}")
        cleaned = body

    if cleaned.startswith("-"):
        raise ToolError(f"host 不能以 '-' 开头：{raw_host!r}")
    if not _HOST_RE.fullmatch(cleaned):
        raise ToolError(
            f"host 含非法字符：{raw_host!r}"
            "（只允许主机名、IP、user@host[:port] 或 ssh://user@host[:port]）"
        )

    user_prefix = ""
    host_part = cleaned
    if "@" in cleaned:
        user, _, host_part = cleaned.rpartition("@")
        if not user or "@" in user or not host_part or user.startswith("-"):
            raise ToolError(f"host 格式不合法：{raw_host!r}")
        user_prefix = f"{user}@"

    if host_part.startswith("-"):
        raise ToolError(f"host 不能以 '-' 开头：{raw_host!r}")

    parsed_port: int | None = None
    if host_part.startswith("["):
        end = host_part.find("]")
        if end == -1:
            raise ToolError(f"IPv6 地址缺少 ']'：{raw_host!r}")
        addr = host_part[1:end]
        rest = host_part[end + 1 :]
        if not addr or ":" not in addr:
            raise ToolError(f"IPv6 地址不合法：{raw_host!r}")
        if rest:
            if not rest.startswith(":") or not rest[1:].isascii() or not rest[1:].isdigit():
                raise ToolError(f"host 端口格式不合法：{raw_host!r}")
            parsed_port = _validate_port(int(rest[1:]))
        host_part = addr
    elif host_part.count(":") == 1:
        addr, _, port_text = host_part.partition(":")
        if not addr or not port_text or not port_text.isascii() or not port_text.isdigit():
            raise ToolError(f"host 端口格式不合法：{raw_host!r}")
        parsed_port = _validate_port(int(port_text))
        host_part = addr

    if not host_part:
        raise ToolError(f"host 不能为空：{raw_host!r}")

    if parsed_port is not None and port is not None and parsed_port != port:
        raise ToolError(f"host 中的端口（{parsed_port}）与 port 参数（{port}）不一致")
    effective_port = parsed_port if parsed_port is not None else port
    return f"{user_prefix}{host_part}", effective_port


def validate_ssh_host(host: str) -> str:
    """校验 SSH 目标（去除内嵌端口/协议前缀），防止选项注入或空白字符。"""
    normalized, _ = parse_ssh_target(host)
    return normalized


def _ssh_state_dir() -> Path | None:
    """返回存放 ControlMaster socket 与临时 known_hosts 的私有目录（0o700）。"""
    if IS_WINDOWS:
        return None
    uid = os.getuid()  # pyright: ignore[reportAttributeAccessIssue]
    path = Path(tempfile.gettempdir()) / f"xsgent-ssh-{uid}"
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        stat = path.lstat()
        if not path.is_dir() or path.is_symlink() or stat.st_uid != uid:
            return None
        if stat.st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        return None
    return path


def _build_ssh_argv(
    args: SshExecArgs,
    context: ToolContext,
    *,
    ssh_bin: str,
    state_dir: Path | None,
) -> list[str]:
    """构建非交互、带连接复用与安全隔离的 ssh 参数列表。"""
    host, port = parse_ssh_target(args.host, args.port)
    policy = context.effective_policy
    argv = [
        ssh_bin,
        "-T",
        "-n",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={args.connect_timeout}",
        "-o",
        f"StrictHostKeyChecking={args.strict_host_key}",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
    ]
    if port is not None:
        argv += ["-p", str(port)]

    if args.known_hosts_file is not None:
        resolved = context.resolve_path(args.known_hosts_file)
        argv += ["-o", f"UserKnownHostsFile={resolved}"]
    elif policy.mode is SandboxMode.READ_ONLY:
        argv += ["-o", f"UserKnownHostsFile={os.devnull}"]
    elif policy.mode is SandboxMode.WORKSPACE_WRITE and state_dir is not None:
        argv += ["-o", f"UserKnownHostsFile={state_dir / 'known_hosts'}"]

    if (
        not IS_WINDOWS
        and args.control_persist_seconds > 0
        and policy.mode is not SandboxMode.READ_ONLY
        and state_dir is not None
    ):
        argv += [
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPersist={args.control_persist_seconds}",
            "-o",
            f"ControlPath={state_dir / 'cm-%C'}",
        ]

    argv += ["--", host, args.command]
    return argv


async def _spawn_ssh(exec_argv: list[str], context: ToolContext) -> asyncio.subprocess.Process:
    from xsgent.agent.process_environment import build_launcher_env

    common: dict[str, Any] = {
        "cwd": context.root,
        "env": build_launcher_env(profile="ssh_launcher"),
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        **spawn_options(),
    }
    return await asyncio.create_subprocess_exec(*exec_argv, **common)


async def _ssh_exec(args: SshExecArgs, context: ToolContext, timeout: float) -> str:
    from xsgent.agent.telemetry import ReasonCode, ToolStatus

    if not args.command.strip():
        raise ToolError("command 不能为空")

    ssh_bin = shutil.which("ssh")
    if ssh_bin is None:
        hint = (
            "（Windows 可在“可选功能”中安装 OpenSSH 客户端，或安装 Git for Windows 并加入 PATH）"
            if IS_WINDOWS
            else "（请安装 openssh-client 并确认 ssh 在 PATH 中）"
        )
        raise ToolError(f"未在 PATH 中找到 ssh 可执行文件{hint}")

    host, port = parse_ssh_target(args.host, args.port)
    policy = context.effective_policy
    meta = context.telemetry
    port_prefix = f"-p {port} " if port is not None else ""
    display_cmd = f"ssh {port_prefix}{host} -- {args.command}"
    cmd = meta.ensure_cmd(display_cmd, timeout_seconds=timeout) if meta is not None else None
    if cmd is not None:
        cmd.sandbox_mode = policy.mode.value
        cmd.escalated = args.sandbox_permissions is not None

    state_dir = None if policy.mode is SandboxMode.READ_ONLY else _ssh_state_dir()
    raw_argv = _build_ssh_argv(args, context, ssh_bin=ssh_bin, state_dir=state_dir)

    confined: ConfinedArgv | None = None
    exec_argv = raw_argv
    if policy.mode is not SandboxMode.DANGER_FULL_ACCESS:
        provider = context.provider
        if provider is None:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.SANDBOX_UNAVAILABLE
            raise ToolError(
                f"[sandbox: unavailable under {policy.mode.value}] "
                "没有可用的沙箱后端（bwrap/Landlock/Windows ACL），ssh_exec 未执行。"
                + escalation_hint(policy.mode, tool_name="ssh_exec")
            )
        try:
            confined = provider.confine(raw_argv, policy)
        except SandboxUnavailable as exc:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.SANDBOX_UNAVAILABLE
            raise ToolError(
                f"[sandbox: unavailable under {policy.mode.value}] {exc}。"
                + escalation_hint(policy.mode, tool_name="ssh_exec")
            ) from exc
        exec_argv = confined.argv

    try:
        proc = await _spawn_ssh(exec_argv, context)
    except OSError as exc:
        if meta is not None:
            meta.status = ToolStatus.FAILED
            meta.reason_code = ReasonCode.TOOL_EXCEPTION
        raise ToolError(f"无法启动 ssh：{exc}") from exc

    try:
        raw_stdout, raw_stderr, truncated = await read_process_streams_bounded(
            proc, timeout=timeout
        )
    except TimeoutError as exc:
        await terminate_process_tree(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
        if IS_WINDOWS and context.provider is not None:
            restore_windows_labels(context)
        if cmd is not None:
            cmd.timed_out = True
        if meta is not None:
            meta.status = ToolStatus.TIMEOUT
            meta.reason_code = ReasonCode.COMMAND_TIMEOUT
        raise ToolError(f"ssh 命令执行超时（{timeout:g} 秒），已终止") from exc

    except BaseException:
        await terminate_process_tree(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
        if IS_WINDOWS and context.provider is not None:
            restore_windows_labels(context)
        raise

    stdout = decode_process_output(raw_stdout)
    stderr = decode_process_output(raw_stderr)
    combined = combine_output(stdout, stderr)
    output = await asyncio.to_thread(compact_command_output, combined, args.command, context)
    returncode = proc.returncode if proc.returncode is not None else 1
    if cmd is not None:
        cmd.exit_code = returncode

    if returncode != 0 and confined is not None:
        detail_text = combined if IS_WINDOWS else stderr
        failure = classify_failure(confined, returncode, detail_text)
        if failure is ConfinedFailure.RUNNER_FAILURE:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.SANDBOX_RUNNER_FAILURE
            detail = stderr.strip() or f"退出码 {returncode}"
            raise ToolError(f"沙箱启动失败，ssh_exec 未执行：{detail}")
        if failure is ConfinedFailure.DENIED:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.SANDBOX_DENIED
            raise ToolError(
                f"[sandbox: command-write-denied under {policy.mode.value}] "
                f"退出码：{returncode}\n{output}\n"
                + escalation_hint(policy.mode, tool_name="ssh_exec")
            )

    if returncode != 0 and meta is not None:
        meta.status = ToolStatus.FAILED
        meta.reason_code = ReasonCode.NONZERO_EXIT

    if truncated:
        output += "\n[输出已截断，远端结果不完整]"
        if returncode == 0 and meta is not None:
            meta.status = ToolStatus.UNKNOWN
            meta.reason_code = ReasonCode.REMOTE_UNSTRUCTURED

    if output:
        return f"退出码：{returncode}\n{output}"
    return f"退出码：{returncode}（无输出）"


def register_ssh_tool(
    registry: ToolRegistry,
    *,
    command_timeout: float = SSH_DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """把 ssh_exec 注册进工具表。"""

    async def ssh_exec_handler(args: SshExecArgs, context: ToolContext) -> str:
        effective = args.timeout_seconds if args.timeout_seconds is not None else command_timeout
        return await _ssh_exec(args, context, effective)

    registry.register(
        Tool(
            name="ssh_exec",
            description=(
                "在远端主机上通过 SSH 执行命令，内置 BatchMode=yes、ConnectTimeout、-T/-n "
                "与 ControlMaster 连接复用（POSIX 非只读模式）。"
                "临时连多台机器排查时优先用它，而不是在 run_command 里手写长串 "
                "ssh 参数或 askpass wrapper。"
                f"默认超过 {command_timeout:g} 秒会被终止"
                f"（可通过 timeout_seconds 调整，最长 {MAX_COMMAND_TIMEOUT_SECONDS:g} 秒）。"
            ),
            args_model=SshExecArgs,
            handler=ssh_exec_handler,
        )
    )
