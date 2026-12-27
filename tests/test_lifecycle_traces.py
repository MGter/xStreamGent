"""全链路运行轨迹审计单测：覆盖 8 大维度聚合、相似度判定、去重与 HTTP 接口。"""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from starlette.testclient import TestClient

from xsgent.agent.choices import record_user_choice
from xsgent.agent.session import SessionStore
from xsgent.agent.trace_audit import (
    append_global_trace,
    build_lifecycle_traces_audit,
    record_trace_event,
    suggestion_similarity,
)
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.server import create_app


def test_suggestion_similarity_matching() -> None:
    options = [
        {"text": "补齐回归测试并验证边界条件", "direction": "verify", "label": "加固"},
        {"text": "改用方案 B 重构路由层", "direction": "pivot", "label": "换路"},
    ]
    idx, ratio = suggestion_similarity("补齐回归测试并验证边缘情况", options)
    assert idx == 0
    assert ratio >= 0.45

    idx_low, ratio_low = suggestion_similarity("帮我看看今天的天气", options)
    assert idx_low is None
    assert ratio_low < 0.45


def test_build_lifecycle_traces_audit_all_dimensions(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    store = SessionStore(directory=tmp_path / "sessions")
    session = store.create(tmp_path)

    # 1) 建议：picked / rewritten / ignored
    opts = [{"text": "补齐单元测试", "direction": "verify", "label": "加固"}]
    record_user_choice(
        session,
        source="suggest",
        options=opts,
        selected_text="补齐单元测试",
        selected_index=0,
        direction="verify",
        outcome="picked",
        similarity=1.0,
    )
    record_user_choice(
        session,
        source="suggest",
        options=opts,
        selected_text="补齐单元测试并跑一遍",
        selected_index=None,
        direction="verify",
        outcome="rewritten",
        similarity=0.72,
        closest_direction="verify",
    )
    record_user_choice(
        session,
        source="suggest",
        options=opts,
        selected_text="",
        selected_index=None,
        direction="custom",
        outcome="ignored",
        ignore_reason="dismissed",
    )

    # 2) 压缩 + 3) 截断 + 4) 推理策略 + 5) MCP + 6) 恢复 + 7) 定时 + 8) 远端/沙箱
    record_trace_event(
        session,
        "compaction/completed",
        trigger="auto",
        summarized_messages=12,
        kept_messages=4,
        summary_chars=380,
        duration_ms=950,
    )
    record_trace_event(session, "context/filtered", chars_saved=1200)
    record_trace_event(session, "read/budget_capped", chars_saved=800, reread=True)
    record_trace_event(
        session,
        "harness/effort_policy",
        phase="verify",
        base_effort="low",
        chosen_effort="medium",
        reason="escalate:new_error",
        applied=True,
    )
    append_global_trace(
        "mcp/discovery",
        action="search",
        query="github",
        found_count=5,
        ok=True,
    )
    append_global_trace(
        "mcp/discovery",
        action="call",
        target_tool="mcp__github__search",
        target_source="mcp:github",
        ok=True,
    )
    record_trace_event(
        session,
        "recovery/attempted",
        reason="interrupted",
        repaired_call_ids=["c1"],
        unknown_call_ids=[],
    )
    append_global_trace("schedule/triggered", task_id="t1", manual=False, drift_ms=120)
    append_global_trace("schedule/completed", task_id="t1", duration_ms=4200)
    append_global_trace("schedule/skipped", task_id="t2", reason="already_running")
    append_global_trace("remote/connect", target="user@box", ok=True, duration_ms=340)
    append_global_trace("sandbox/init", platform="linux", degraded=False)

    from xsgent.agent.choices import load_choice_history

    doc = build_lifecycle_traces_audit(
        session_events=store.read_events(session.id),
        choice_events=load_choice_history(),
    )
    assert doc["suggestions"]["shown"] == 3
    assert doc["suggestions"]["picked"] == 1
    assert doc["suggestions"]["rewritten"] == 1
    assert doc["suggestions"]["ignored"] == 1
    assert doc["compaction"]["count"] == 1
    assert doc["truncation"]["output_filtered_count"] == 1
    assert doc["truncation"]["read_budget_capped_count"] == 1
    assert doc["truncation"]["chars_saved"] == 2000
    assert doc["truncation"]["reread_after_cap_rate"] == 1.0
    assert doc["effort_policy"]["escalations"] == 1
    assert doc["mcp_discovery"]["searches"] == 1
    assert doc["mcp_discovery"]["resolutions"] == 1
    assert doc["recovery"]["attempts"] == 1
    assert doc["recovery"]["dangling_calls_repaired"] == 1
    assert doc["schedules"]["triggered"] == 1
    assert doc["schedules"]["completed"] == 1
    assert doc["schedules"]["skipped"] == 1
    assert doc["remote_and_sandbox"]["remote_connects"] == 1
    assert doc["remote_and_sandbox"]["sandbox_inits"] == 1


def test_web_audit_traces_endpoint(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    store = SessionStore(directory=tmp_path / "sessions")
    session = store.create(tmp_path)
    append_global_trace("mcp/discovery", action="search", query="fs", found_count=2, ok=True)
    record_trace_event(
        session,
        "compaction/completed",
        trigger="manual",
        summarized_messages=6,
        kept_messages=2,
        summary_chars=200,
        duration_ms=400,
    )

    hub = Hub(
        settings=Settings(api_key=SecretStr("test-key"), model="test-model"),
        root=tmp_path,
        store=store,
    )
    app = create_app(hub, "test-token")
    with TestClient(app) as client:
        assert client.get("/api/audit/traces?since=30d").status_code == 401
        login_res = client.post(
            "/login",
            data={"token": "test-token"},
            follow_redirects=False,
        )
        assert login_res.status_code == 303
        res = client.get(f"/api/audit/traces?since=30d&session={session.id}")
    assert res.status_code == 200
    data = res.json()
    assert data["mcp_discovery"]["searches"] == 1
    assert data["compaction"]["count"] == 1
