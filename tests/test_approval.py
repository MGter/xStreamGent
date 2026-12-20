"""审批相关的单元测试：工具调用展示与 y/n 确认。"""

from __future__ import annotations

from typing import Any  # monkeypatch 的类型

import click  # 测试里要替换 click.confirm
from click.testing import CliRunner  # 模拟终端输入

from gent.agent.approval import format_tool_call, terminal_approval
from gent.llm import ToolCall


def test_format_tool_call_readable() -> None:
    """工具名和参数被格式化成一行可读文本。"""
    call = ToolCall(id="c1", name="read_file", arguments='{"path": "a.txt"}')
    assert format_tool_call(call) == 'read_file {"path": "a.txt"}'


def test_format_tool_call_truncates_long_arguments() -> None:
    """很长的参数只显示开头，避免刷屏。"""
    long_args = '{"content": "' + "x" * 2000 + '"}'
    text = format_tool_call(ToolCall(id="c1", name="write_file", arguments=long_args))
    assert text.startswith("write_file ")
    assert "已截断" in text
    assert len(text) < 1000


def test_format_tool_call_keeps_invalid_json() -> None:
    """参数不是合法 JSON 时原样显示，交给后面的校验报错。"""
    call = ToolCall(id="c1", name="read_file", arguments="{broken")
    assert format_tool_call(call) == "read_file {broken"


def test_terminal_approval_returns_confirm_result(monkeypatch: Any) -> None:
    """审批回调的返回值就是 click.confirm 的结果。"""
    approve = terminal_approval()
    call = ToolCall(id="c1", name="write_file", arguments="{}")

    monkeypatch.setattr(click, "confirm", lambda *args, **kwargs: True)
    assert approve(call) is True

    monkeypatch.setattr(click, "confirm", lambda *args, **kwargs: False)
    assert approve(call) is False


def test_terminal_approval_denies_when_input_closed(monkeypatch: Any) -> None:
    """标准输入不可用时（click.Abort）默认拒绝，不阻塞、不执行工具。"""

    def abort(*args: Any, **kwargs: Any) -> bool:
        raise click.Abort()

    monkeypatch.setattr(click, "confirm", abort)
    assert terminal_approval()(ToolCall(id="c1", name="write_file", arguments="{}")) is False


def test_terminal_approval_reads_terminal_input(monkeypatch: Any) -> None:
    """用 CliRunner 模拟用户输入 n，确认会得到 False。"""
    approve = terminal_approval()
    call = ToolCall(id="c1", name="write_file", arguments="{}")

    def fake_command() -> None:
        # 在 CliRunner 提供的假终端里调用审批回调
        if approve(call):
            click.echo("APPROVED")
        else:
            click.echo("DENIED")

    result = CliRunner().invoke(click.command()(fake_command), input="n\n")
    assert result.exit_code == 0
    assert "DENIED" in result.output
    assert "APPROVED" not in result.output
