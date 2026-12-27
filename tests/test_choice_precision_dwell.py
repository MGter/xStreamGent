"""验证点选后补充判定（extended）、可见停留时长优先与 P50 中位数离群过滤。"""

from __future__ import annotations

from pathlib import Path

from xsgent.agent.choices import build_user_choice_audit, record_user_choice
from xsgent.agent.session import SessionStore


def test_extended_outcome_and_p50_dwell_filtering(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    store = SessionStore(directory=tmp_path / "sessions")
    session = store.create(tmp_path)
    opts = [
        {"text": "补齐回归测试", "direction": "verify", "label": "加固"},
        {"text": "改用方案 B 重构", "direction": "pivot", "label": "换路"},
    ]

    # 1) 点选并追加长说明 -> extended，使用 active_dwell_ms=4000（而非挂钟 600000）
    record_user_choice(
        session,
        source="suggest",
        options=opts,
        selected_text="补齐回归测试，同时把 Windows 路径边界、空输入和超时重试也都测一遍",
        selected_index=0,
        direction="verify",
        outcome="extended",
        latency_ms=600_000,
        active_dwell_ms=4_000,
        similarity=0.25,
        closest_direction="verify",
    )
    # 2) 正常直接采纳 -> picked，active_dwell_ms=2000
    record_user_choice(
        session,
        source="suggest",
        options=opts,
        selected_text="改用方案 B 重构",
        selected_index=1,
        direction="pivot",
        outcome="picked",
        latency_ms=5_000,
        active_dwell_ms=2_000,
    )
    # 3) 正常采纳 -> picked，active_dwell_ms=10000
    record_user_choice(
        session,
        source="suggest",
        options=opts,
        selected_text="补齐回归测试",
        selected_index=0,
        direction="verify",
        outcome="picked",
        latency_ms=10_000,
        active_dwell_ms=10_000,
    )
    # 4) 隔很久才回来看但没带 active_dwell_ms -> latency_ms=900000 被排除出统计
    record_user_choice(
        session,
        source="suggest",
        options=opts,
        selected_text="改用方案 B 重构",
        selected_index=1,
        direction="pivot",
        outcome="picked",
        latency_ms=900_000,
    )

    audit = build_user_choice_audit()
    assert audit["total"] == 4
    assert audit["extended_count"] == 1
    assert audit["picked_count"] == 3
    assert audit["stale_latency_count"] == 1
    # 有效时长为 [2000, 4000, 10000] -> P50 = 4000, avg = 5333
    assert audit["median_latency_ms"] == 4_000
    assert audit["avg_latency_ms"] == 5_333
