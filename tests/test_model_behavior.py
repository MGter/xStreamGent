from __future__ import annotations

from pathlib import Path

from xsgent.agent.session import Session, SessionStore, create_child_session
from xsgent.app.audit import (
    build_multi_session_audit,
    build_session_audit,
    format_audit_text,
    render_multi_html,
)


def _command(
    session: Session, turn: str, prefix: str, call_id: str, batch: str, status: str = "ok"
) -> None:
    session.record_telemetry(
        "tool/executed",
        dict(
            turn_id=turn,
            step=1,
            call_id=call_id,
            tool="run_command",
            cmd={"command_prefix": prefix},
            batch_id=batch,
            parallel_batch_size=2,
            status=status,
        ),
    )


def test_model_behavior_uses_turn_step_and_execution_batch(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    s.record_telemetry(
        "llm/call",
        dict(
            turn_id="a",
            step=1,
            model="A",
            tool_calls_emitted=["run_command"] * 2,
            tool_call_ids=["x", "y"],
        ),
    )
    s.record_telemetry("llm/call", dict(purpose="title", model="helper"))
    _command(s, "a", "git diff", "x", "batch")
    _command(s, "a", "rg", "y", "batch", "failed")
    _command(s, "a", "wrong", "z", "batch")
    s.set_model("B")
    s.record_telemetry(
        "llm/call", dict(turn_id="b", step=1, tool_calls_emitted=["run_command"] * 2)
    )
    _command(s, "b", "pytest", "x", "batch")
    _command(s, "b", "blocked", "y", "batch", "denied")
    s.record_telemetry("llm/call", dict(turn_id="b", step=2, model="B", status="error"))
    audit = build_session_audit(store, s.id)
    assert [r["model"] for r in audit["commands"]["records"]] == ["A", "A", None, "B", "B"]
    assert len(audit["requests"][0]["tools"]) == 2
    rows = audit["model_behavior"]
    assert set(rows) == {"A", "B"}
    assert rows["A"]["parallel_commands"] == {"git diff": 1, "rg": 1}
    assert rows["A"]["parallel_batches"] == rows["A"]["parallel_requests"] == 1
    assert rows["B"]["requests"] == rows["B"]["multi_requests"] == 1
    assert rows["B"]["parallel_requests"] == 0
    assert rows["B"]["commands"] == {"pytest": 1}
    assert "模型行为" in format_audit_text(audit)


def test_model_behavior_delegation_and_child_commands(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    for _ in range(2):
        s = store.create(tmp_path)
        s.append_message({"role": "user", "content": "test"})
        s.record_telemetry(
            "llm/call", dict(step=1, model="parent", tool_calls_emitted=["subagent"] * 2)
        )
        for i in range(2):
            child = create_child_session(s)
            for kind in ("started", "completed"):
                s.record_telemetry("subagent/" + kind, {"child_id": child.id})
            s.record_telemetry(
                "tool/executed",
                dict(
                    step=1,
                    tool="subagent",
                    call_id=str(i),
                    batch_id="b",
                    parallel_batch_size=2,
                    status="ok",
                ),
            )
            child.record_telemetry(
                "llm/call",
                dict(turn_id="a", step=1, model="worker", tool_calls_emitted=["run_command"]),
            )
            _command(child, "a", "git status", "x", "b")
    multi = build_multi_session_audit(store)
    parent = multi["model_behavior"]["parent"]
    assert parent["subagent_calls"] == 4
    assert parent["parallel_subagent_requests"] == parent["subagent_requests"] == 2
    assert parent["commands"] == {}
    worker = multi["model_behavior"]["worker"]
    assert worker["commands"] == {"git status": 4}
    assert worker["child_requests"] == 4
    assert worker["parallel_requests"] == 0
    assert "git status ×4" in render_multi_html(multi)


def test_model_behavior_cleans_legacy_dirty_prefixes(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    s.record_telemetry(
        "llm/call",
        dict(turn_id="t1", step=1, model="m", tool_calls_emitted=["run_command"] * 4),
    )
    for call_id, prefix, preview in [
        (
            "c1",
            "-o",
            'SSH="ssh -o BatchMode=yes root@10.0.0.1"; $SSH \'ls -la\'',
        ),
        (
            "c2",
            "BatchMode=yes",
            'SSH="ssh -o BatchMode=yes -o ConnectTimeout=5 root@10.0.0.1',
        ),
        ("c3", "python3 -", "python3 - <<'EOF' print(1)"),
        ("c4", "BatchMode=yes", ""),
    ]:
        s.record_telemetry(
            "tool/executed",
            dict(
                turn_id="t1",
                step=1,
                call_id=call_id,
                tool="run_command",
                cmd={"command_prefix": prefix, "command_preview": preview},
                status="ok",
            ),
        )
    audit = build_session_audit(store, s.id)
    assert audit["model_behavior"]["m"]["commands"] == {"ssh": 2, "python3": 1}
    prefixes = {row["prefix"]: row["calls"] for row in audit["commands"]["by_prefix"]}
    assert prefixes == {"ssh": 2, "python3": 1, "cmd": 1}


def test_model_behavior_extended_metrics_and_effort_bucketing(tmp_path: Path) -> None:
    """扩展指标：工具/步、LLM/工具、纯todo、重复调用、分段读、播报率、答复均长与 effort 分桶。"""
    from xsgent.app.audit.behavior import compute_behavior_metrics

    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    s.record_telemetry("turn/started", {"turn_id": "t1"})
    # 第 1 步：effort=low，纯 todo_write 空转 + 播报
    s.append_message(
        {
            "role": "assistant",
            "content": "先列计划",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "todo_write", "arguments": "{}"},
                }
            ],
        }
    )
    s.record_telemetry(
        "llm/call",
        dict(
            turn_id="t1",
            step=1,
            model="M",
            reasoning_effort="low",
            duration_ms=5000,
            ttft_ms=3000,
            reasoning_ms=1000,
            generation_ms=1000,
            usage={"prompt_tokens": 1000, "completion_tokens": 200, "reasoning_tokens": 50},
            tool_calls_emitted=["todo_write"],
            tool_call_ids=["c1"],
        ),
    )
    s.record_telemetry(
        "tool/executed",
        dict(turn_id="t1", step=1, call_id="c1", tool="todo_write", status="ok", output_chars=40),
    )
    # 第 2 步：effort=high，read_file(分段) + run_command(多行 python) + 重复标记
    s.append_message(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"a.py","offset":10,"limit":50}',
                    },
                },
                {
                    "id": "c3",
                    "type": "function",
                    "function": {
                        "name": "run_command",
                        "arguments": '{"command":"python3 -c \\"print(1)\\"\\necho done"}',
                    },
                },
            ],
        }
    )
    s.record_telemetry(
        "llm/call",
        dict(
            turn_id="t1",
            step=2,
            model="M",
            reasoning_effort="high",
            duration_ms=10000,
            ttft_ms=4000,
            reasoning_ms=2000,
            generation_ms=4000,
            usage={"prompt_tokens": 2000, "completion_tokens": 400, "reasoning_tokens": 150},
            tool_calls_emitted=["read_file", "run_command"],
            tool_call_ids=["c2", "c3"],
        ),
    )
    s.record_telemetry(
        "tool/executed",
        dict(
            turn_id="t1",
            step=2,
            call_id="c2",
            tool="read_file",
            status="ok",
            output_chars=500,
            repeat_count=1,
        ),
    )
    s.record_telemetry(
        "tool/executed",
        dict(
            turn_id="t1",
            step=2,
            call_id="c3",
            tool="run_command",
            status="ok",
            output_chars=200,
            repeat_count=2,
        ),
    )
    # 第 3 步：最终答复（6 字）
    s.append_message({"role": "assistant", "content": "已经处理完了"})
    s.record_telemetry(
        "llm/call",
        dict(
            turn_id="t1",
            step=3,
            model="M",
            reasoning_effort="high",
            duration_ms=3000,
            usage={"prompt_tokens": 2500, "completion_tokens": 100, "reasoning_tokens": 0},
            tool_calls_emitted=[],
        ),
    )

    audit = build_session_audit(store, s.id)
    row = audit["model_behavior"]["M"]
    metrics = compute_behavior_metrics(row)
    assert row["todo_only_requests"] == 1
    assert row["todo_only_llm_ms"] == 5000
    assert row["dup_tool_calls"] == 1
    assert row["read_calls"] == 1 and row["read_ranged_calls"] == 1
    assert row["cmd_count"] == 1 and row["cmd_multiline"] == 1 and row["cmd_python"] == 1
    assert row["narration_requests"] == 1
    assert row["final_requests"] == 1 and row["final_chars"] == 6
    assert set(row["by_effort"]) == {"low", "high"}
    assert row["by_effort"]["low"]["todo_only_requests"] == 1
    assert row["by_effort"]["high"]["executed_tools"] == 2
    assert metrics["tools_per_tool_request"] == 1.5
    assert metrics["llm_ms_per_tool"] == 6000
    assert metrics["read_ranged_rate"] == 1.0
    assert metrics["narration_rate"] == 0.5
    assert metrics["avg_final_chars"] == 6
    text = format_audit_text(audit)
    assert "效率" in text and "取证" in text and "档位" in text
    multi = build_multi_session_audit(store)
    assert multi["model_details"]["M"]["behavior_metrics"]["llm_ms_per_tool"] == 6000
    html_out = render_multi_html(multi)
    assert "工具/步" in html_out
    assert "radar-svg" in html_out
    assert "调用精准度" in html_out and "步骤有效率" in html_out and "批量吞吐" in html_out
    assert "思考克制度" in html_out and "取证克制度" in html_out and "指令遵循" in html_out


def test_behavior_radar_axes_and_baseline_overlay(tmp_path: Path) -> None:
    """6 维调优诊断六边形采用固定工程刻度，硬错与绕行检测准确，缺失分母不造假。"""
    from xsgent.app.audit.behavior import (
        _check_skill_bypass,
        _check_tool_bypass,
        _is_hard_call_error,
        build_radar_cohort,
        sum_behavior_rows,
    )

    # 硬错过滤：白名单探测非零与审批/沙箱/子代理超时不计为模型硬错
    assert _is_hard_call_error({"status": "failed", "reason_code": "INVALID_ARGS"}) == (True, True)
    assert _is_hard_call_error({"status": "failed", "reason_code": "EDIT_NOT_FOUND"}) == (
        True,
        True,
    )
    assert _is_hard_call_error(
        {
            "status": "failed",
            "reason_code": "NONZERO_EXIT",
            "command_prefix": "grep",
            "exit_code": 1,
        }
    ) == (True, False)
    assert _is_hard_call_error(
        {
            "status": "failed",
            "reason_code": "NONZERO_EXIT",
            "command_prefix": "ssh",
            "exit_code": 127,
        }
    ) == (True, True)
    assert _is_hard_call_error({"status": "denied", "reason_code": "APPROVAL_REJECTED"}) == (
        False,
        False,
    )
    assert _is_hard_call_error({"status": "timeout", "reason_code": "SUBAGENT_TIMEOUT"}) == (
        False,
        False,
    )

    # 绕开专用工具与已暴露未加载 skill 检测
    assert _check_tool_bypass("ls", "ls -la src/") == "list_dir"
    assert _check_tool_bypass("grep", "grep foo a.py") == "grep"
    assert _check_tool_bypass("grep", "grep foo a.py | wc -l") is None
    assert _check_tool_bypass("-o", "ssh -o BatchMode=yes root@10.0.0.1 'ls'") == "ssh_exec"
    assert _check_skill_bypass("gdb --batch -ex bt ./app", {"gdb"}) == "skill:gdb"
    assert _check_skill_bypass("echo gdb_test", {"gdb"}) is None

    # 固定工程刻度：结果不随对比队列变动，方便纵向验收优化前后
    cohort = build_radar_cohort(
        {
            "m_a": {
                "calls": 10,
                "behavior": {
                    "valid_tool_calls": 100,
                    "hard_call_errors": 5,
                    "tool_requests": 20,
                    "meta_only_requests": 3,
                    "emitted_tools": 40,
                    "completion_tokens": 1000,
                    "reasoning_tokens": 600,
                    "read_calls": 10,
                    "read_ranged_calls": 3,
                    "compliance_checks": 20,
                    "tool_bypass_count": 2,
                    "skill_bypass_count": 1,
                },
            },
            "m_b": {
                "calls": 10,
                "behavior": {
                    "valid_tool_calls": 100,
                    "hard_call_errors": 0,
                    "tool_requests": 20,
                    "meta_only_requests": 0,
                    "emitted_tools": 60,
                    "completion_tokens": 1000,
                    "reasoning_tokens": 100,
                    "read_calls": 0,
                    "read_ranged_calls": 0,
                    "compliance_checks": 20,
                    "tool_bypass_count": 0,
                    "skill_bypass_count": 0,
                },
            },
        }
    )
    assert cohort["model_count"] == 2
    a = {x["key"]: x for x in cohort["models"]["m_a"]}
    b = {x["key"]: x for x in cohort["models"]["m_b"]}
    assert list(a) == [
        "call_accuracy",
        "step_efficiency",
        "batch",
        "thinking_restraint",
        "read_restraint",
        "instruction_following",
    ]
    # call_accuracy 90%–100%: 95% -> 0.5, 100% -> 1.0
    assert a["call_accuracy"]["norm"] == 0.5 and b["call_accuracy"]["norm"] == 1.0
    # step_efficiency 70%–100%: 85% -> 0.5, 100% -> 1.0
    assert a["step_efficiency"]["norm"] == 0.5 and b["step_efficiency"]["norm"] == 1.0
    # batch 1.0–3.0/步: 2.0 -> 0.5, 3.0 -> 1.0
    assert a["batch"]["norm"] == 0.5 and b["batch"]["norm"] == 1.0
    # thinking_restraint 0%–100%: 40% -> 0.4, 90% -> 0.9
    assert a["thinking_restraint"]["norm"] == 0.4 and b["thinking_restraint"]["norm"] == 0.9
    # read_restraint 0%–100%: 30% -> 0.3, 无读取 -> None/0.0
    assert a["read_restraint"]["norm"] == 0.3
    assert b["read_restraint"]["value"] is None and b["read_restraint"]["norm"] == 0.0
    # instruction_following 70%–100%: 85% -> 0.5, 100% -> 1.0
    assert a["instruction_following"]["norm"] == 0.5
    assert b["instruction_following"]["norm"] == 1.0
    assert cohort["baseline"] is not None

    merged = sum_behavior_rows(
        [
            {"valid_tool_calls": 10, "hard_call_errors": 1},
            {"valid_tool_calls": 30, "hard_call_errors": 1},
        ]
    )
    assert merged["valid_tool_calls"] == 40 and merged["hard_call_errors"] == 2

    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    s.record_telemetry("turn/started", {"turn_id": "t1"})
    for step, model in ((1, "m1"), (2, "m2")):
        s.record_telemetry(
            "llm/call",
            dict(
                turn_id="t1",
                step=step,
                model=model,
                generation_ms=1000,
                duration_ms=4000,
                tool_calls_emitted=["run_command"],
                usage={"prompt_tokens": 100, "completion_tokens": 200, "reasoning_tokens": 10},
            ),
        )
        s.record_telemetry(
            "tool/executed",
            dict(
                turn_id="t1",
                step=step,
                call_id=f"c{step}",
                tool="run_command",
                status="ok",
                cmd={"command_prefix": "pytest"},
            ),
        )
    multi = build_multi_session_audit(store)
    m1 = multi["model_behavior"]["m1"]
    assert m1["valid_tool_calls"] == 1 and m1["hard_call_errors"] == 0
    assert m1["completed_turns"] == 1 and m1["turn_steps_sum"] == 1
    assert "edited_files" not in m1 and "cmd_prefix_total" not in m1
    html_out = render_multi_html(multi)
    assert "radar-base" in html_out
    assert "全模型均值" in html_out


def test_feedback_aggregation_and_compaction_raw_index(tmp_path: Path) -> None:
    """回答点赞/点踩按每条消息最终状态归属到产出模型，且压缩后 raw_index 映射稳定。"""
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    s.record_telemetry("turn/started", {"turn_id": "t1"})
    s.append_message({"role": "user", "content": "q1"})
    s.record_telemetry("llm/call", dict(turn_id="t1", step=1, model="m_good"))
    s.append_message({"role": "assistant", "content": "a1"})
    s.record_telemetry("turn/started", {"turn_id": "t2"})
    s.append_message({"role": "user", "content": "q2"})
    s.record_telemetry("llm/call", dict(turn_id="t2", step=1, model="m_bad"))
    s.append_message({"role": "assistant", "content": "a2"})
    s.record_telemetry("turn/started", {"turn_id": "t3"})
    s.append_message({"role": "user", "content": "q3"})
    s.record_telemetry("llm/call", dict(turn_id="t3", step=1, model="m_good"))
    s.append_message({"role": "assistant", "content": "a3"})

    # 压缩前 2 条消息后，messages = [checkpoint, q2, a2, q3, a3]
    s.set_compaction("摘要", boundary=2, trigger="manual", replaced_messages=2)
    assert s.raw_index_for(0) is None
    assert s.raw_index_for(2) == 3  # a2
    assert s.raw_index_for(4) == 5  # a3

    # a1 点赞后取消；a2 点赞改点踩；a3 点赞
    s.set_feedback(1, "up", model="m_good")
    s.set_feedback(1, "", model="m_good")
    s.set_feedback(3, "up", model="m_bad")
    s.set_feedback(3, "down", model="m_bad")
    s.set_feedback(5, "up", model="m_good")

    loaded = store.load(s.id)
    assert loaded.feedback == {3: "down", 5: "up"}

    multi = build_multi_session_audit(store)
    assert multi["model_behavior"]["m_good"]["thumbs_up"] == 1
    assert multi["model_behavior"]["m_good"]["thumbs_down"] == 0
    assert multi["model_behavior"]["m_bad"]["thumbs_up"] == 0
    assert multi["model_behavior"]["m_bad"]["thumbs_down"] == 1
    html_out = render_multi_html(multi)
    assert "👍 1 / 👎 0 · 100%" in html_out
    assert "👍 0 / 👎 1 · 0%" in html_out
