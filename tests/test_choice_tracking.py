"""五视角建议、用户决策记录、SessionTree 投影与用户偏好审计测试。"""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from starlette.testclient import TestClient

from xsgent.agent.choices import (
    build_user_choice_audit,
    record_user_choice,
)
from xsgent.agent.session import SessionStore
from xsgent.agent.suggest import parse_structured_suggestions, parse_suggestions
from xsgent.app.session_tree import SessionTree
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.server import create_app


def test_parse_structured_suggestions_five_orthogonal_directions() -> None:
    raw = "\n".join(
        [
            "[execute] 直接合并补丁并跑一轮真机调试",
            "[deepen] 讨论 Token 与 IP 之外的信任边界",
            "[verify] 补齐异常 IP 边界回归测试",
            "[pivot] 改走反向隧道免暴露端口",
            "[expand] 加上用户偏好审计视图",
        ]
    )
    items = parse_structured_suggestions(raw, limit=5)
    assert [i.direction for i in items] == ["execute", "deepen", "verify", "pivot", "expand"]
    assert [i.label for i in items] == ["落地", "深挖", "加固", "换路", "延展"]
    assert items[0].text == "直接合并补丁并跑一轮真机调试"
    assert parse_suggestions(raw, limit=3) == [
        "直接合并补丁并跑一轮真机调试",
        "讨论 Token 与 IP 之外的信任边界",
        "补齐异常 IP 边界回归测试",
    ]


def test_parse_structured_suggestions_dedupes_repeated_or_missing_tags() -> None:
    raw = "\n".join(
        [
            "[execute] 立刻跑测试",
            "[execute] 换个思路用隧道",
            "补充架构权衡说明",
        ]
    )
    items = parse_structured_suggestions(raw, limit=3)
    assert len(items) == 3
    assert len({i.direction for i in items}) == 3
    assert items[0].direction == "execute"
    assert items[1].direction == "deepen"
    assert items[2].direction == "verify"


def test_record_user_choice_persists_session_tree_and_audit(tmp_path: Path) -> None:
    store = SessionStore(directory=tmp_path / "sessions")
    session = store.create(tmp_path)
    history = tmp_path / "choice-history.jsonl"

    options = [
        {"text": "直接合并代码", "direction": "execute", "label": "落地"},
        {"text": "深挖鉴权方案", "direction": "deepen", "label": "深挖"},
        {"text": "改走反向隧道", "direction": "pivot", "label": "换路"},
    ]
    record_user_choice(
        session,
        source="suggest",
        options=options,
        selected_text="直接合并代码",
        selected_index=0,
        direction="execute",
        outcome="picked",
        latency_ms=1800,
        history_path=history,
    )
    record_user_choice(
        session,
        source="suggest",
        options=options,
        selected_text="我自己决定先看日志",
        selected_index=None,
        direction="custom",
        outcome="custom",
        latency_ms=3200,
        history_path=history,
    )

    # SessionTree should project both choice nodes on trunk and preserve selectedIndex=0
    tree = SessionTree()
    events = tree.read(store, session.id)
    choices = [ev for ev in events if ev["kind"] == "choice"]
    assert len(choices) == 2
    assert choices[0]["branch"] == "trunk"
    assert choices[0]["direction"] == "execute"
    assert choices[0]["selectedIndex"] == 0
    assert len(choices[0]["options"]) == 3
    assert choices[1]["direction"] == "custom"
    assert choices[1]["selectedIndex"] == -1

    # Cross-session user choice audit aggregates KPIs & skipped labels
    audit = build_user_choice_audit(days=30, history_path=history)
    assert audit["total"] == 2
    assert audit["picked_count"] == 1
    assert audit["custom_count"] == 1
    assert audit["custom_rate"] == 50.0
    assert audit["avg_latency_ms"] == 2500
    assert audit["persona"] == "独立破局型"
    assert audit["recent"][0]["direction"] == "custom"
    assert audit["recent"][1]["skipped_labels"] == ["深挖", "换路"]


def test_web_audit_choices_endpoint(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    store = SessionStore(directory=tmp_path / "sessions")
    session = store.create(tmp_path)
    record_user_choice(
        session,
        source="suggest",
        options=[
            {"text": "改走反向隧道", "direction": "pivot", "label": "换路"},
            {"text": "补齐回归测试", "direction": "verify", "label": "加固"},
        ],
        selected_text="改走反向隧道",
        selected_index=0,
        direction="pivot",
        outcome="picked",
        latency_ms=2100,
    )

    hub = Hub(
        settings=Settings(api_key=SecretStr("test-key"), model="test-model"),
        root=tmp_path,
        store=store,
    )
    app = create_app(hub, "test-token")
    with TestClient(app) as client:
        assert client.get("/api/audit/choices?since=30d").status_code == 401
        login_res = client.post(
            "/login",
            data={"token": "test-token"},
            follow_redirects=False,
        )
        assert login_res.status_code == 303
        res = client.get("/api/audit/choices?since=30d")
    assert res.status_code == 200
    data = res.json()
    assert data["total"] == 1
    assert data["top_direction"]["key"] == "pivot"
    assert data["persona"] == "跳出框架派"
