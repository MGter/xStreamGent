"""命令行入口：单轮提问，流式输出。

执行流程：Click 解析参数 → 加载配置 → asyncio 运行异步提问 → 流式打印 → 退出。
"""

from __future__ import annotations

import asyncio  # asyncio.run：创建事件循环并运行异步函数
import sys  # 用来指定进程退出码

import click  # 命令行参数解析、帮助信息、错误提示
from openai.types.chat import ChatCompletionMessageParam  # 消息类型的类型标注
from rich.console import Console  # 终端输出（这里主要用来安全地打印文本）

from gent.config import ConfigError, Settings, load_settings  # 配置加载
from gent.llm import LLM, LLMError  # 模型客户端与它的错误类型
from gent.prompt import SYSTEM_PROMPT  # 系统提示词


async def _ask(settings: Settings, question: str, console: Console) -> None:
    """真正向模型提问的异步函数。"""
    llm = LLM(settings)  # 根据配置创建模型客户端
    # OpenAI 接口要求 messages 是一列 {"role": ..., "content": ...} 字典
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": SYSTEM_PROMPT},  # 系统提示：约定模型的行为
        {"role": "user", "content": question},  # 用户的问题
    ]
    # async for：模型每流式返回一段文本，循环体就执行一次
    async for chunk in llm.stream(messages):
        # end="" 不换行，让片段接在一起；markup=False 不把方括号当成样式标记
        console.print(chunk, end="", highlight=False, markup=False)
    console.print()  # 全部输出完成后补一个换行


# 把函数变成命令行命令；-h 和 --help 都能显示帮助
@click.command(context_settings={"help_option_names": ["-h", "--help"]})
# 声明参数 prompt；nargs=-1 表示把用户输入的所有词收集成一个元组
@click.argument("prompt", nargs=-1, required=True)
def main(prompt: tuple[str, ...]) -> None:
    """向模型提问并流式输出回答。"""
    question = " ".join(prompt).strip()  # 多个词用空格拼成一句，并去掉首尾空白
    if not question:  # 用户只输入了空白字符
        raise click.UsageError("问题不能为空")  # Click 会打印用法并以错误码退出

    # 创建终端打印器；soft_wrap=True 表示超长行不强制折行
    console = Console(markup=False, highlight=False, soft_wrap=True)

    try:
        settings = load_settings()  # 读取环境变量或配置文件
    except ConfigError as exc:  # 配置缺失或格式错误
        # 交给 Click 统一打印 “Error: ...”，退出码为 1
        raise click.ClickException(str(exc)) from exc

    try:
        # asyncio.run 创建事件循环并运行异步函数，直到它完成
        asyncio.run(_ask(settings, question, console))
    except LLMError as exc:  # 模型请求失败
        raise click.ClickException(str(exc)) from exc
    except KeyboardInterrupt:  # 用户按了 Ctrl-C（终端发出 SIGINT 信号）
        console.print("\n已取消。")  # 先换行再提示，避免接在半行输出后面
        sys.exit(130)  # 130 是“被 SIGINT 终止”的惯例退出码
