"""属性测试：把修过的 bug 变成性质，并检查代码里的隐含不变量。

结构：
- 第一部分：每个已修复 bug 一条（或一组）性质，防止回归。
- 第二部分：纯函数的隐含不变量与已修复反例回归。
"""

from __future__ import annotations

import asyncio
import math
from typing import Any, cast

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st
from openai.types.chat import ChatCompletionMessageParam

from xsgent import cli
from xsgent.agent import title as title_mod
from xsgent.agent.compaction import (
    effective_keep_tokens,
    plan_keep_tail,
    render_transcript,
)
from xsgent.agent.context import (
    build_request_messages,
    estimate_messages_tokens,
    estimate_tokens,
)
from xsgent.agent.session import (
    MAX_SESSION_TITLE_CHARS,
    Session,
    checkpoint_message,
    is_checkpoint_message,
    normalize_session_title,
)
from xsgent.llm import ToolCall
from xsgent.render import format_count, tool_result_preview_parts
from xsgent.status import format_elapsed

settings.register_profile(
    "xsgent", suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large]
)
settings.load_profile("xsgent")

Msg = ChatCompletionMessageParam

# ---------------------------------------------------------------- 生成器

text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",)), max_size=60
)  # 中英混排、空白、控制字符都可能出现
words = st.text(alphabet="abc 中文\n\t\"'*_`", max_size=40)


def _user(content: str) -> Msg:
    return cast(Msg, {"role": "user", "content": content})


def _assistant(content: str) -> Msg:
    return cast(Msg, {"role": "assistant", "content": content})


@st.composite
def tool_group(draw: st.DrawFn, counter: list[int]) -> list[Msg]:
    """一组 assistant(tool_calls) + 每个调用对应的 tool 结果。"""
    n = draw(st.integers(min_value=1, max_value=3))
    ids = []
    for _ in range(n):
        counter[0] += 1
        ids.append(f"call_{counter[0]}")
    assistant = cast(
        Msg,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": i, "type": "function", "function": {"name": "read", "arguments": "{}"}}
                for i in ids
            ],
        },
    )
    results = [
        cast(
            Msg,
            {
                "role": "tool",
                "tool_call_id": i,
                "content": draw(st.text(alphabet="ab中 \n", max_size=600)),
            },
        )
        for i in ids
    ]
    return [assistant, *results]


@st.composite
def well_formed_history(draw: st.DrawFn) -> list[Msg]:
    """合法历史：若干轮，每轮 user 开头，中间若干工具组，可选一条 assistant 文本收尾。"""
    counter = [0]
    history: list[Msg] = []
    if draw(st.booleans()):
        history.append(checkpoint_message(draw(text)))
    for _ in range(draw(st.integers(min_value=1, max_value=5))):
        history.append(_user(draw(text)))
        for _ in range(draw(st.integers(min_value=0, max_value=3))):
            history.extend(draw(tool_group(counter)))
        if draw(st.booleans()):
            history.append(_assistant(draw(text)))
    return history


def _tool_pairing_ok(messages: list[Msg]) -> bool:
    """API 要求：每条 tool 消息都回应前面最近一条 assistant 的某个 tool_call，
    且每个 tool_call 都有结果（否则服务端直接 400）。"""
    pending: set[str] = set()
    for raw in messages:
        m = cast(dict[str, Any], raw)
        role = m.get("role")
        if role == "tool":
            if m.get("tool_call_id") not in pending:
                return False
            pending.discard(m["tool_call_id"])
            continue
        if pending:
            return False  # 上一个 assistant 的调用还没全部有结果
        if role == "assistant" and m.get("tool_calls"):
            pending = {c["id"] for c in m["tool_calls"]}
    return not pending


# ================================================================ 第一部分：已修复 bug

# --- 8c510c7：输入提示符带 ANSI 转义，被 readline 原样显示 ----------------------


@given(name=text)
def test_bug_8c510c7_input_prompt_never_adds_escape_sequences(
    name: str,
) -> None:
    # 无论终端环境如何，提示符都只是“名字 + 分隔符”，不额外加任何控制序列。
    # 旧 bug 只在真终端触发，所以这里强制模拟 TTY + 支持颜色的环境。
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
        mp.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
        mp.delenv("NO_COLOR", raising=False)
        mp.setenv("TERM", "xterm-256color")
        prompt = cli._input_prompt(name)
    assert prompt == f"{name} › "
    assert prompt.count("\x1b") == name.count("\x1b")


# --- fde57a0：标题曾混入助手自我介绍 ------------------------------------------


@given(
    history=st.lists(
        st.tuples(st.sampled_from(["user", "assistant", "checkpoint"]), text), max_size=8
    ),
    extra_assistant=st.lists(text, max_size=3),
)
def test_bug_fde57a0_title_excerpt_depends_only_on_first_real_user_message(
    history: list[tuple[str, str]], extra_assistant: list[str]
) -> None:
    def build(pairs: list[tuple[str, str]]) -> Session:
        s = Session(id="s", created_at="", cwd="")
        for role, content in pairs:
            if role == "checkpoint":
                s.messages.append(checkpoint_message(content))
            else:
                s.messages.append(cast(Msg, {"role": role, "content": content}))
        return s

    base = title_mod._conversation_excerpt(build(history))
    # 在任意位置插入助手消息都不能改变标题输入
    mixed = list(history)
    for i, content in enumerate(extra_assistant):
        mixed.insert(min(i * 2, len(mixed)), ("assistant", content))
    assert title_mod._conversation_excerpt(build(mixed)) == base
    # 正向刻画：等于首条“非检查点、去空白后非空”的 user 消息
    first = next((" ".join(c.split()) for r, c in history if r == "user" and c.split()), None)
    assert base == ("" if first is None else f"User request: {first[:800]}")


@given(history=st.lists(st.tuples(st.sampled_from(["user", "assistant"]), text), max_size=6))
def test_bug_fde57a0_title_request_sends_no_assistant_text(
    history: list[tuple[str, str]],
) -> None:
    """生成标题时发给模型的请求里只出现 user 原文，不出现任何 assistant 原文。"""
    marker_history = [
        (role, f"ASSIST{i}" if role == "assistant" else content)
        for i, (role, content) in enumerate(history)
    ]
    session = Session(id="s", created_at="", cwd="")
    for role, content in marker_history:
        session.messages.append(cast(Msg, {"role": role, "content": content}))
    sent: list[list[Msg]] = []

    class FakeLLM:
        async def stream_turn(self, messages: list[Msg]) -> Any:
            sent.append(messages)
            if False:  # pragma: no cover - 让它成为异步生成器
                yield None

    asyncio.run(title_mod.generate_session_title(cast(Any, FakeLLM()), session))
    for request in sent:
        body = "".join(str(m.get("content")) for m in request)
        assert "ASSIST" not in body


@given(history=st.lists(st.tuples(st.sampled_from(["user", "assistant", "checkpoint"]), text)))
def test_bug_titles_fallback_is_always_a_valid_title(history: list[tuple[str, str]]) -> None:
    session = Session(id="s", created_at="", cwd="")
    for role, content in history:
        session.messages.append(
            checkpoint_message(content)
            if role == "checkpoint"
            else cast(Msg, {"role": role, "content": content})
        )
    title = title_mod.fallback_title(session)
    if title:
        assert len(title) <= MAX_SESSION_TITLE_CHARS
        assert title == normalize_session_title(title)  # 已规范化：单行、无首尾空白
        assert "conversation_checkpoint" not in title


# --- 035e345：TUI Tab 补全 / 双击 Ctrl+C 退出 ---------------------------------
# Textual 挂载较慢：每个测试只启动一次 App，在里面跑 hypothesis 的多组样例。

_SLASH_LINES = st.one_of(
    st.sampled_from(sorted(cli.SLASH_COMMANDS)).flatmap(
        lambda c: st.integers(min_value=1, max_value=len(c)).map(lambda n: c[:n])
    ),
    st.sampled_from(["/permission ", "/permission w", "/name ", "/name a", "/goal ", "/model "]),
    text,
)


async def test_bug_035e345_tab_cycles_exactly_through_candidates() -> None:
    from textual.app import App, ComposeResult

    from xsgent.tui.widgets import PromptInput

    class Host(App[None]):
        def compose(self) -> ComposeResult:
            yield PromptInput(id="prompt")

    app = Host()
    async with app.run_test() as pilot:
        prompt = app.query_one(PromptInput)
        await pilot.pause()

        @settings(max_examples=150, suppress_health_check=[HealthCheck.function_scoped_fixture])
        @given(line=_SLASH_LINES, presses=st.integers(min_value=1, max_value=12))
        def check(line: str, presses: int) -> None:
            prompt.value = line
            # 多行输入框按 splitlines 规范换行（如 \x0c、\r）：以实际写入的内容为准
            line = prompt.value
            prompt.cursor_position = len(line)
            prompt._reset_completion()
            prompt.suggestion = ""  # 只验证候选循环；幽灵建议另有用例
            seen: list[str] = []
            for _ in range(presses):
                prompt.suggestion = ""
                prompt.action_complete()
                seen.append(prompt.value)
            candidates = (
                [c + " " for c in cli._slash_candidates(line)]
                if line.startswith("/") and " " not in line
                else [
                    line[: len(line) - len(tok)] + c
                    for tok in [line.rpartition(" ")[2]]
                    for c in cli._slash_candidates(line[: len(line) - len(tok)])
                    if c.startswith(tok)
                ]
                if line.startswith("/")
                else []
            )
            if not candidates:
                assert all(v == line for v in seen)  # 无候选（含普通聊天）时 Tab 不改输入
                return
            # 第 k 次 Tab 恰好选中第 (k-1) mod n 个候选：每个候选轮流出现，周期为 n
            assert seen == [candidates[k % len(candidates)] for k in range(presses)]
            assert prompt.cursor_position == len(prompt.value)

        check()

        prompt.disabled = True

        @given(line=_SLASH_LINES)
        def disabled_is_noop(line: str) -> None:
            prompt.value = line
            before = prompt.value  # 同上：以规范换行后的实际内容为准
            prompt.action_complete()
            assert prompt.value == before

        disabled_is_noop()


# 事件：("press", 距上次事件的秒数) 或 ("type", 文本)
_EVENTS = st.lists(
    st.one_of(
        st.tuples(st.just("press"), st.floats(min_value=0, max_value=5, allow_nan=False)),
        st.tuples(st.just("type"), st.text(min_size=1, max_size=5)),
    ),
    max_size=12,
)


async def test_bug_035e345_ctrl_c_exits_iff_two_presses_on_empty_prompt_within_window(
    monkeypatch: Any, tmp_path: Any
) -> None:
    from test_tui import _make_app  # 复用现有测试夹具

    from xsgent.tui import app as tui_app
    from xsgent.tui.widgets import PromptInput

    clock = [1000.0]
    monkeypatch.setattr(tui_app.time, "monotonic", lambda: clock[0])
    app, _ = _make_app(monkeypatch, tmp_path)
    exits: list[int] = []
    monkeypatch.setattr(app, "exit", lambda *a, **k: exits.append(1))
    monkeypatch.setattr(app, "set_timer", lambda *a, **k: None)  # 真实计时器不参与模型

    async with app.run_test():
        prompt = app.query_one("#prompt", PromptInput)

        @settings(max_examples=150)
        @given(events=_EVENTS)
        @example(events=[("press", 0.0), ("press", 2.0)])  # 窗口边界：恰好 2s 仍算连按
        @example(events=[("press", 0.0), ("press", 2.0001)])
        @example(events=[("press", 0.0), ("type", "x"), ("press", 0.1), ("press", 0.1)])
        def check(events: list[tuple[str, Any]]) -> None:
            exits.clear()
            app._exit_armed_at = None
            prompt.value = ""
            # 参考模型（规格）：空输入时，距离“上一次起效的空按”≤2s 的第二次按 → 退出；
            # 有输入时按下只清空并撤销待确认。
            armed: float | None = None
            value = ""
            expected = 0
            for kind, arg in events:
                if kind == "type":
                    prompt.value = arg
                    value = prompt.value  # 多行输入框会规范 \x0c 等分行符：以实际内容为准
                    continue
                clock[0] += arg
                if value:
                    value = ""
                    armed = None
                elif armed is not None and clock[0] - armed <= tui_app._EXIT_CONFIRM_SECONDS:
                    expected += 1
                else:
                    armed = clock[0]
                app.action_interrupt()
                assert prompt.value == value
            assert len(exits) == expected

        check()


# ================================================================ 第二部分：隐含不变量

# --- I1/I2：构造请求消息 --------------------------------------------------------


@given(history=well_formed_history(), budget=st.integers(min_value=1, max_value=3000))
def test_request_messages_preserve_tool_pairing_and_system_first(
    history: list[Msg], budget: int
) -> None:
    snapshot = [dict(cast(dict[str, Any], m)) for m in history]
    result = build_request_messages("sys", history, budget)
    msgs = result.messages
    assert cast(dict[str, Any], msgs[0]) == {"role": "system", "content": "sys"}
    assert _tool_pairing_ok(msgs[1:])  # I1：合法历史裁剪后仍合法
    assert [dict(cast(dict[str, Any], m)) for m in history] == snapshot  # I2：不改会话原始消息
    # I3：最新一条 user 消息永远在请求里
    last_user = next(m for m in reversed(history) if m["role"] == "user")
    assert last_user in msgs


@given(history=well_formed_history(), budget=st.integers(min_value=1, max_value=3000))
def test_request_messages_over_budget_only_when_latest_turn_is_already_minimal(
    history: list[Msg], budget: int
) -> None:
    """超预算时仅保留不可裁剪的检查点、规则通知、最新用户原文及当前补充。"""
    result = build_request_messages("sys", history, budget)
    if estimate_messages_tokens(result.messages) <= budget:
        return
    users = [m for m in history if m["role"] == "user"]
    # 独立计算最低必要的信息集合，不用被测裁剪器的内部实现作为 oracle。
    last_task = max(
        (i for i, m in enumerate(users)
         if not str(m.get("content") or "").startswith(
             ("[系统通知]", "[文件状态提示]", "[用户在你工作时补充]")
         )),
        default=0,
    )
    mandatory = [
        m for i, m in enumerate(users)
        if is_checkpoint_message(m)
        or str(m.get("content") or "").startswith("[系统通知]")
        or (i >= last_task and not str(m.get("content") or "").startswith("[文件状态提示]"))
    ]
    assert result.messages[1:] == mandatory


def test_request_messages_pairing_without_leading_user_message() -> None:
    """历史不以 user 开头时，裁剪仍须整组丢弃 assistant(tool_calls)+tool，保持配对合法。"""
    history = [
        cast(
            Msg,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "a", "type": "function", "function": {"name": "r", "arguments": "{}"}}
                ],
            },
        ),
        cast(Msg, {"role": "tool", "tool_call_id": "a", "content": "x" * 3000}),
    ]
    msgs = build_request_messages("sys", history, 40).messages
    assert _tool_pairing_ok(msgs[1:])


# --- I4：压缩的保留尾部 ---------------------------------------------------------


@given(
    history=well_formed_history(),
    keep=st.integers(min_value=0, max_value=4000),
    force=st.booleans(),
)
def test_compaction_tail_never_splits_a_tool_group(
    history: list[Msg], keep: int, force: bool
) -> None:
    start = plan_keep_tail(history, keep, force=force)
    assert 0 <= start <= len(history)
    if start < len(history):
        assert cast(dict[str, Any], history[start])["role"] != "tool"
        assert _tool_pairing_ok(history[start:])
    assert _tool_pairing_ok(history[:start])


@given(max_ctx=st.integers(min_value=1, max_value=10**7), keep=st.integers(-(10**6), 10**7))
def test_effective_keep_tokens_is_clamped(max_ctx: int, keep: int) -> None:
    value = effective_keep_tokens(max_ctx, keep)
    assert 0 <= value <= max(1, max_ctx // 4)


@given(
    contents=st.lists(st.text(max_size=3000), min_size=1, max_size=6),
    max_tokens=st.integers(min_value=300, max_value=5000),
)
def test_render_transcript_fits_budget_for_realistic_budgets(
    contents: list[str], max_tokens: int
) -> None:
    transcript = render_transcript([_user(c) for c in contents], max_tokens)
    assert estimate_tokens(transcript) <= max_tokens


@given(
    content=st.text(alphabet="ab中 \n", max_size=1200),
    max_tokens=st.integers(min_value=1, max_value=299),
)
@example(content="中" * 1000, max_tokens=128)
@example(content="中" * 100, max_tokens=1)
def test_render_transcript_fits_tiny_budget(content: str, max_tokens: int) -> None:
    """即使 max_tokens 极小（含 1 token），render_transcript 也必须严格遵守预算。"""
    transcript = render_transcript([_user(content)], max_tokens)
    assert estimate_tokens(transcript) <= max_tokens


# --- I5：Token 估算 -------------------------------------------------------------


@given(a=text, b=text)
def test_estimate_tokens_monotone_and_subadditive(a: str, b: str) -> None:
    assert estimate_tokens(a + b) >= max(estimate_tokens(a), estimate_tokens(b)) - 1
    assert estimate_tokens(a + b) <= estimate_tokens(a) + estimate_tokens(b) + 1
    assert (estimate_tokens(a) == 0) == (a == "")


# --- I6：会话标题 ---------------------------------------------------------------


@given(value=text)
def test_normalize_session_title_is_idempotent_and_bounded(value: str) -> None:
    assume(value.split())
    once = normalize_session_title(value)
    assert normalize_session_title(once) == once
    assert 0 < len(once) <= MAX_SESSION_TITLE_CHARS
    assert "\n" not in once and once == once.strip()


@given(value=words)
def test_clean_title_output_is_valid_or_empty(value: str) -> None:
    out = title_mod.clean_title(value)
    assert out == "" or (len(out) <= MAX_SESSION_TITLE_CHARS and out == out.strip())


@given(
    value=st.text(
        alphabet="abc中文Title:标题：\"'*_` ",
        max_size=60,
    )
)
@example(value="Title: Title: x")
@example(value='标题： "Title: \'标题: hello\'"')
def test_clean_title_idempotent(value: str) -> None:
    """clean_title 应循环剥离外层前缀与引号直至收敛，满足严格幂等。"""
    once = title_mod.clean_title(value)
    assert title_mod.clean_title(once) == once


@given(content=text)
def test_checkpoint_roundtrip(content: str) -> None:
    assert is_checkpoint_message(checkpoint_message(content))
    assert not is_checkpoint_message(_user(content)) or content.startswith(
        "<conversation_checkpoint>\n"
    )


# --- I7：展示格式化 -------------------------------------------------------------


def _parse_count(s: str) -> float:
    units = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12, "P": 1e15}
    return float(s[:-1]) * units[s[-1]] if s[-1] in units else float(s)


@given(a=st.integers(0, 10**18), b=st.integers(0, 10**18))
def test_format_count_is_monotone_and_close(a: int, b: int) -> None:
    pa, pb = _parse_count(format_count(a)), _parse_count(format_count(b))
    if a <= b:
        assert pa <= pb
    assert math.isclose(pa, a, rel_tol=0.051, abs_tol=0.5) or a >= 10**18 // 1000


@given(seconds=st.floats(min_value=0, max_value=10**7), precise=st.booleans())
def test_format_elapsed_is_monotone_in_value(seconds: float, precise: bool) -> None:
    def parse(s: str) -> float:
        if s.endswith("s") and "m" not in s:
            return float(s[:-1])
        if "h" in s:
            h, m = s[:-1].split("h")
            return int(h) * 3600 + int(m) * 60
        m, sec = s[:-1].split("m")
        return int(m) * 60 + int(sec)

    shown = parse(format_elapsed(seconds, precise=precise))
    assert abs(shown - seconds) <= (60 if seconds >= 3600 else 1)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -1.5])
@pytest.mark.parametrize("precise", [False, True])
def test_format_elapsed_nan(bad: float, precise: bool) -> None:
    """非有限值或负数秒数应安全兜底为 0s/0.0s，绝不抛 ValueError/OverflowError。"""
    assert format_elapsed(bad, precise=precise) == ("0.0s" if precise else "0s")


@given(
    result=st.text(max_size=2000),
    max_lines=st.integers(1, 20),
    max_chars=st.integers(1, 500),
)
def test_tool_result_preview_bounds(result: str, max_lines: int, max_chars: int) -> None:
    preview, suffix = tool_result_preview_parts(result, max_lines=max_lines, max_chars=max_chars)
    assert len(preview) <= max_chars
    assert len(preview.splitlines()) <= max_lines
    assert (suffix == "") == (
        len(result.splitlines()) <= max_lines and len("\n".join(result.splitlines())) <= max_chars
    )


@given(args=st.text(max_size=3000), max_chars=st.integers(1, 1000))
def test_format_tool_call_bounded(args: str, max_chars: int) -> None:
    from xsgent.agent.approval import format_tool_call

    out = format_tool_call(ToolCall(id="1", name="t", arguments=args), max_chars=max_chars)
    assert len(out) <= len("t ") + max_chars + len("…（参数较长，显示已截断）")
