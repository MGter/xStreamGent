"""Tests for orthogonal audit IA: session-scoped user fingerprint and 3-pillar layout."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from xsgent.agent.choices import build_user_choice_audit, record_user_choice


def test_user_choice_audit_supports_session_scope_and_full_funnel(tmp_path: Path) -> None:
    hist = tmp_path / "choice-history.jsonl"
    sess_a_obj = SimpleNamespace(id="sess-a", title="Session A")
    sess_b_obj = SimpleNamespace(id="sess-b", title="Session B")

    record_user_choice(
        sess_a_obj,
        source="suggest",
        options=[],
        selected_text="深挖架构",
        selected_index=0,
        direction="deepen",
        outcome="picked",
        latency_ms=3200,
        active_dwell_ms=3000,
        history_path=hist,
    )
    record_user_choice(
        sess_a_obj,
        source="suggest",
        options=[],
        selected_text="先落地再补单测",
        selected_index=1,
        direction="execute",
        outcome="extended",
        latency_ms=5400,
        active_dwell_ms=5000,
        history_path=hist,
    )
    record_user_choice(
        sess_b_obj,
        source="suggest",
        options=[],
        selected_text="改写一下检查方案",
        selected_index=None,
        direction="verify",
        outcome="rewritten",
        latency_ms=4100,
        active_dwell_ms=4000,
        history_path=hist,
    )
    record_user_choice(
        sess_b_obj,
        source="suggest",
        options=[],
        selected_text="自己写",
        selected_index=None,
        direction="custom",
        outcome="ignored",
        latency_ms=2500,
        active_dwell_ms=2500,
        history_path=hist,
    )

    all_res = build_user_choice_audit(days=None, history_path=hist)
    assert all_res["total"] == 4
    assert all_res["picked_count"] == 1
    assert all_res["extended_count"] == 1
    assert all_res["rewritten_count"] == 1
    assert all_res["ignored_count"] == 1
    assert all_res["session_id"] is None

    sess_a = build_user_choice_audit(days=None, session_id="sess-a", history_path=hist)
    assert sess_a["session_id"] == "sess-a"
    assert sess_a["total"] == 2
    assert sess_a["picked_count"] == 1
    assert sess_a["extended_count"] == 1
    assert sess_a["rewritten_count"] == 0
    assert sess_a["ignored_count"] == 0


def test_audit_js_has_three_orthogonal_pillars_and_default_avg_radar() -> None:
    audit_js = Path("src/xsgent/web/static/js/audit.js").read_text(encoding="utf-8")
    assert '"模型审计"' in audit_js
    assert '"内核健康"' in audit_js
    assert '"用户指纹"' in audit_js
    assert "六维调优诊断（${avgLabel}）" in audit_js
    assert "isP5 && item?.icon ? `${item.icon} ${plain}` : plain" in audit_js
    assert 'q.set("session_only", "1")' in audit_js


def test_comic_bubbles_use_fixed_chamfer_without_skewx() -> None:
    comic_css = Path("src/xsgent/web/static/variants/comic.css").read_text(encoding="utf-8")
    for role in ("assistant", "user"):
        selector = f':root[data-variant="comic"] article.{role} .bubble-wrap > .body {{'
        block = comic_css.split(selector, 1)[1].split("}", 1)[0]
        assert "transform: none;" in block
        assert "clip-path: polygon(" in block
        assert "skewX(" not in block
