"""终端排版测试：角色标签、Markdown、工具预览、用量格式与名称。"""

from __future__ import annotations

import json
import re
import time
from io import StringIO
from typing import Any

from rich.console import Console

from xsgent.llm import TokenUsage, ToolCall
from xsgent.render import (
    StatusLine,
    TerminalRenderer,
    TerminalStatusDisplay,
    default_status_enabled,
    format_count,
    format_tool_result_preview,
)
from xsgent.status import StatusActivity, StatusPhase, StatusTracker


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
    assert preview == ("第 1 行\n第 2 行\n第 3 行\n…（还有 2 行未显示，完整结果已传给模型）")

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


class _FakeClock:
    """可手动推进的假时钟。"""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class _RecordingDisplay:
    """记录生命周期调用顺序的假状态行显示。"""

    def __init__(self) -> None:
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    def pause(self) -> None:
        self.events.append("pause")

    def resume(self) -> None:
        self.events.append("resume")

    def stop(self) -> None:
        self.events.append("stop")


def _status_renderer(
    *, enabled: bool = True, tracker: StatusTracker | None = None
) -> tuple[TerminalRenderer, StringIO, _RecordingDisplay, _FakeClock]:
    """造一个注入假状态显示与假时钟的渲染器，便于断言耗时与暂停顺序。"""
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
    display = _RecordingDisplay()
    clock = _FakeClock()
    renderer = TerminalRenderer(
        console,
        status_enabled=enabled,
        status_display=display,
        status_tracker=tracker if tracker is not None else StatusTracker(now=clock),
    )
    return renderer, stream, display, clock


def _strip_ansi(text: str) -> str:
    """去掉 ANSI 转义序列，只留终端可读文本，便于断言状态行内容。"""
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)


def _tty_status_renderer() -> tuple[TerminalRenderer, StringIO, StatusTracker]:
    """造一个带真实终端状态行的渲染器，通过 Live 输出捕获状态行文本。"""
    stream = StringIO()
    console = Console(
        file=stream,
        force_terminal=True,
        width=120,
        color_system=None,
        _environ={"TERM": "xterm-256color"},
    )
    tracker = StatusTracker()
    renderer = TerminalRenderer(console, status_enabled=True, status_tracker=tracker)
    return renderer, stream, tracker


def _wait_for_live_text(stream: StringIO, needle: str, *, timeout: float = 2.0) -> str:
    """等 Live 自动刷新（10Hz）把目标文本写进流，返回去掉 ANSI 后的全部文本。"""
    deadline = time.monotonic() + timeout
    plain = _strip_ansi(stream.getvalue())
    while needle not in plain and time.monotonic() < deadline:
        time.sleep(0.02)
        plain = _strip_ansi(stream.getvalue())
    return plain


def test_status_lifecycle_pauses_during_approval() -> None:
    """审批等待开始暂停状态行，离开审批后恢复，回合结束收尾。"""
    renderer, _stream, display, _clock = _status_renderer()
    renderer.start_status()
    renderer.status(StatusPhase.THINKING)
    renderer.status(StatusPhase.TOOL_RUNNING, "write_file")
    renderer.status(StatusPhase.AWAITING_APPROVAL, "write_file")
    renderer.status(StatusPhase.TOOL_RUNNING, "write_file")
    renderer.finish(completed=True)

    assert display.events == ["start", "pause", "resume", "stop"]


def test_finish_prints_elapsed_footnote_only_for_completed_tty_turn() -> None:
    """启用状态行且正常完成时，finish 打印独立耗时行；非 TTY 不打印。"""
    renderer, stream, _display, clock = _status_renderer()
    renderer.start_status()
    renderer.status(StatusPhase.THINKING)
    clock.advance(4.2)
    renderer.finish(completed=True)
    assert stream.getvalue().endswith("  · 耗时  4.2s\n\n")
    assert renderer.cancel_message() == "已取消本轮（耗时 4.2s）。"

    # 默认非终端渲染器：即使调用了 start_status，也不输出耗时
    plain_renderer, plain_stream = _renderer()
    plain_renderer.start_status()
    plain_renderer.finish(completed=True)
    assert plain_stream.getvalue() == ""
    assert plain_renderer.cancel_message() == "已取消本轮。"


def test_cancel_and_error_do_not_print_elapsed_footnote() -> None:
    """取消或出错时 finish 不打印耗时行；取消提示可单独附上耗时。"""
    renderer, stream, _display, clock = _status_renderer()
    renderer.start_status()
    clock.advance(12.3)
    renderer.finish(completed=False)

    output = stream.getvalue()
    assert "耗时" not in output
    assert renderer.cancel_message() == "已取消本轮（耗时 12.3s）。"
    assert renderer.cancel_message(include_round=False) == "已取消（耗时 12.3s）。"


def test_manual_compact_can_stop_status_and_print_elapsed() -> None:
    """手动压缩复用状态行：先打印结果信息，再收掉状态行并附耗时。"""
    renderer, stream, display, clock = _status_renderer()
    renderer.start_status()
    renderer.status(StatusPhase.COMPACTING)
    renderer.info("已压缩上下文：2 条消息 → 摘要")
    clock.advance(2.5)
    renderer.stop_status(completed=True)

    output = stream.getvalue()
    assert "已压缩上下文：2 条消息 → 摘要\n" in output
    assert "  · 耗时  2.5s\n" in output
    assert display.events == ["start", "stop"]


def test_status_line_renders_rich_text() -> None:
    """StatusLine 渲染为不换行的 Text，spinner 与阶段词加粗青色。"""
    tracker = StatusTracker()
    tracker.begin_turn()
    line = StatusLine(tracker, unicode=False).__rich__()

    assert line.plain[0] in "|/-\\"
    assert "思考中" in line.plain
    assert "本轮" in line.plain
    assert "Ctrl-C 取消" in line.plain
    assert line.no_wrap is True
    assert line.spans[0].style == "bold cyan"


def test_default_status_enabled_requires_terminal_and_respects_env(
    monkeypatch: Any,
) -> None:
    """状态行只默认在真实终端开启，并尊重 XSGENT_STATUS 与 TERM=dumb。"""
    monkeypatch.delenv("XSGENT_STATUS", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    tty = Console(file=StringIO(), force_terminal=True, width=80)
    assert default_status_enabled(tty) is True

    monkeypatch.setenv("XSGENT_STATUS", "off")
    assert default_status_enabled(tty) is False
    monkeypatch.delenv("XSGENT_STATUS")

    monkeypatch.setenv("TERM", "dumb")
    assert default_status_enabled(tty) is False
    monkeypatch.delenv("TERM")

    plain = Console(file=StringIO(), force_terminal=False)
    assert default_status_enabled(plain) is False


def test_terminal_status_display_disabled_writes_nothing() -> None:
    """关闭状态行时不写任何字符；终端 Live 生命周期可正常启停。"""
    stream = StringIO()
    console = Console(file=stream, force_terminal=False, width=80)
    tracker = StatusTracker()
    tracker.begin_turn()
    display = TerminalStatusDisplay(console, tracker, enabled=False)
    display.start()
    display.pause()
    display.resume()
    display.stop()
    assert stream.getvalue() == ""

    tty_stream = StringIO()
    tty_console = Console(
        file=tty_stream,
        force_terminal=True,
        width=80,
        color_system=None,
        _environ={"TERM": "xterm-256color"},
    )
    live_display = TerminalStatusDisplay(tty_console, tracker, enabled=True)
    live_display.start()
    tty_console.print("正文")
    live_display.stop()
    output = tty_stream.getvalue()
    assert "正文" in output
    assert "思考中" in output


def test_startup_banner_and_idle_status() -> None:
    """启动横幅始终打印；空闲提示行只在启用状态行时打印。"""
    renderer, stream, _display, _clock = _status_renderer(enabled=True)
    renderer.banner("v0.1.0 · 模型 m · 权限 workspace-write", "会话：s1 · 标题：测试")
    renderer.idle_status("模型 m · 权限 workspace-write · /help 命令")

    output = stream.getvalue()
    assert "▌ xSgent v0.1.0 · 模型 m · 权限 workspace-write\n" in output
    assert "▌ 会话：s1 · 标题：测试\n" in output
    assert "  · 模型 m · 权限 workspace-write · /help 命令\n" in output

    # 关闭状态行时横幅仍保留（启动信息），空闲提示行不打印
    plain_renderer, plain_stream = _renderer()
    plain_renderer.banner("v0.1.0", "会话：s2")
    plain_renderer.idle_status("不应出现")
    plain_output = plain_stream.getvalue()
    assert "▌ xSgent v0.1.0" in plain_output
    assert "不应出现" not in plain_output


def test_terminal_renderer_activity_updates_status_line() -> None:
    """activity 写入细分活动后，状态行输出包含活动文案与详情。"""
    renderer, stream, tracker = _tty_status_renderer()
    renderer.start_status()
    renderer.activity(StatusActivity.READING, "foo.py")
    snapshot = tracker.snapshot()
    assert snapshot.activity is StatusActivity.READING
    assert snapshot.activity_detail == "foo.py"
    plain = _wait_for_live_text(stream, "阅读中 foo.py")
    renderer.stop_status(completed=False)
    assert "阅读中 foo.py" in plain
    assert "阅读中 foo.py" in _strip_ansi(stream.getvalue())


def test_terminal_renderer_step_tokens_in_status_line_and_real_usage() -> None:
    """step_start/step_update 在状态行显示估算 token，step_usage 换成真实值并输出摘要。"""
    renderer, stream, tracker = _tty_status_renderer()
    renderer.start_status()
    renderer.step_start(8200)
    renderer.step_update(356)
    snapshot = tracker.snapshot()
    assert snapshot.tokens_up == 8200
    assert snapshot.tokens_down == 356
    assert snapshot.tokens_estimated is True
    plain = _wait_for_live_text(stream, "↑ 8.2k ↓ 356")
    renderer.stop_status(completed=False)
    assert "↑ 8.2k ↓ 356" in plain

    # 真实用量返回后替换估算值，并附上缓存命中与思考 token
    tracker2 = StatusTracker()
    renderer2, stream2, _display, _clock = _status_renderer(tracker=tracker2)
    renderer2.start_status()
    renderer2.step_start(9000)
    renderer2.step_update(400)
    usage = TokenUsage(
        prompt_tokens=8200,
        completion_tokens=356,
        total_tokens=8556,
        cached_tokens=6100,
        reasoning_tokens=120,
    )
    renderer2.step_usage(usage, 3.4)
    snapshot2 = tracker2.snapshot()
    assert snapshot2.tokens_up == 8200
    assert snapshot2.tokens_down == 356
    assert snapshot2.tokens_estimated is False

    output = stream2.getvalue()
    assert "  · 耗时 3.4s · ↑ 8.2k ↓ 356（缓存命中 6.1k，思考 120）\n" in output
    assert "9k" not in output  # 不再显示估算上行
    renderer2.stop_status(completed=False)


def test_terminal_renderer_step_usage_short_elapsed_and_no_extras() -> None:
    """耗时极短时显示 0.0s，没有缓存/思考 token 时不附注括号。"""
    tracker = StatusTracker()
    renderer, stream, _display, _clock = _status_renderer(tracker=tracker)
    renderer.start_status()
    renderer.step_start(120)
    usage = TokenUsage(prompt_tokens=120, completion_tokens=8, total_tokens=128)
    renderer.step_usage(usage, 0.02)

    output = stream.getvalue()
    assert "  · 耗时 0.0s · ↑ 120 ↓ 8\n" in output
    assert "（" not in output
    assert tracker.snapshot().tokens_estimated is False
    assert tracker.snapshot().tokens_down == 8
    renderer.stop_status(completed=False)
