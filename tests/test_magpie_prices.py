from __future__ import annotations

import json
from pathlib import Path

import pytest

from xsgent.agent import magpie_prices
from xsgent.agent.session import SessionStore
from xsgent.agent.stats import build_metrics_snapshot
from xsgent.agent.telemetry import usage_to_dict
from xsgent.app.audit import build_multi_session_audit, build_session_audit, render_audit_html
from xsgent.llm import TokenUsage


def test_magpie_mixed_model_costs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "rates.json"
    monkeypatch.setattr(magpie_prices, "_path", lambda: path)
    prices = magpie_prices.parse_prices(
        [
            {
                "id": "a",
                "pricing": {
                    "prompt": "0.000001",
                    "completion": "0.000002",
                    "input_cache_read": "0",
                },
            },
            {"id": "b", "pricing": {"prompt": "0.000003", "completion": "0.000004"}},
            {"id": "unknown"},
            {"id": "broken", "pricing": {"prompt": "nan", "completion": "0"}},
        ]
    )
    assert set(prices) == {"a", "b"}
    path.write_text(json.dumps([p.model_dump() for p in prices.values()]))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    usage = TokenUsage(
        prompt_tokens=1000000, cached_tokens=500000, completion_tokens=1000000, total_tokens=2000000
    )
    for model in ("a", "b"):
        session.set_model(model)
        session.record_telemetry(
            "llm/call", {"purpose": "main", "status": "ok", "usage": usage_to_dict(usage)}
        )
        session.record_usage(usage, model=model)
    audit = build_session_audit(store, session.id)
    assert [r["model"] for r in audit["requests"]] == ["a", "b"]
    assert "模型请求统计" in render_audit_html(audit)
    snap = build_metrics_snapshot(session)
    assert snap["speed"]["timedCount"] == 0
    assert [r["cost"] for r in snap["series"]] == ["$2.500000", "$7.000000"]
    assert snap["cost"]["total"] == audit["tokens_and_cost"]["cost"]["total_cost"] == 9.5
    session.record_usage(usage, model="unpriced")
    partial = build_metrics_snapshot(session)
    assert partial["series"][-1]["cost"] is None
    assert partial["cost"]["formatted"] == "已定价部分 $9.500000"
    second = store.create(tmp_path)
    second.record_telemetry("llm/call", {"model": "a", "status": "error"})
    multi = build_multi_session_audit(store)
    assert multi["by_model"]["a"]["calls"] == 2
    assert multi["by_model"]["a"]["errors"] == 1
    assert multi["by_model"]["a"]["cost"]["total_cost"] == 2.5
