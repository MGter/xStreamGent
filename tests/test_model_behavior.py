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
