"""Web 对话区活动状态：WebRenderer 的 status payload 与活动/本步用量回调。"""

from __future__ import annotations

from typing import Any

from xsgent.agent.session import Session
from xsgent.llm import TokenUsage
from xsgent.status import StatusActivity, StatusPhase
from xsgent.web.transcript import WebRenderer


def _renderer() -> tuple[WebRenderer, list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    session = Session(id="s", created_at="now", cwd="/tmp")
    return WebRenderer(session, events.append), events


def _status(events: list[dict[str, Any]]) -> dict[str, Any]:
    return next(e for e in reversed(events) if e["type"] == "status")["status"]


def test_status_payload_carries_activity_and_step_fields() -> None:
    """status payload 带 kind/detail/step/up/down/estimated，供 Web 活动行按种类渲染。"""
    renderer, events = _renderer()
    renderer.start_status()
    payload = _status(events)
    assert payload["active"] is True
    assert payload["kind"] == "thinking"
    assert payload["label"] == "思考中"
    assert payload["detail"] == ""
    assert {"step", "up", "down", "estimated", "paused"} <= payload.keys()
    assert payload["step"] >= 0

    renderer.activity(StatusActivity.READING, "src/main.py")
    payload = _status(events)
    assert payload["kind"] == "reading"
    assert payload["label"] == "阅读中 src/main.py"
    assert payload["detail"] == "src/main.py"
    assert payload["waiting"] is False

    renderer.activity(StatusActivity.VERIFYING, "pytest -q")
    payload = _status(events)
    assert payload["kind"] == "verifying"
    assert payload["label"] == "验证中 pytest -q"


def test_step_callbacks_update_tokens_and_keep_step_usage_note() -> None:
    """step_start/step_update 给出估算上下行，step_usage 换成真实值并留一行耗时小字。"""
    renderer, events = _renderer()
    renderer.start_status()
    renderer.activity(StatusActivity.THINKING, "")
    renderer.step_start(1200, estimated=True)
    payload = _status(events)
    assert (payload["up"], payload["down"], payload["estimated"]) == (1200, 0, True)

    renderer.step_update(300)
    payload = _status(events)
    assert (payload["up"], payload["down"], payload["estimated"]) == (1200, 300, True)

    usage = TokenUsage(8200, 356, 8556, cached_tokens=6100, reasoning_tokens=120)
    renderer.step_usage(usage, 3.4)
    payload = _status(events)
    assert (payload["up"], payload["down"], payload["estimated"]) == (8200, 356, False)
    item = next(e["item"] for e in reversed(events) if e["type"] == "item")
    assert (item["kind"], item["level"]) == ("system", "info")
    assert "耗时 3.4s" in item["text"]
    assert "↑ 8.2k ↓ 356" in item["text"]
    assert "缓存命中 6.1k" in item["text"]
    assert "思考 120" in item["text"]


def test_status_publishes_when_activity_is_cleared_with_same_phase_and_detail() -> None:
    """旧 phase 回调清掉细分活动时也会发布 status（phase/detail 相同也不算没变化）。"""
    renderer, events = _renderer()
    renderer.start_status()
    renderer.activity(StatusActivity.READING, "a.py")
    before = _status(events)
    assert (before["kind"], before["detail"]) == ("reading", "a.py")

    published = sum(1 for e in events if e["type"] == "status")
    renderer.status(StatusPhase.TOOL_RUNNING, "a.py")
    assert sum(1 for e in events if e["type"] == "status") == published + 1
    payload = _status(events)
    assert payload["kind"] == "executing"
    assert payload["label"] == "调用工具 a.py"
    assert payload["detail"] == "a.py"


def test_awaiting_approval_pauses_and_keeps_activity_kind() -> None:
    """等待审批：kind 为 awaiting_approval，waiting/paused 为真，动画与计时都停。"""
    renderer, events = _renderer()
    renderer.start_status()
    renderer.activity(StatusActivity.AWAITING_APPROVAL, "write_file")
    payload = _status(events)
    assert payload["kind"] == "awaiting_approval"
    assert payload["label"] == "等待审批 write_file"
    assert payload["waiting"] is True and payload["paused"] is True
