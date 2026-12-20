"""工具注册表与内置工具。

模型不直接碰文件系统或 shell，而是返回“我想调用某个工具”的请求。
这里负责：
1. 描述工具有哪些参数（生成 JSON Schema 发给模型）；
2. 校验模型给的参数；
3. 真正执行工具，并把结果（或错误）变成文本回传给模型。

阶段 2 起，工具按逐调用策略（沙箱模式 + provider）执行：

- ``write_file`` 由路径 fence 约束，工作区内写入不再逐次审批；
- ``run_command`` 必须经过 provider 包装，没有可用后端时 fail-closed；
- 升权参数由 Agent 循环校验并审批，工具层只消费最终的策略。

跨平台说明：POSIX 用 ``bash -c`` 与进程组杀命令；Windows 用 ``cmd.exe /c`` 与
``taskkill /T`` 杀进程树，沙箱后端为受限令牌 + Low 完整性 + NTFS ACL + Job Object
（仅限制写，读与网络不隔离，enforcement 为 partial）。
"""

from __future__ import annotations

import asyncio  # 异步执行 shell 命令、等待超时
import contextlib  # contextlib.suppress：忽略指定的异常
import os  # 平台判断与发送进程组信号
import signal  # SIGKILL 信号（仅 POSIX）
import subprocess  # CREATE_NEW_PROCESS_GROUP 常量（仅 Windows）
from collections.abc import Awaitable, Callable  # 处理函数的类型标注
from dataclasses import dataclass, replace  # 定义简单的数据类
from pathlib import Path  # 文件路径
from typing import Any  # 任意类型

# ChatCompletionToolParam 是 OpenAI SDK 里 tools 参数每一项的类型
from openai.types.chat import ChatCompletionToolParam
from pydantic import BaseModel, Field, ValidationError  # 参数校验

from xsgent.agent.permissions import SandboxMode  # 沙箱模式
from xsgent.agent.sandbox_linux import (  # 沙箱策略、provider 与失败分类
    ConfinedArgv,
    ConfinedFailure,
    SandboxExecutionPolicy,
    SandboxProvider,
    SandboxUnavailable,
    classify_failure,
    validated_additional_writable_roots,
)

# 工具输出最多保留多少字符；超过就截断，避免上下文被撑爆
MAX_OUTPUT_CHARS = 20_000
# shell 命令的默认超时时间（秒）
COMMAND_TIMEOUT_SECONDS = 30.0
# 升权理由的最大长度
MAX_JUSTIFICATION_CHARS = 500
# 是否运行在 Windows 上（决定 shell、进程终止与编码方式）
IS_WINDOWS = os.name == "nt"


class ToolError(Exception):
    """工具执行失败。错误信息会作为工具结果回传给模型，让模型自行调整。"""


def truncate_output(text: str) -> str:
    """把过长的输出截断，并注明原始长度。"""
    if len(text) <= MAX_OUTPUT_CHARS:  # 没超长就原样返回
        return text
    # 超长：保留前 MAX_OUTPUT_CHARS 个字符，再附上一句提示
    return text[:MAX_OUTPUT_CHARS] + f"\n...[输出过长，已截断；原始长度 {len(text)} 字符]"


def escalation_hint(mode: SandboxMode, *, tool_name: str) -> str:
    """告诉模型如何为这一次调用申请更宽的权限。"""
    if mode is SandboxMode.READ_ONLY:
        targets = (
            "workspace-write 或 danger-full-access"
            if tool_name == "run_command"
            else "workspace-write"
        )
    else:
        targets = "danger-full-access"
    return (
        f"如需继续，可在本次调用中同时提供 sandbox_permissions（{targets}）"
        "与 justification，申请一次性升权。"
    )


class ReadFileArgs(BaseModel):
    """读取工作目录内的文本文件。"""

    path: str = Field(description="文件路径，相对工作目录；也可以写工作目录内的绝对路径")


class WriteFileArgs(BaseModel):
    """创建或覆盖文件；可选地申请一次性升权。"""

    path: str = Field(description="文件路径，相对工作目录")
    content: str = Field(description="写入文件的完整内容（会覆盖原文件）")
    sandbox_permissions: SandboxMode | None = Field(
        default=None,
        description=(
            "仅当需要越过当前沙箱时提供：申请本次调用使用的更宽模式。"
            "必须与 justification 成对出现。"
        ),
    )
    justification: str | None = Field(
        default=None,
        description="申请升权的一句话理由，会展示给用户并写入审计日志。",
    )


class RunCommandArgs(BaseModel):
    """在工作目录中执行一条 shell 命令；可选地申请一次性升权。"""

    command: str = Field(description="要执行的 shell 命令")
    sandbox_permissions: SandboxMode | None = Field(
        default=None,
        description=(
            "仅当需要越过当前沙箱时提供：申请本次调用使用的更宽模式。"
            "必须与 justification 成对出现。"
        ),
    )
    justification: str | None = Field(
        default=None,
        description="申请升权的一句话理由，会展示给用户并写入审计日志。",
    )


@dataclass(frozen=True)
class ToolContext:
    """工具执行时的环境：工作目录、逐调用策略与后端。"""

    root: Path  # 已经 resolve 过的工作目录绝对路径
    confine: bool = True  # True=只允许访问工作目录内；False=允许任意路径
    policy: SandboxExecutionPolicy | None = None
    provider: SandboxProvider | None = None

    @property
    def effective_policy(self) -> SandboxExecutionPolicy:
        """没有显式策略时，按 confine 开关推导默认策略（兼容直接调用）。"""
        if self.policy is not None:
            return self.policy
        mode = (
            SandboxMode.WORKSPACE_WRITE
            if self.confine
            else SandboxMode.DANGER_FULL_ACCESS
        )
        return SandboxExecutionPolicy(mode=mode, workspace_root=self.root)

    def resolve_path(self, raw_path: str, *, for_write: bool = False) -> Path:
        """把用户/模型给的路径解析成绝对路径，必要时检查是否越界。"""
        candidate = Path(raw_path)  # 把字符串变成 Path 对象
        if not candidate.is_absolute():  # 相对路径：以工作目录为基准
            candidate = self.root / candidate  # “/” 拼接路径
        resolved = candidate.resolve()  # 规范化路径：处理 ..、符号链接等
        if not self.confine:
            return resolved

        allowed = [self.root]
        policy = self.effective_policy
        if for_write and policy.mode is SandboxMode.WORKSPACE_WRITE:
            try:
                extra = validated_additional_writable_roots(policy)
            except SandboxUnavailable as exc:
                raise ToolError(str(exc)) from exc
            allowed.extend(root.resolve() for root in extra)
        if not any(resolved.is_relative_to(root) for root in allowed):
            raise ToolError(
                f"路径越界：{raw_path}，只能访问工作目录 {self.root} 内的文件"
            )
        return resolved


# 工具处理函数的统一形状：接收校验后的参数和工具上下文，返回一段文本（异步）
ToolHandler = Callable[[Any, ToolContext], Awaitable[str]]


@dataclass(frozen=True)
class Tool:
    """一个工具的全部信息。"""

    name: str  # 工具名，模型调用时用这个名字
    description: str  # 给模型看的说明：这个工具做什么
    args_model: type[BaseModel]  # Pydantic 模型，用来校验和生成参数 Schema
    handler: ToolHandler  # 真正干活儿的异步函数


def shell_argv(command: str) -> list[str]:
    """把一条 shell 命令包装成当前平台 shell 的 argv。

    POSIX 用 ``bash -c``；Windows 用 ``%COMSPEC% /d /s /c``（默认 cmd.exe）。
    注意 Windows 上直接执行带复杂引号的命令时走 ``create_subprocess_shell``，
    这里返回的 argv 用于语义描述、沙箱包装和测试断言。
    """
    if IS_WINDOWS:
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command]
    return ["bash", "-c", command]


def _spawn_options() -> dict[str, Any]:
    """不同平台上创建独立进程组的参数。"""
    if IS_WINDOWS:
        # Windows 没有 POSIX 会话：用新进程组隔离 Ctrl+C，超时用 taskkill /T 杀整棵树
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    # POSIX：新会话让命令和它启动的子进程组成独立进程组，方便整组杀掉
    return {"start_new_session": True}


async def _read_file(args: ReadFileArgs, context: ToolContext) -> str:
    """read_file 工具的实现。"""
    path = context.resolve_path(args.path)  # 解析路径；confine 模式下做越界检查
    if path.is_dir():  # Windows 对目录 open() 报 PermissionError，统一先按目录处理
        raise ToolError(f"目标是目录，不是文件：{args.path}")
    try:
        text = path.read_text(encoding="utf-8")  # 读取整个文件，按 UTF-8 解码
    except FileNotFoundError as exc:
        raise ToolError(f"文件不存在：{args.path}") from exc
    except IsADirectoryError as exc:
        raise ToolError(f"目标是目录，不是文件：{args.path}") from exc
    except UnicodeDecodeError as exc:
        raise ToolError(f"文件不是 UTF-8 文本：{args.path}") from exc
    except OSError as exc:  # 权限不足等其他 I/O 错误
        raise ToolError(f"读取文件失败：{exc}") from exc
    return truncate_output(text)  # 结果过长时截断


async def _write_file(args: WriteFileArgs, context: ToolContext) -> str:
    """write_file 工具的实现。"""
    policy = context.effective_policy
    # 先做路径 fence（解析 .. 与符号链接），再按沙箱模式判断
    path = context.resolve_path(args.path, for_write=True)
    if policy.mode is SandboxMode.READ_ONLY:
        raise ToolError(
            f"[sandbox: file-write denied under read-only mode] {args.path}。"
            + escalation_hint(policy.mode, tool_name="write_file")
        )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)  # 自动创建不存在的父目录
        path.write_text(args.content, encoding="utf-8")  # 用新内容覆盖/创建文件
    except OSError as exc:
        raise ToolError(f"写入文件失败：{exc}") from exc
    # 显示相对路径更短；danger 模式下文件可能在根目录之外，这时直接显示绝对路径
    try:
        shown = path.relative_to(context.root)
    except ValueError:
        shown = path
    return f"已写入 {shown}（{len(args.content)} 字符）"


def _windows_oem_encoding() -> str:
    """Windows 控制台程序（cmd 等）输出使用的 OEM 代码页，例如中文系统为 cp936。"""
    import ctypes  # 只在 Windows 分支用到，局部导入避免污染其他平台

    kernel32 = ctypes.windll.kernel32
    return f"cp{kernel32.GetOEMCP()}"


def _decode(data: bytes | None) -> str:
    """把子进程输出解码成文本。

    POSIX 按 UTF-8 解码、坏字节用替换符代替；Windows 先试 UTF-8（Python 等子进程），
    失败再按控制台 OEM 代码页（cmd 等程序）解码，避免中文输出乱码。
    """
    if not data:
        return ""
    if IS_WINDOWS:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode(_windows_oem_encoding(), errors="replace")
    return data.decode("utf-8", errors="replace")


def _combine_output(stdout: str, stderr: str) -> str:
    """合并标准输出和标准错误，保持各自原有顺序。"""
    if stdout and stderr and not stdout.endswith("\n"):
        return f"{stdout}\n{stderr}"
    return f"{stdout}{stderr}"


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    """超时后终止命令及其子进程；进程已退出时忽略。"""
    if IS_WINDOWS:
        # Windows 没有进程组信号：taskkill /T /F 按进程树强杀；失败再退回 proc.kill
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
            )
            await asyncio.wait_for(killer.wait(), timeout=5)
        except (OSError, TimeoutError):
            pass  # 进程可能已经退出，下面统一用 kill 兜底
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return
    with contextlib.suppress(ProcessLookupError):  # 进程刚好已经退出，不用管
        # killpg/SIGKILL 只有 POSIX 有；Windows 类型存根不包含它们，运行时也不走这里
        os.killpg(proc.pid, signal.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue]


async def _spawn_command(
    command: str,
    exec_argv: list[str] | None,
    context: ToolContext,
) -> asyncio.subprocess.Process:
    """启动命令子进程。

    ``exec_argv`` 为 None 表示不经过沙箱直接执行原始命令：Windows 下走
    ``create_subprocess_shell`` 交给 cmd.exe，避免 ``list2cmdline`` 破坏命令里的引号；
    POSIX 及经过沙箱包装的命令仍用 ``create_subprocess_exec``。
    """
    common: dict[str, Any] = {
        "cwd": context.root,  # 子进程的当前目录 = 工作目录
        "stdin": asyncio.subprocess.DEVNULL,  # 不给子进程输入，防止它卡在等输入
        "stdout": asyncio.subprocess.PIPE,  # 捕获标准输出
        "stderr": asyncio.subprocess.PIPE,  # 单独捕获标准错误，用于失败分类
        **_spawn_options(),
    }
    if exec_argv is None and IS_WINDOWS:
        return await asyncio.create_subprocess_shell(command, **common)
    argv = exec_argv if exec_argv is not None else shell_argv(command)
    return await asyncio.create_subprocess_exec(*argv, **common)


def _restore_windows_labels(context: ToolContext) -> None:
    """helper 被超时强杀后，父进程尽力把 Windows 可写根的 Low 标签恢复为 Medium。"""
    policy = context.effective_policy
    if policy.mode is not SandboxMode.WORKSPACE_WRITE:
        return
    try:
        from xsgent.agent.sandbox_windows_exec import restore_labels
    except ImportError:
        return
    roots = [policy.workspace_root.resolve()]
    with contextlib.suppress(SandboxUnavailable):
        roots.extend(validated_additional_writable_roots(policy))
    restore_labels(roots)


async def _run_command(args: RunCommandArgs, context: ToolContext, timeout: float) -> str:
    """run_command 工具的实现：沙箱包装、超时杀进程树、输出分类。"""
    policy = context.effective_policy
    confined: ConfinedArgv | None = None
    exec_argv: list[str] | None = None
    if policy.mode is not SandboxMode.DANGER_FULL_ACCESS:
        provider = context.provider
        if provider is None:
            raise ToolError(
                f"[sandbox: unavailable under {policy.mode.value}] "
                "没有可用的沙箱后端（bwrap/Landlock/Windows ACL），命令未执行。"
                + escalation_hint(policy.mode, tool_name="run_command")
            )
        try:
            confined = provider.confine(shell_argv(args.command), policy)
        except SandboxUnavailable as exc:
            raise ToolError(
                f"[sandbox: unavailable under {policy.mode.value}] {exc}。"
                + escalation_hint(policy.mode, tool_name="run_command")
            ) from exc
        exec_argv = confined.argv

    try:
        proc = await _spawn_command(args.command, exec_argv, context)
    except OSError as exc:  # 无法启动进程
        raise ToolError(f"无法启动命令：{exc}") from exc

    try:
        # wait_for 等待最多 timeout 秒；超时会取消等待并抛出 TimeoutError
        raw_stdout, raw_stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        await _terminate_process_tree(proc)
        await proc.wait()  # 回收子进程，避免留下僵尸进程
        if IS_WINDOWS and context.provider is not None:
            _restore_windows_labels(context)
        raise ToolError(f"命令执行超时（{timeout:g} 秒），已终止") from exc

    stdout = _decode(raw_stdout)
    stderr = _decode(raw_stderr)
    output = truncate_output(_combine_output(stdout, stderr))
    returncode = proc.returncode if proc.returncode is not None else 1

    if returncode != 0 and confined is not None:
        # Windows 的 cmd 会把重定向失败等拒绝信息打到 stdout，分类时合并两路输出
        detail_text = output if IS_WINDOWS else stderr
        failure = classify_failure(confined, returncode, detail_text)
        if failure is ConfinedFailure.RUNNER_FAILURE:
            detail = stderr.strip() or f"退出码 {returncode}"
            raise ToolError(f"沙箱启动失败，命令未执行：{detail}")
        if failure is ConfinedFailure.DENIED:
            raise ToolError(
                f"[sandbox: command-write-denied under {policy.mode.value}] "
                f"退出码：{returncode}\n{output}\n"
                + escalation_hint(policy.mode, tool_name="run_command")
            )

    if output:
        return f"退出码：{returncode}\n{output}"
    return f"退出码：{returncode}（无输出）"


def _prune_unused_defs(schema: dict[str, Any]) -> None:
    """删掉删除属性后不再被引用的 $defs，保持 Schema 干净。"""
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return
    used: set[str] = set()

    def scan(value: object) -> None:
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                used.add(ref.rsplit("/", 1)[-1])
            for child in value.values():
                scan(child)
        elif isinstance(value, list):
            for child in value:
                scan(child)

    scan({key: value for key, value in schema.items() if key != "$defs"})
    for name in list(defs):
        if name not in used:
            del defs[name]
    if not defs:
        schema.pop("$defs", None)


ESCALATION_FIELDS = ("sandbox_permissions", "justification")
ESCALATION_TOOLS = frozenset({"write_file", "run_command"})


class ToolRegistry:
    """管理所有可用工具：注册、生成 Schema、执行。"""

    def __init__(
        self,
        root: Path,
        *,
        confine_to_root: bool = True,
        provider: SandboxProvider | None = None,
    ) -> None:
        # 固定工作目录和路径限制开关；逐调用策略在执行时传入
        self.root = root.resolve()
        self.context = ToolContext(root=self.root, confine=confine_to_root)
        self.provider = provider
        self._confine_to_root = confine_to_root
        self._tools: dict[str, Tool] = {}  # 工具名 → 工具对象

    def register(self, tool: Tool) -> None:
        """注册一个工具；名字重复说明代码有问题，直接报错。"""
        if tool.name in self._tools:
            raise ValueError(f"工具重复注册：{tool.name}")
        self._tools[tool.name] = tool

    def list_tools(self) -> list[Tool]:
        """按注册顺序返回所有工具（用于 /tools 命令展示）。"""
        return list(self._tools.values())

    def schemas(self, *, include_escalation: bool = False) -> list[ChatCompletionToolParam]:
        """生成发给模型的 tools 参数（JSON Schema）。

        当前模式不是 danger 时才需要公布升权字段；直接调用默认不公布。
        """
        result: list[ChatCompletionToolParam] = []
        for tool in self._tools.values():
            # model_json_schema() 会根据 Pydantic 模型自动生成参数说明
            schema = tool.args_model.model_json_schema()
            if (
                not include_escalation
                and tool.name in ESCALATION_TOOLS
                and isinstance(schema.get("properties"), dict)
            ):
                for field in ESCALATION_FIELDS:
                    schema["properties"].pop(field, None)
                _prune_unused_defs(schema)
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": schema,
                    },
                }
            )
        return result

    def default_policy(self) -> SandboxExecutionPolicy:
        """直接调用工具且未传策略时使用的默认策略。"""
        return SandboxExecutionPolicy(
            mode=(
                SandboxMode.WORKSPACE_WRITE
                if self._confine_to_root
                else SandboxMode.DANGER_FULL_ACCESS
            ),
            workspace_root=self.root,
        )

    async def execute(
        self,
        name: str,
        arguments: str,
        *,
        policy: SandboxExecutionPolicy | None = None,
    ) -> str:
        """按模型给出的 JSON 参数执行工具。失败抛出 ToolError。"""
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError(f"未知工具：{name}")
        try:
            # 把模型给的 JSON 字符串解析并校验成对应的 Pydantic 对象
            args = tool.args_model.model_validate_json(arguments or "{}")
        except ValidationError as exc:
            raise ToolError(f"工具 {name} 的参数不合法：{exc}") from exc
        effective = policy if policy is not None else self.default_policy()
        context = replace(
            self.context,
            confine=effective.mode is not SandboxMode.DANGER_FULL_ACCESS,
            policy=effective,
            provider=self.provider,
        )
        return await tool.handler(args, context)


def build_default_registry(
    root: Path,
    command_timeout: float = COMMAND_TIMEOUT_SECONDS,
    *,
    confine_to_root: bool = True,
    provider: SandboxProvider | None = None,
) -> ToolRegistry:
    """创建带三个内置工具的注册表；confine_to_root=False 时允许访问工作目录外。"""
    registry = ToolRegistry(
        root, confine_to_root=confine_to_root, provider=provider
    )

    registry.register(
        Tool(
            name="read_file",
            description=(
                "读取 UTF-8 文本文件，返回文件内容。读操作限制在活跃工作区内"
                "（danger-full-access 除外），不需要审批。"
            ),
            args_model=ReadFileArgs,
            handler=_read_file,
        )
    )
    registry.register(
        Tool(
            name="write_file",
            description=(
                "创建或覆盖文件，返回写入结果；content 必须是完整文件内容。"
                "workspace-write 下工作区内直接写入；read-only 拒绝写入。"
                "需要越权时同时提供 sandbox_permissions 与 justification 申请一次性升权。"
            ),
            args_model=WriteFileArgs,
            handler=_write_file,
        )
    )

    # run_command 需要超时参数，用一个闭包把它固定下来
    async def run_command_handler(args: RunCommandArgs, context: ToolContext) -> str:
        return await _run_command(args, context, command_timeout)

    if IS_WINDOWS:
        shell_label = "cmd.exe /c"
        sandbox_desc = (
            "workspace-write 下可写工作区、额外可写根与私有临时目录，其他路径写入被拒绝；"
            "read-only 下命令仍可执行但写入被拒绝（Windows ACL 沙箱，部分强制执行）。"
        )
    else:
        shell_label = "bash -c"
        sandbox_desc = (
            "workspace-write 下可写工作区与 /tmp，其他路径写入被内核拒绝；"
            "read-only 下命令仍可执行但写入被拒绝。"
        )

    registry.register(
        Tool(
            name="run_command",
            description=(
                f"执行一条 shell 命令（{shell_label}），返回退出码和输出。"
                + sandbox_desc
                + "需要越权时同时提供 sandbox_permissions 与 justification 申请一次性升权。"
                + f"超过 {command_timeout:g} 秒会被终止。"
            ),
            args_model=RunCommandArgs,
            handler=run_command_handler,
        )
    )
    return registry
