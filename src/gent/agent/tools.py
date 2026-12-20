"""工具注册表与内置工具。

模型不直接碰文件系统或 shell，而是返回“我想调用某个工具”的请求。
这里负责：
1. 描述工具有哪些参数（生成 JSON Schema 发给模型）；
2. 校验模型给的参数；
3. 真正执行工具，并把结果（或错误）变成文本回传给模型。
"""

from __future__ import annotations

import asyncio  # 异步执行 shell 命令、等待超时
import contextlib  # contextlib.suppress：忽略指定的异常
import os  # 向进程组发送信号
import signal  # SIGKILL 信号
from collections.abc import Awaitable, Callable  # 处理函数的类型标注
from dataclasses import dataclass  # 定义简单的数据类
from pathlib import Path  # 文件路径
from typing import Any  # 任意类型

# ChatCompletionToolParam 是 OpenAI SDK 里 tools 参数每一项的类型
from openai.types.chat import ChatCompletionToolParam
from pydantic import BaseModel, Field, ValidationError  # 参数校验

# 工具输出最多保留多少字符；超过就截断，避免上下文被撑爆
MAX_OUTPUT_CHARS = 20_000
# shell 命令的默认超时时间（秒）
COMMAND_TIMEOUT_SECONDS = 30.0


class ToolError(Exception):
    """工具执行失败。错误信息会作为工具结果回传给模型，让模型自行调整。"""


def truncate_output(text: str) -> str:
    """把过长的输出截断，并注明原始长度。"""
    if len(text) <= MAX_OUTPUT_CHARS:  # 没超长就原样返回
        return text
    # 超长：保留前 MAX_OUTPUT_CHARS 个字符，再附上一句提示
    return text[:MAX_OUTPUT_CHARS] + f"\n...[输出过长，已截断；原始长度 {len(text)} 字符]"


class ReadFileArgs(BaseModel):
    """读取工作目录内的文本文件。"""

    path: str = Field(description="文件路径，相对工作目录；也可以写工作目录内的绝对路径")


class WriteFileArgs(BaseModel):
    """创建或覆盖工作目录内的文件。"""

    path: str = Field(description="文件路径，相对工作目录")
    content: str = Field(description="写入文件的完整内容（会覆盖原文件）")


class RunCommandArgs(BaseModel):
    """在工作目录中执行一条 shell 命令。"""

    command: str = Field(description="要执行的 shell 命令")


@dataclass(frozen=True)
class ToolContext:
    """工具执行时的环境：工作目录，以及路径是否必须限制在工作目录内。"""

    root: Path  # 已经 resolve 过的工作目录绝对路径
    confine: bool = True  # True=只允许访问工作目录内；False=允许任意路径

    def resolve_path(self, raw_path: str) -> Path:
        """把用户/模型给的路径解析成绝对路径，必要时检查是否越界。"""
        candidate = Path(raw_path)  # 把字符串变成 Path 对象
        if not candidate.is_absolute():  # 相对路径：以工作目录为基准
            candidate = self.root / candidate  # “/” 拼接路径
        resolved = candidate.resolve()  # 规范化路径：处理 ..、符号链接等
        # confine=True 时检查是否在工作目录内，越界就直接拒绝
        if self.confine and not resolved.is_relative_to(self.root):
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
    requires_approval: bool = False  # 执行前是否需要用户确认


async def _read_file(args: ReadFileArgs, context: ToolContext) -> str:
    """read_file 工具的实现。"""
    path = context.resolve_path(args.path)  # 解析路径；confine 模式下做越界检查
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
    path = context.resolve_path(args.path)  # 解析路径；confine 模式下做越界检查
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


async def _run_command(args: RunCommandArgs, context: ToolContext, timeout: float) -> str:
    """run_command 工具的实现：执行命令，带超时，超时后杀掉整个进程组。"""
    try:
        proc = await asyncio.create_subprocess_shell(  # 启动子进程（通过 shell 执行命令）
            args.command,
            cwd=context.root,  # 子进程的当前目录 = 工作目录
            stdin=asyncio.subprocess.DEVNULL,  # 不给子进程输入，防止它卡在等输入
            stdout=asyncio.subprocess.PIPE,  # 捕获标准输出
            stderr=asyncio.subprocess.STDOUT,  # 标准错误合并进标准输出
            start_new_session=True,  # 新会话：命令及其子进程组成独立进程组，方便整组杀掉
        )
    except OSError as exc:  # 无法启动进程
        raise ToolError(f"无法启动命令：{exc}") from exc

    try:
        # wait_for 等待最多 timeout 秒；超时会取消等待并抛出 TimeoutError
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):  # 进程刚好已经退出，不用管
            # 给整个进程组发 SIGKILL，连同 shell 启动的子进程一起杀掉
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()  # 回收子进程，避免留下僵尸进程
        raise ToolError(f"命令执行超时（{timeout:g} 秒），已终止") from exc

    output = stdout.decode("utf-8", errors="replace")  # 字节 → 文本；坏字节用替换符代替
    output = truncate_output(output)  # 输出过长时截断
    if output:
        return f"退出码：{proc.returncode}\n{output}"
    return f"退出码：{proc.returncode}（无输出）"


class ToolRegistry:
    """管理所有可用工具：注册、生成 Schema、执行。"""

    def __init__(self, root: Path, *, confine_to_root: bool = True) -> None:
        # 固定工作目录和路径限制开关，后面所有工具都共用这个上下文
        self.context = ToolContext(root=root.resolve(), confine=confine_to_root)
        self._tools: dict[str, Tool] = {}  # 工具名 → 工具对象

    def register(self, tool: Tool) -> None:
        """注册一个工具；名字重复说明代码有问题，直接报错。"""
        if tool.name in self._tools:
            raise ValueError(f"工具重复注册：{tool.name}")
        self._tools[tool.name] = tool

    def list_tools(self) -> list[Tool]:
        """按注册顺序返回所有工具（用于 /tools 命令展示）。"""
        return list(self._tools.values())

    def schemas(self) -> list[ChatCompletionToolParam]:
        """生成发给模型的 tools 参数（JSON Schema）。"""
        result: list[ChatCompletionToolParam] = []
        for tool in self._tools.values():
            # model_json_schema() 会根据 Pydantic 模型自动生成参数说明
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.args_model.model_json_schema(),
                    },
                }
            )
        return result

    def requires_approval(self, name: str) -> bool:
        """这个工具是否需要用户确认；未知工具返回 False（执行时会报“未知工具”）。"""
        tool = self._tools.get(name)  # 找不到返回 None，不抛异常
        return tool.requires_approval if tool is not None else False

    async def execute(self, name: str, arguments: str) -> str:
        """按模型给出的 JSON 参数执行工具。失败抛出 ToolError。"""
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError(f"未知工具：{name}")
        try:
            # 把模型给的 JSON 字符串解析并校验成对应的 Pydantic 对象
            args = tool.args_model.model_validate_json(arguments or "{}")
        except ValidationError as exc:
            raise ToolError(f"工具 {name} 的参数不合法：{exc}") from exc
        # handler 是异步函数，await 等它执行完
        return await tool.handler(args, self.context)


def build_default_registry(
    root: Path,
    command_timeout: float = COMMAND_TIMEOUT_SECONDS,
    *,
    confine_to_root: bool = True,
) -> ToolRegistry:
    """创建带三个内置工具的注册表；confine_to_root=False 时允许访问工作目录外。"""
    registry = ToolRegistry(root, confine_to_root=confine_to_root)

    registry.register(
        Tool(
            name="read_file",
            description="读取 UTF-8 文本文件，返回文件内容。读操作不需要用户确认。",
            args_model=ReadFileArgs,
            handler=_read_file,
            requires_approval=False,  # 读文件默认放行
        )
    )
    registry.register(
        Tool(
            name="write_file",
            description=(
                "创建或覆盖文件，返回写入结果。"
                "content 必须是完整文件内容。执行前可能需要用户确认。"
            ),
            args_model=WriteFileArgs,
            handler=_write_file,
            requires_approval=True,  # 写文件必须先确认
        )
    )

    # run_command 需要超时参数，用一个闭包把它固定下来
    async def run_command_handler(args: RunCommandArgs, context: ToolContext) -> str:
        return await _run_command(args, context, command_timeout)

    registry.register(
        Tool(
            name="run_command",
            description=(
                "执行一条 shell 命令，返回退出码和输出（stderr 合并到 stdout）。"
                f"执行前可能需要用户确认；超过 {command_timeout:g} 秒会被终止。"
            ),
            args_model=RunCommandArgs,
            handler=run_command_handler,
            requires_approval=True,  # 执行命令必须先确认
        )
    )
    return registry
