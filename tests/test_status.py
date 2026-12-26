"""任务活动状态内核测试：阶段迁移、计时口径、审批暂停与文本格式化。"""

from __future__ import annotations

from xsgent.status import (
    StatusActivity,
    StatusPhase,
    StatusSnapshot,
    StatusTracker,
    activity_for_tool,
    activity_frames,
    activity_glyph,
    activity_static_glyph,
    format_elapsed,
    format_status_line,
    format_tokens,
    phase_label,
    snapshot_shows_tokens,
    spinner_glyph,
    status_glyph,
    status_label,
)


class _Clock:
    """可手动推进的假单调时钟。"""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def test_phase_transitions_and_clocks() -> None:
    """阶段耗时在阶段切换时重置，总耗时跨阶段累加；同阶段换 detail 不重置。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)

    idle = tracker.snapshot()
    assert idle.phase is StatusPhase.IDLE
    assert idle.active is False

    tracker.begin_turn()
    snapshot = tracker.snapshot()
    assert snapshot.active is True
    assert snapshot.phase is StatusPhase.THINKING
    assert snapshot.turn_elapsed == 0.0
    assert snapshot.phase_elapsed == 0.0

    clock.advance(3)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 3.0
    assert snapshot.phase_elapsed == 3.0

    tracker.enter(StatusPhase.RESPONDING)
    clock.advance(2)
    snapshot = tracker.snapshot()
    assert snapshot.phase is StatusPhase.RESPONDING
    assert snapshot.turn_elapsed == 5.0
    assert snapshot.phase_elapsed == 2.0

    tracker.enter(StatusPhase.TOOL_RUNNING, "read_file")
    clock.advance(1)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 6.0
    assert snapshot.phase_elapsed == 1.0

    # 同是工具阶段但换了工具：阶段计时从新工具开始
    tracker.enter(StatusPhase.TOOL_RUNNING, "write_file")
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 6.0
    assert snapshot.phase_elapsed == 0.0
    clock.advance(2)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 8.0
    assert snapshot.phase_elapsed == 2.0

    # 非工具阶段的 detail 变化不重置阶段计时
    tracker.enter(StatusPhase.THINKING, "第 2 轮")
    clock.advance(1)
    tracker.enter(StatusPhase.THINKING, "第 3 轮")
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 9.0
    assert snapshot.phase_elapsed == 1.0

    assert tracker.finish() == 9.0
    finished = tracker.snapshot()
    assert finished.active is False
    assert finished.phase is StatusPhase.IDLE
    assert finished.turn_elapsed == 9.0
    assert finished.phase_elapsed == 0.0

    # 结束后的迟到事件与再次 finish 都不改变结果
    tracker.enter(StatusPhase.THINKING)
    assert tracker.snapshot().phase is StatusPhase.IDLE
    assert tracker.finish() == 9.0


def test_approval_pause_is_excluded_from_elapsed() -> None:
    """审批等待期间总耗时和阶段耗时都冻结，离开审批后继续。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    clock.advance(1)
    tracker.enter(StatusPhase.TOOL_RUNNING, "write_file")
    clock.advance(1)

    tracker.enter(StatusPhase.AWAITING_APPROVAL, "write_file")
    clock.advance(30)  # 用户在审批提示前思考 30 秒
    snapshot = tracker.snapshot()
    assert snapshot.phase is StatusPhase.AWAITING_APPROVAL
    assert snapshot.turn_elapsed == 2.0  # 等待审批不计入
    assert snapshot.phase_elapsed == 0.0

    tracker.enter(StatusPhase.TOOL_RUNNING, "write_file")
    snapshot = tracker.snapshot()
    assert snapshot.phase is StatusPhase.TOOL_RUNNING
    assert snapshot.turn_elapsed == 2.0
    assert snapshot.phase_elapsed == 0.0
    clock.advance(1)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 3.0
    assert snapshot.phase_elapsed == 1.0
    assert tracker.finish() == 3.0


def test_format_elapsed_variants() -> None:
    """运行中用整数秒，结束汇总在分钟以下保留一位小数。"""
    assert format_elapsed(0) == "0s"
    assert format_elapsed(3.9) == "3s"
    assert format_elapsed(3.94, precise=True) == "3.9s"
    assert format_elapsed(0.04, precise=True) == "0.0s"
    assert format_elapsed(59.96, precise=True) == "1m00s"
    assert format_elapsed(65) == "1m05s"
    assert format_elapsed(3599, precise=True) == "59m59s"
    assert format_elapsed(3600) == "1h00m"
    assert format_elapsed(3725) == "1h02m"
    assert format_elapsed(-5) == "0s"


def test_phase_labels() -> None:
    """工具与审批阶段带工具名，其余阶段只用固定文案。"""
    assert phase_label(StatusPhase.THINKING) == "思考中"
    assert phase_label(StatusPhase.RESPONDING) == "生成中"
    assert phase_label(StatusPhase.TOOL_RUNNING, "run_command") == "调用工具 run_command"
    assert phase_label(StatusPhase.TOOL_RUNNING) == "调用工具"
    assert phase_label(StatusPhase.AWAITING_APPROVAL, "write_file") == "等待审批 write_file"
    assert phase_label(StatusPhase.COMPACTING, "忽略") == "压缩上下文"
    assert phase_label(StatusPhase.EVALUATING) == "评估目标"


def test_format_status_line_phases_and_truncation() -> None:
    """单行忙碌行包含 spinner、阶段词、阶段耗时、本轮耗时与中断提示。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    clock.advance(3)
    snapshot = tracker.snapshot()
    assert format_status_line(snapshot, frame=0) == ("⠋ 思考中 3s · 本轮 3s · Ctrl-C 取消")
    assert format_status_line(snapshot, frame=1, unicode=False) == (
        "/ 思考中 3s · 本轮 3s · Ctrl-C 取消"
    )

    tracker.enter(StatusPhase.TOOL_RUNNING, "run_command")
    clock.advance(2)
    snapshot = tracker.snapshot()
    assert format_status_line(snapshot, frame=2) == (
        "⠹ 调用工具 run_command 2s · 本轮 5s · Ctrl-C 取消"
    )

    tracker.enter(StatusPhase.COMPACTING)
    clock.advance(1)
    assert format_status_line(tracker.snapshot(), frame=0) == (
        "⠋ 压缩上下文 1s · 本轮 6s · Ctrl-C 取消"
    )

    tracker.enter(StatusPhase.EVALUATING)
    clock.advance(1)
    snapshot = tracker.snapshot()
    assert format_status_line(snapshot, frame=0) == ("⠋ 评估目标 1s · 本轮 7s · Ctrl-C 取消")

    truncated = format_status_line(snapshot, width=10)
    assert len(truncated) == 10
    assert truncated.endswith("…")
    assert format_status_line(snapshot, width=0) == ""

    tracker.finish()
    assert format_status_line(tracker.snapshot(), frame=0) == ""


def test_activity_for_tool_mappings_and_safe_fallback() -> None:
    """工具名与参数映射到细分活动与详情，未知工具与坏 JSON 安全降级。"""
    assert activity_for_tool("read_file", '{"path": "src/a.py"}') == (
        StatusActivity.READING,
        "src/a.py",
    )
    assert activity_for_tool("read_file", '{"path": "/repo/src/a.py"}', root="/repo") == (
        StatusActivity.READING,
        "src/a.py",
    )
    assert activity_for_tool("read_file", {"path": "./src/a.py"}) == (
        StatusActivity.READING,
        "src/a.py",
    )
    assert activity_for_tool("read_symbol", {"path": "src/a.py"}) == (
        StatusActivity.READING,
        "src/a.py",
    )

    assert activity_for_tool("grep", '{"pattern": "TODO"}') == (
        StatusActivity.SEARCHING,
        "TODO",
    )
    assert activity_for_tool("glob", {"pattern": "*.py"}) == (
        StatusActivity.SEARCHING,
        "*.py",
    )
    assert activity_for_tool("list_dir", {"path": "src"}) == (
        StatusActivity.SEARCHING,
        "src",
    )
    assert activity_for_tool("web_search", {"query": "xsgent 状态"}) == (
        StatusActivity.SEARCHING,
        "xsgent 状态",
    )
    assert activity_for_tool("web_fetch", {"url": "https://example.org/docs/guide"}) == (
        StatusActivity.SEARCHING,
        "example.org/docs/guide",
    )

    assert activity_for_tool("edit_file", {"path": "a.py"}) == (
        StatusActivity.EDITING,
        "a.py",
    )
    assert activity_for_tool("write_file", {"path": "b.py"}) == (
        StatusActivity.EDITING,
        "b.py",
    )

    assert activity_for_tool("run_command", {"command": "ls -la"}) == (
        StatusActivity.EXECUTING,
        "ls -la",
    )
    assert activity_for_tool("run_command", {"command": "pytest -q"}) == (
        StatusActivity.VERIFYING,
        "pytest -q",
    )
    assert activity_for_tool("run_command", {"command": "make"}) == (
        StatusActivity.VERIFYING,
        "make",
    )
    assert activity_for_tool("run_command", {"command": "ruff check ."}) == (
        StatusActivity.VERIFYING,
        "ruff check .",
    )
    assert activity_for_tool("run_command", {"command": "pyright"}) == (
        StatusActivity.VERIFYING,
        "pyright",
    )
    # 去掉 cd / 环境变量 / sudo 前导后仍能识别验证命令
    assert activity_for_tool("run_command", {"command": "cd /repo && pytest -q"}) == (
        StatusActivity.VERIFYING,
        "cd /repo && pytest -q",
    )
    assert activity_for_tool("run_command", {"command": "FOO=1 sudo ctest -j4"}) == (
        StatusActivity.VERIFYING,
        "FOO=1 sudo ctest -j4",
    )
    assert activity_for_tool("run_command", {"command": "echo hello"}) == (
        StatusActivity.EXECUTING,
        "echo hello",
    )

    assert activity_for_tool("subagent", {"role": "reviewer", "prompt": "看看"}) == (
        StatusActivity.DELEGATING,
        "reviewer",
    )
    assert activity_for_tool("swarm", {"worker": "researcher"}) == (
        StatusActivity.DELEGATING,
        "researcher",
    )

    # 未知工具落到执行且用工具名作详情；坏 JSON 参数不抛异常
    assert activity_for_tool("mystery_tool", {"x": 1}) == (
        StatusActivity.EXECUTING,
        "mystery_tool",
    )
    assert activity_for_tool("mystery_tool", None) == (
        StatusActivity.EXECUTING,
        "mystery_tool",
    )
    assert activity_for_tool("run_command", "{not-json") == (
        StatusActivity.EXECUTING,
        "",
    )
    assert activity_for_tool("todo_write", {"todos": []}) == (
        StatusActivity.EDITING,
        "任务清单",
    )


def test_activity_animation_frames_cycles_and_static_modes() -> None:
    """每个活动有完整周期帧，10Hz 轮转；ASCII 回退、静态模式与审批冻结。"""
    for activity in StatusActivity:
        frames = activity_frames(activity, unicode=True)
        assert frames
        for index, expected in enumerate(frames):
            assert activity_glyph(activity, index) == expected
        # 帧号按周期取模，能循环回到开头
        assert activity_glyph(activity, len(frames)) == activity_glyph(activity, 0)
        assert activity_glyph(activity, len(frames) + 1) == activity_glyph(activity, 1)

        ascii_frames = activity_frames(activity, unicode=False)
        assert ascii_frames == tuple("|/-\\")
        assert activity_static_glyph(activity, unicode=False) == (
            "-" if activity is StatusActivity.IDLE else "|"
        )
        static = activity_static_glyph(activity)
        for frame in range(4):
            assert activity_glyph(activity, frame, animate=False) == static
            assert activity_glyph(
                activity, frame, unicode=False, animate=False
            ) == activity_static_glyph(activity, unicode=False)
            if activity in (StatusActivity.AWAITING_APPROVAL, StatusActivity.AWAITING_USER):
                # 等待审批 / 等待回答不随帧变化，即使 animate=True 也定格
                assert activity_glyph(activity, frame, unicode=False) == "|"
                if activity is StatusActivity.AWAITING_APPROVAL:
                    assert activity_glyph(activity, frame) == "⏸"
            else:
                assert activity_glyph(activity, frame, unicode=False) == ascii_frames[frame % 4]

    assert activity_frames(StatusActivity.AWAITING_APPROVAL, unicode=True) == ("⏸",)
    assert activity_frames(StatusActivity.AWAITING_USER, unicode=True) == ("❓",)
    assert activity_frames(StatusActivity.RESPONDING, unicode=True)[0] == "⠋"
    assert activity_frames(StatusActivity.SEARCHING, unicode=True) == tuple("◜◝◞◟")
    assert activity_frames(StatusActivity.VERIFYING, unicode=True) == tuple("◴◷◶◵")
    assert activity_glyph(StatusActivity.AWAITING_APPROVAL, 7) == "⏸"

    assert spinner_glyph(0) == "⠋"
    assert spinner_glyph(10) == "⠋"
    assert spinner_glyph(1, unicode=False) == "/"
    assert spinner_glyph(4, unicode=False) == "|"


def test_tracker_enter_activity_fields_and_phase_mapping() -> None:
    """enter_activity 写入活动/详情并映射旧阶段，IDLE 与未开始时被忽略。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)

    tracker.enter_activity(StatusActivity.READING, "过早")
    assert tracker.snapshot().activity is StatusActivity.IDLE

    tracker.begin_turn()
    tracker.enter_activity(StatusActivity.READING, "foo.py")
    snapshot = tracker.snapshot()
    assert snapshot.activity is StatusActivity.READING
    assert snapshot.activity_detail == "foo.py"
    assert snapshot.phase is StatusPhase.TOOL_RUNNING
    assert snapshot.detail == "foo.py"

    tracker.enter_activity(StatusActivity.THINKING, "看代码")
    snapshot = tracker.snapshot()
    assert snapshot.activity is StatusActivity.THINKING
    assert snapshot.phase is StatusPhase.THINKING
    assert snapshot.activity_detail == "看代码"

    # 评估阶段里的验证活动保留旧阶段 EVALUATING
    tracker.enter(StatusPhase.EVALUATING)
    tracker.enter_activity(StatusActivity.VERIFYING, "pytest -q")
    snapshot = tracker.snapshot()
    assert snapshot.phase is StatusPhase.EVALUATING
    assert snapshot.activity is StatusActivity.VERIFYING
    assert snapshot.activity_detail == "pytest -q"

    tracker.enter_activity(StatusActivity.COMPACTING)
    assert tracker.snapshot().phase is StatusPhase.COMPACTING
    tracker.enter_activity(StatusActivity.IDLE, "忽略")
    snapshot = tracker.snapshot()
    assert snapshot.activity is StatusActivity.COMPACTING
    assert snapshot.phase is StatusPhase.COMPACTING

    # 旧 enter 把活动清回 IDLE，保留旧阶段语义
    tracker.enter(StatusPhase.THINKING, "旧阶段")
    snapshot = tracker.snapshot()
    assert snapshot.activity is StatusActivity.IDLE
    assert snapshot.activity_detail == ""
    assert snapshot.phase is StatusPhase.THINKING
    assert snapshot.detail == "旧阶段"


def test_tracker_step_tokens_estimate_and_real_usage() -> None:
    """reset_step 重置本步计时与估算上行，流式下行更新，真实用量清除估算标记。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    clock.advance(2)
    assert tracker.snapshot().step_elapsed == 2.0

    tracker.reset_step(8200, estimated=True)
    snapshot = tracker.snapshot()
    assert snapshot.tokens_up == 8200
    assert snapshot.tokens_down == 0
    assert snapshot.tokens_estimated is True
    assert snapshot.step_elapsed == 0.0
    assert snapshot.turn_elapsed == 2.0

    clock.advance(1)
    tracker.update_tokens_down(356)
    snapshot = tracker.snapshot()
    assert snapshot.tokens_up == 8200
    assert snapshot.tokens_down == 356
    assert snapshot.tokens_estimated is True
    assert snapshot.step_elapsed == 1.0
    assert snapshot.turn_elapsed == 3.0

    tracker.set_step_usage(8200, 356)
    snapshot = tracker.snapshot()
    assert snapshot.tokens_up == 8200
    assert snapshot.tokens_down == 356
    assert snapshot.tokens_estimated is False

    # update_tokens_down 可显式声明值是真实的
    tracker.reset_step(100, estimated=True)
    tracker.update_tokens_down(42, estimated=False)
    snapshot = tracker.snapshot()
    assert snapshot.tokens_up == 100
    assert snapshot.tokens_down == 42
    assert snapshot.tokens_estimated is False


def test_tracker_pause_freezes_step_and_turn_elapsed() -> None:
    """等待审批时 paused=True 且本步/阶段/本轮耗时冻结，离开后继续计时。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    clock.advance(1)
    tracker.enter_activity(StatusActivity.READING, "foo.py")
    clock.advance(1)
    snapshot = tracker.snapshot()
    assert snapshot.paused is False
    assert snapshot.turn_elapsed == 2.0
    assert snapshot.phase_elapsed == 1.0
    assert snapshot.step_elapsed == 1.0

    tracker.enter_activity(StatusActivity.AWAITING_APPROVAL, "foo.py")
    snapshot = tracker.snapshot()
    assert snapshot.paused is True
    assert snapshot.phase is StatusPhase.AWAITING_APPROVAL
    assert snapshot.activity is StatusActivity.AWAITING_APPROVAL
    assert snapshot.activity_detail == "foo.py"
    assert snapshot.turn_elapsed == 2.0
    assert snapshot.phase_elapsed == 0.0
    assert snapshot.step_elapsed == 1.0

    clock.advance(30)
    snapshot = tracker.snapshot()
    assert snapshot.paused is True
    assert snapshot.turn_elapsed == 2.0
    assert snapshot.phase_elapsed == 0.0
    assert snapshot.step_elapsed == 1.0

    tracker.enter_activity(StatusActivity.READING, "foo.py")
    snapshot = tracker.snapshot()
    assert snapshot.paused is False
    assert snapshot.phase is StatusPhase.TOOL_RUNNING
    assert snapshot.turn_elapsed == 2.0
    assert snapshot.phase_elapsed == 0.0
    assert snapshot.step_elapsed == 0.0

    clock.advance(1)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 3.0
    assert snapshot.phase_elapsed == 1.0
    assert snapshot.step_elapsed == 1.0
    assert tracker.finish() == 3.0


def test_snapshot_shows_tokens_by_activity_and_phase() -> None:
    """只有模型阶段（思考/生成）显示上下行 token，工具活动与旧阶段不显示。"""
    for activity in (StatusActivity.THINKING, StatusActivity.RESPONDING):
        assert snapshot_shows_tokens(StatusSnapshot(activity=activity)) is True

    for activity in (
        StatusActivity.READING,
        StatusActivity.SEARCHING,
        StatusActivity.EDITING,
        StatusActivity.EXECUTING,
        StatusActivity.VERIFYING,
        StatusActivity.DELEGATING,
        StatusActivity.COMPACTING,
        StatusActivity.AWAITING_APPROVAL,
    ):
        assert snapshot_shows_tokens(StatusSnapshot(activity=activity)) is False

    # activity=IDLE 时退回旧 phase 判断
    for phase in (StatusPhase.THINKING, StatusPhase.RESPONDING):
        assert snapshot_shows_tokens(StatusSnapshot(phase=phase)) is True
    for phase in (
        StatusPhase.TOOL_RUNNING,
        StatusPhase.AWAITING_APPROVAL,
        StatusPhase.COMPACTING,
        StatusPhase.EVALUATING,
        StatusPhase.IDLE,
    ):
        assert snapshot_shows_tokens(StatusSnapshot(phase=phase)) is False

    # 显式活动优先于旧 phase
    assert (
        snapshot_shows_tokens(
            StatusSnapshot(phase=StatusPhase.THINKING, activity=StatusActivity.READING)
        )
        is False
    )
    assert (
        snapshot_shows_tokens(
            StatusSnapshot(phase=StatusPhase.TOOL_RUNNING, activity=StatusActivity.RESPONDING)
        )
        is True
    )


def test_format_tokens_units() -> None:
    """token 数小于 1000 原样显示，否则用 k/m 缩写并去掉多余小数零。"""
    assert format_tokens(0) == "0"
    assert format_tokens(-5) == "0"
    assert format_tokens(356) == "356"
    assert format_tokens(999) == "999"
    assert format_tokens(1500) == "1.5k"
    assert format_tokens(8200) == "8.2k"
    assert format_tokens(1_000_000) == "1m"


def test_status_label_activity_texts() -> None:
    """活动文案按活动取中文标签，有 detail 时按活动规则附加。"""
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.THINKING, activity_detail="看代码"))
        == "思考中 · 💭 看代码"
    )
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.READING, activity_detail="foo.py"))
        == "阅读中 foo.py"
    )
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.SEARCHING, activity_detail="TODO"))
        == "搜索中 TODO"
    )
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.EDITING, activity_detail="a.py"))
        == "修改中 a.py"
    )
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.EXECUTING, activity_detail="ls -la"))
        == "执行中 ls -la"
    )
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.VERIFYING, activity_detail="pytest -q"))
        == "验证中 pytest -q"
    )
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.DELEGATING, activity_detail="reviewer"))
        == "委派中 reviewer"
    )
    # 生成、压缩与空闲不附加 detail
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.RESPONDING, activity_detail="忽略"))
        == "生成中"
    )
    assert (
        status_label(StatusSnapshot(activity=StatusActivity.COMPACTING, activity_detail="忽略"))
        == "压缩上下文"
    )
    assert (
        status_label(
            StatusSnapshot(activity=StatusActivity.AWAITING_APPROVAL, activity_detail="write_file")
        )
        == "等待审批 write_file"
    )
    # activity=IDLE 时退回旧 phase_label 规则
    assert (
        status_label(StatusSnapshot(phase=StatusPhase.THINKING, detail="看代码"))
        == "思考中 · 💭 看代码"
    )
    assert (
        status_label(StatusSnapshot(phase=StatusPhase.TOOL_RUNNING, detail="run_command"))
        == "调用工具 run_command"
    )
    assert status_label(StatusSnapshot()) == "空闲"


def test_status_glyph_paused_static_and_ascii_modes() -> None:
    """审批暂停固定 ⏸，animate=False 用活动静态字形，ASCII 回退与旧阶段 spinner。"""
    paused = StatusSnapshot(
        active=True,
        phase=StatusPhase.AWAITING_APPROVAL,
        activity=StatusActivity.AWAITING_APPROVAL,
        paused=True,
    )
    for frame in range(3):
        assert status_glyph(paused, frame) == "⏸"
        assert status_glyph(paused, frame, unicode=False) == "|"
        assert status_glyph(paused, frame, animate=False) == "⏸"

    legacy_paused = StatusSnapshot(active=True, phase=StatusPhase.AWAITING_APPROVAL, paused=True)
    assert status_glyph(legacy_paused, 0) == "⏸"
    assert status_glyph(legacy_paused, 0, unicode=False) == "|"

    reading = StatusSnapshot(
        active=True,
        phase=StatusPhase.TOOL_RUNNING,
        activity=StatusActivity.READING,
        activity_detail="foo.py",
    )
    assert status_glyph(reading, 0) == "▰▱▱▱"
    assert status_glyph(reading, 0, animate=False) == "▱"
    assert status_glyph(reading, 1, unicode=False) == "/"
    assert status_glyph(reading, 1, unicode=False, animate=False) == "|"

    # 旧模型阶段没有显式活动：动画走 spinner，静态走活动静态符号
    model = StatusSnapshot(active=True, phase=StatusPhase.THINKING)
    assert status_glyph(model, 0) == "⠋"
    assert status_glyph(model, 1, unicode=False) == "/"
    assert status_glyph(model, 0, animate=False) == "◌"
    assert status_glyph(model, 0, unicode=False, animate=False) == "|"


def test_format_status_line_activity_tokens_hint_and_width() -> None:
    """模型阶段显示 ↑↓ token，工具阶段隐藏 token，show_hint 与 width 生效。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    tracker.reset_step(8200)
    tracker.update_tokens_down(356)
    clock.advance(3)
    snapshot = tracker.snapshot()
    assert (
        format_status_line(snapshot, frame=0)
        == "⠋ 思考中 3s · ↑ 8.2k ↓ 356 · 119 tok/s · 本轮 3s · Ctrl-C 取消"
    )
    no_hint = format_status_line(snapshot, frame=0, show_hint=False)
    assert no_hint == "⠋ 思考中 3s · ↑ 8.2k ↓ 356 · 119 tok/s · 本轮 3s"
    assert "Ctrl-C" not in no_hint

    # 工具阶段即使快照里还留着上一步 token，也不显示 ↑↓
    tracker.enter_activity(StatusActivity.READING, "foo.py")
    clock.advance(2)
    tool_snapshot = tracker.snapshot()
    assert tool_snapshot.tokens_up == 8200
    assert tool_snapshot.tokens_down == 356
    tool_line = format_status_line(tool_snapshot, frame=0)
    assert "▰▱▱▱ 阅读中 foo.py 2s" in tool_line
    assert "本轮 5s" in tool_line
    assert "↑" not in tool_line
    assert "↓" not in tool_line

    truncated = format_status_line(snapshot, width=10)
    assert len(truncated) == 10
    assert truncated.endswith("…")
    assert format_status_line(snapshot, width=0) == ""

    # 等待审批时动画定格，耗时冻结
    tracker.enter_activity(StatusActivity.AWAITING_APPROVAL, "foo.py")
    clock.advance(30)
    paused_line = format_status_line(tracker.snapshot(), frame=3)
    assert "⏸ 等待审批 foo.py 2s" in paused_line
    assert "本轮 5s" in paused_line

    tracker.finish()
    assert format_status_line(tracker.snapshot(), frame=0) == ""


def test_live_stream_tok_per_s_tracking_and_format() -> None:
    """流式接收输出期间实时计算 tok/s，并只在有效窗口后展示在忙碌行中。"""
    from xsgent.status import format_rate

    assert format_rate(42.34) == "42.3 tok/s"
    assert format_rate(128.7) == "129 tok/s"

    clock = _Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    tracker.enter(StatusPhase.RESPONDING)
    tracker.record_stream_tokens(5)
    # 刚开始 0s 不显示夸张峰值
    assert tracker.snapshot().live_tok_per_s == 0.0
    assert "tok/s" not in format_status_line(tracker.snapshot(), frame=0)

    clock.advance(2.0)
    tracker.record_stream_tokens(100)
    snap = tracker.snapshot()
    assert snap.live_output_tokens == 100
    assert snap.live_tok_per_s == 50.0
    line = format_status_line(snap, frame=0)
    assert "50.0 tok/s" in line

    # 切到工具执行阶段清空流式速率窗口
    tracker.enter(StatusPhase.TOOL_RUNNING, "grep")
    assert tracker.snapshot().live_tok_per_s == 0.0
