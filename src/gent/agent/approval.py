"""工具审批：决定某次工具调用是否允许执行。

审批策略通过回调函数注入给 Agent，CLI 用终端 y/n 提问实现，
测试里可以换成始终允许或始终拒绝的假函数。
"""

from __future__ import annotations

import json  # 解析/格式化模型给的 JSON 参数
from collections.abc import Callable  # 函数类型标注

import click  # click.confirm：在终端询问 y/n

from gent.llm import ToolCall  # 工具调用请求的数据结构

# 审批回调：输入一次工具调用，返回是否允许执行
ApprovalPolicy = Callable[[ToolCall], bool]


def format_tool_call(call: ToolCall, max_chars: int = 800) -> str:
    """把工具调用整理成便于人阅读的一行文本；参数太长时截断显示。"""
    try:
        parsed = json.loads(call.arguments or "{}")  # JSON 字符串 → Python 对象
        # 重新序列化成紧凑文本，中文不转义，方便直接看
        args_text = json.dumps(parsed, ensure_ascii=False)
    except json.JSONDecodeError:
        # 模型偶尔给出不合法 JSON；没关系，原样显示，后面校验会报错
        args_text = call.arguments
    if len(args_text) > max_chars:  # 防止把整篇文件内容都打印出来
        args_text = args_text[:max_chars] + "…（参数较长，显示已截断）"
    return f"{call.name} {args_text}"


def terminal_approval() -> ApprovalPolicy:
    """返回终端审批回调：显示 y/n 提示，默认拒绝，输入结束也视为拒绝。"""

    def approve(call: ToolCall) -> bool:
        try:
            # click.confirm 会打印 “允许执行 xxx？ [y/N]:” 并读取用户输入
            return click.confirm(f"允许执行 {call.name}？", default=False)
        except (click.Abort, EOFError):
            # 标准输入被关闭（非交互环境）时不阻塞，直接拒绝
            return False

    return approve
