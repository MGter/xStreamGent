"""终端排版测试：角色标签、Markdown、工具预览、用量格式与名称。"""

from __future__ import annotations

import json
from io import StringIO

from rich.console import Console

from xsgent.llm import TokenUsage, ToolCall
from xsgent.render import (
    TerminalRenderer,
    format_count,
    format_tool_result_preview,
)


def _renderer(
    *, user_name: str = "user", agent_name: str = "xSgent"
) -> tuple[TerminalRenderer, StringIO]:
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
    return (
        TerminalRenderer(console, user_name=user_name, agent_name=agent_name),
        stream,
    )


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
    assert output.startswith("user › 修复 bug\n\n● xSgent\n先看一下\n")
    assert output.count("● xSgent") == 1  # 同一次回答的多个流式片段只有一个标签
    assert "  ▸ 工具调用  write_file " in output
    assert "  ↳ 工具结果  退出码：0\n              全部通过\n" in output
    assert "  · 用量  本次  输入 10 / 输出 5 / 合计 15\n" in output
    assert (" " * 10 + "累计  输入 20 / 输出 8 / 合计 28\n") in output
    assert output.endswith("\n\n")  # finish 收好行尾并留一个空行


def test_tool_error_is_marked() -> None:
    """工具错误带错误文字，和成功结果能区分开。"""
    renderer, stream = _renderer()
    renderer.tool_call(_call())
    renderer.tool_result(_call(), "错误：用户拒绝了这次工具调用，工具没有执行。")

    output = stream.getvalue()
    assert "  ↳ 工具结果  错误：用户拒绝了这次工具调用，工具没有执行。\n" in output


def test_tool_result_preview_defaults_to_three_lines() -> None:
    """工具结果默认只显示 3 行，并说明还有多少行没显示。"""
    result = "\n".join(f"第 {index} 行" for index in range(1, 6))
    preview = format_tool_result_preview(result)
    assert preview == (
        "第 1 行\n第 2 行\n第 3 行\n…（还有 2 行未显示，完整结果已传给模型）"
    )

    renderer, stream = _renderer()
    renderer.tool_result(_call(), result)
    output = stream.getvalue()
    assert "第 1 行" in output and "第 3 行" in output
    assert "第 4 行" not in output
    assert "还有 2 行未显示" in output


def test_tool_result_preview_truncates_long_lines() -> None:
    """单行内容过长时按字符截断，并标注后续省略。"""
    preview = format_tool_result_preview("x" * 500)
    assert len(preview) < 400
    assert preview.endswith("…（后续省略）")


def test_assistant_markdown_is_rendered_by_blocks() -> None:
    """助手文本按完整块渲染 Markdown，收齐的块在流式过程中立即输出。"""
    renderer, stream = _renderer()
    renderer.text("# 标题\n\n")
    # 第一块后面有空行，已经收齐，不需要等 finish
    assert "标题" in stream.getvalue()
    assert "# 标题" not in stream.getvalue()

    renderer.text("这是 **重点** 和 `code`\n\n")
    renderer.text("```python\nprint('hi')\n```\n")
    renderer.finish()

    output = stream.getvalue()
    assert "这是 重点 和 code" in output
    assert "**重点**" not in output
    assert "print('hi')" in output
    assert "```" not in output


def test_incomplete_markdown_is_flushed_on_finish() -> None:
    """没有空行收尾的最后一段在回合结束时也会渲染。"""
    renderer, stream = _renderer()
    renderer.text("最后一段 **加粗**")
    assert stream.getvalue() == ""
    renderer.finish()
    output = stream.getvalue()
    assert "最后一段 加粗" in output
    assert "**加粗**" not in output


def test_text_after_tool_gets_a_new_assistant_label() -> None:
    """工具调用前后的两段模型文本各有一个 `● xSgent` 标签。"""
    renderer, stream = _renderer()
    renderer.text("先调用工具")
    renderer.tool_call(_call())
    renderer.tool_result(_call(), "已写入 a.txt（2 字符）")
    renderer.text("完成了。")
    renderer.finish()

    output = stream.getvalue()
    assert output.count("● xSgent") == 2
    assert "先调用工具\n\n  ▸ 工具调用" in output
    assert "  ↳ 工具结果  已写入 a.txt（2 字符）\n\n● xSgent\n完成了。" in output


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


def test_usage_includes_model_permission_and_humanized_counts() -> None:
    """用量脚注带上模型/权限，并把大数字折成 K/M 单位。"""
    renderer, stream = _renderer()
    renderer.set_context(model="gpt-x", permission="read-only")
    renderer.usage(
        TokenUsage(prompt_tokens=17_165, completion_tokens=170, total_tokens=17_335),
        TokenUsage(prompt_tokens=125_100, completion_tokens=2_500, total_tokens=127_600),
    )
    output = stream.getvalue()
    assert "  · 模型 gpt-x · 权限 read-only\n" in output
    assert "  · 用量  本次  输入 17.2K / 输出 170 / 合计 17.3K\n" in output
    assert (" " * 10 + "累计  输入 125.1K / 输出 2.5K / 合计 127.6K\n") in output


def test_format_count_units() -> None:
    """计数使用 K/M/B 递进单位，并去掉多余的小数零。"""
    assert format_count(0) == "0"
    assert format_count(999) == "999"
    assert format_count(1_000) == "1K"
    assert format_count(17_165) == "17.2K"
    assert format_count(125_100) == "125.1K"
    assert format_count(1_000_000) == "1M"
    assert format_count(1_500_000) == "1.5M"
    assert format_count(2_000_000_000) == "2B"


def test_custom_names_are_used_in_labels() -> None:
    """用户/助手名称可配置，并反映在提示符和模型标签上。"""
    renderer, stream = _renderer(user_name="用户A", agent_name="xSgent")
    renderer.user("你好")
    renderer.text("你好，我在。")
    renderer.finish()

    output = stream.getvalue()
    assert output.startswith("用户A › 你好\n")
    assert "● xSgent" in output
    assert "● xsgent" not in output

    renderer.set_names(user_name="新用户", agent_name="新助手")
    renderer.user("换名字了")
    assert "新用户 › 换名字了" in stream.getvalue()
