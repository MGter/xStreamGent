"""命令行入口：单轮任务 + 工具调用循环 + 终端审批。"""

from __future__ import annotations

import asyncio  # asyncio.run：创建事件循环并运行异步函数
import sys  # 用来指定进程退出码
from pathlib import Path  # 工作目录路径类型

import click  # 命令行参数解析、帮助信息、y/n 确认、错误提示
from rich.console import Console  # 终端输出（这里主要用来安全地打印文本）

from gent.agent.approval import format_tool_call, terminal_approval  # 工具展示与审批
from gent.agent.loop import Agent, AgentError  # Agent 主循环与循环错误
from gent.agent.permissions import (  # 权限预设
    PermissionMode,
    confines_to_workspace,
)
from gent.agent.tools import build_default_registry  # 内置工具注册表
from gent.config import ConfigError, Settings, load_settings  # 配置加载
from gent.llm import LLM, LLMError, ToolCall  # 模型客户端、错误类型、工具调用结构


class _ConsolePrinter:
    """把模型文本和工具事件打印到终端，并保证换行位置整齐。"""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._at_line_start = True  # 当前是否位于一行的开头

    def text(self, chunk: str) -> None:
        """打印一段流式文本，不额外换行。"""
        # end="" 表示片段直接接在后面；markup=False 不解析方括号样式
        self._console.print(chunk, end="", highlight=False, markup=False)
        # 记录打印后是否还在行中间（片段以换行结尾才算行首）
        self._at_line_start = chunk.endswith("\n")

    def _print_line(self, message: str) -> None:
        """另起一行打印一条提示。"""
        if not self._at_line_start:  # 上一段流式文本还没换行
            self._console.print()  # 先补一个换行
        self._console.print(message, highlight=False, markup=False)
        self._at_line_start = True  # 打印完整一行后一定处于行首

    def tool_call(self, call: ToolCall) -> None:
        """展示模型请求的工具调用。"""
        self._print_line(f"[工具调用] {format_tool_call(call)}")

    def tool_result(self, call: ToolCall, result: str) -> None:
        """展示工具结果的前 300 个字符（完整结果仍会发给模型）。"""
        preview = result if len(result) <= 300 else result[:300] + "…（后续省略）"
        self._print_line(f"[工具结果] {preview}")

    def finish(self) -> None:
        """结束时确保光标位于行首。"""
        if not self._at_line_start:
            self._console.print()
            self._at_line_start = True


async def _run_task(
    settings: Settings,
    question: str,
    root: Path,
    permission_mode: PermissionMode,
    console: Console,
) -> None:
    """组装 Agent 并运行一次任务。"""
    printer = _ConsolePrinter(console)  # 统一管理终端输出

    # 危险模式要明确提醒：审批被跳过，路径限制也放开了
    if permission_mode is PermissionMode.DANGER_FULL_ACCESS:
        console.print(
            "[权限] danger-full-access：已跳过所有审批，工具可以访问工作目录外的路径。",
            highlight=False,
        )

    # 三个内置工具；只有危险模式允许文件工具访问工作目录之外
    registry = build_default_registry(
        root, confine_to_root=confines_to_workspace(permission_mode)
    )
    llm = LLM(settings)  # 真正的模型客户端
    agent = Agent(
        llm=llm,
        registry=registry,
        approve=terminal_approval(),  # 写文件/执行命令时在终端问 y/n
        permission_mode=permission_mode,  # 这次任务使用的权限预设
        on_text=printer.text,  # 模型文本 → 直接打印
        on_tool_call=printer.tool_call,  # 工具调用 → 打印提示
        on_tool_result=printer.tool_result,  # 工具结果 → 打印预览
    )
    try:
        await agent.run(question)  # 跑完整个多轮循环，直到模型给出最终回答
    finally:
        printer.finish()  # 出错或被取消时也把行尾收好


# 把函数变成命令行命令；-h 和 --help 都能显示帮助
@click.command(context_settings={"help_option_names": ["-h", "--help"]})
# 声明参数 prompt；nargs=-1 表示把用户输入的所有词收集成一个元组
@click.argument("prompt", nargs=-1, required=True)
# 可选参数 --cwd：必须已存在的目录；resolve_path=True 会转成绝对路径
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path, resolve_path=True),
    default=".",
    show_default=True,
    help="工作目录；默认情况下工具只能访问该目录内的文件（danger-full-access 除外）。",
)
@click.option(
    "--permission",
    type=click.Choice([mode.value for mode in PermissionMode]),
    default=PermissionMode.WORKSPACE_WRITE.value,
    show_default=True,
    help=(
        "权限预设：read-only 只读；workspace-write 写/执行需确认；"
        "danger-full-access 跳过审批并放开路径限制。"
    ),
)
def main(prompt: tuple[str, ...], cwd: Path, permission: str) -> None:
    """向模型提问并流式输出回答；模型可以调用工具完成任务。"""
    question = " ".join(prompt).strip()  # 多个词用空格拼成一句，并去掉首尾空白
    if not question:  # 用户只输入了空白字符
        raise click.UsageError("问题不能为空")  # Click 会打印用法并以错误码退出
    permission_mode = PermissionMode(permission)  # 命令行字符串 → 枚举值

    # 创建终端打印器；soft_wrap=True 表示超长行不强制折行
    console = Console(markup=False, highlight=False, soft_wrap=True)

    try:
        settings = load_settings()  # 读取环境变量或配置文件
    except ConfigError as exc:  # 配置缺失或格式错误
        # 交给 Click 统一打印 “Error: ...”，退出码为 1
        raise click.ClickException(str(exc)) from exc

    try:
        # asyncio.run 创建事件循环并运行异步函数，直到它完成
        asyncio.run(_run_task(settings, question, cwd, permission_mode, console))
    except LLMError as exc:  # 模型请求失败
        raise click.ClickException(str(exc)) from exc
    except AgentError as exc:  # 达到最大轮数、响应异常等
        raise click.ClickException(str(exc)) from exc
    except KeyboardInterrupt:  # 用户按了 Ctrl-C（终端发出 SIGINT 信号）
        console.print("\n已取消。")  # 先换行再提示，避免接在半行输出后面
        sys.exit(130)  # 130 是“被 SIGINT 终止”的惯例退出码
