"""改文件的增删视图与系统消息的默认展开规则（TUI 与 Web 共用）。"""

from __future__ import annotations

import json

from xsgent.llm import ToolCall
from xsgent.tui.formatting import CHANGE_VIEW_LINES, change_view, opens_by_default


def _call(name: str, **args: str) -> ToolCall:
    return ToolCall("c1", name, json.dumps(args))


def test_edit_result_becomes_change_view_without_trailing_notes() -> None:
    """edit_file 结果里的 diff 被取出来并统计增删；后面的语法检查说明不算进 diff。"""
    result = (
        "已编辑 a.py（替换 1 处）\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n x\n-y\n+z\n"
        "\n⚠ 语法检查：第 2 行有问题"
    )
    change = change_view(_call("edit_file", path="a.py"), result)
    assert change is not None
    assert (change.added, change.removed, change.new_file) == (1, 1, False)
    assert change.lines[-1] == "+z"


def test_new_file_shows_content_as_additions() -> None:
    """新建文件：按调用参数里的内容逐行显示为新增，过长截断。"""
    content = "\n".join(f"行{n}" for n in range(CHANGE_VIEW_LINES + 5))
    change = change_view(
        _call("write_file", path="b.txt", content=content), "已写入 b.txt（9 字符）"
    )
    assert change is not None and change.new_file and change.truncated
    assert change.added == CHANGE_VIEW_LINES + 5
    assert change.lines[2] == "+行0"


def test_no_change_view_for_errors_other_tools_or_unchanged_files() -> None:
    assert change_view(_call("edit_file", path="a"), "错误：没有找到 old_string") is None
    assert change_view(_call("run_command", command="ls"), "--- a\n+++ b\n@@ x") is None
    unchanged = "已写入 a.txt（3 字符，内容与原文件相同）"
    assert change_view(_call("write_file", path="a.txt", content="abc"), unchanged) is None


def test_thinking_opens_by_default_but_long_prompts_stay_folded() -> None:
    """思考过程总是展开；短的多行输出展开；标了“点击展开”的长文（系统提示词）收起。"""
    long_text = "\n".join(str(n) for n in range(40))
    assert opens_by_default("💭 思考过程（300 字）· 最后\n" + long_text)
    assert opens_by_default("命令输出\n一\n二")
    assert not opens_by_default("命令输出\n" + long_text)
    assert not opens_by_default("系统提示词；点击展开\n短")
