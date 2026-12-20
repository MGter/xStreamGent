"""终端排版测试：角色标签、流式换行、工具结果缩进，以及不影响模型正文。"""

from __future__ import annotations

import json
from io import StringIO

from rich.console import Console

from gent.llm import TokenUsage, ToolCall
from gent.render import TerminalRenderer


def _renderer() -> tuple[TerminalRenderer, StringIO]:
    """造一个不带颜色的渲染器，方便直接检查纯文本布局。"""
    stream = StringIO()
    console = Console(
        file=stream,
        width=120,
        markup=False,
        highlight=False,
        soft_wrap=True,
        force_terminal=False,
        color_system=None,
    )
    return TerminalRenderer(console), stream


def _call() -> ToolCall:
    return ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "hi"}),
    )


def test_roles_are_labeled_and_ordered() -> None:
    """用户、模型、工具和用量各自有标签，模型正文保持原样。"""
    renderer, stream = _renderer()
    renderer.user("修复 bug")
    renderer.text("先看")
    renderer.text("一下")
    renderer.tool_call(_call())
    renderer.tool_result(_call(), "退出码：0\n全部通过")
    renderer.usage(
        TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        TokenUsage(prompt_tokens=20, completion_tokens=8, total_tokens=28),
    )
    renderer.finish()

    output = stream.getvalue()
    assert output.startswith("你 › 修复 bug\n\n● gent\n先看一下\n")
    assert output.count("● gent") == 1  # 同一次回答的多个流式片段只有一个标签
    assert "  ▸ 工具调用  write_file " in output
    assert "  ↳ 工具结果  退出码：0\n              全部通过\n" in output
    assert (
        "  · 用量  本次 输入 10 / 输出 5 / 合计 15；"
        "累计 输入 20 / 输出 8 / 合计 28\n" in output
    )
    assert output.endswith("\n\n")  # finish 收好行尾并留一个空行


def test_tool_error_is_marked() -> None:
    """工具错误带错误文字，和成功结果能区分开。"""
    renderer, stream = _renderer()
    renderer.tool_call(_call())
    renderer.tool_result(_call(), "错误：用户拒绝了这次工具调用，工具没有执行。")

    output = stream.getvalue()
    assert "  ↳ 工具结果  错误：用户拒绝了这次工具调用，工具没有执行。\n" in output


def test_assistant_text_is_printed_literally() -> None:
    """模型正文里的方括号和 Markdown 标记不会被 Rich 当成样式解析。"""
    renderer, stream = _renderer()
    text = "看 [bold] 和 [red]x[/red] 以及 **重点**"
    renderer.text(text)

    assert text in stream.getvalue()


def test_text_after_tool_gets_a_new_assistant_label() -> None:
    """工具调用前后的两段模型文本各有一个 `● gent` 标签。"""
    renderer, stream = _renderer()
    renderer.text("先调用工具")
    renderer.tool_call(_call())
    renderer.tool_result(_call(), "已写入 a.txt（2 字符）")
    renderer.text("完成了。")

    output = stream.getvalue()
    assert output.count("● gent") == 2
    assert "先调用工具\n\n  ▸ 工具调用" in output
    assert "  ↳ 工具结果  已写入 a.txt（2 字符）\n\n● gent\n完成了。" in output


def test_notice_and_warning_use_distinct_labels() -> None:
    """提示和危险权限警告不与模型正文混在一起。"""
    renderer, stream = _renderer()
    renderer.warning("danger-full-access：已跳过所有审批。")
    renderer.notice("服务端没有返回 Token 用量。")
    renderer.error("错误：模型请求失败。")

    output = stream.getvalue()
    assert "  ! 权限  danger-full-access：已跳过所有审批。\n" in output
    assert "  ! 提示  服务端没有返回 Token 用量。\n" in output
    assert "  ✗ 错误：模型请求失败。\n" in output
