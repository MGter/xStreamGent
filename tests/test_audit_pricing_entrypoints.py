"""One explicit local price snapshot flows through actual audit entry points."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner
from starlette.testclient import TestClient

from xsgent.agent.session import SessionStore
from xsgent.app.audit import build_rsi_report, build_session_audit
from xsgent.cli import main
from xsgent.config import ModelPrice, config_path, load_settings
from xsgent.web.hub import Hub
from xsgent.web.server import create_app, create_pairing_ticket


def test_pricing_actual_settings_audit_rsi_http_and_cli(tmp_path: Path, monkeypatch) -> None:
    from xsgent.agent import magpie_prices

    model = "private-route-test"
    monkeypatch.setattr(
        magpie_prices,
        "magpie_prices",
        lambda: {model: ModelPrice(model=model, input_per_million=100, output_per_million=100)},
    )
    config_path().write_text(
        '[pricing."private-route-test"]\ninput_per_million=2\noutput_per_million=4\n',
        encoding="utf-8",
    )
    settings = load_settings(require_model=False)
    store = SessionStore()
    session = store.create(tmp_path)
    at = datetime.now(UTC).isoformat()
    for idx, (route, purpose) in enumerate(
        ((model, "main"), (model, "aux"), ("unknown-test", "main"))
    ):
        usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
        store.append_event(
            session.id,
            {
                "type": "llm/call",
                "at": at,
                "model": route,
                "purpose": purpose,
                "request_id": f"r{idx}",
                "usage": usage,
                "status": "ok",
            },
        )
        store.append_event(session.id, {"type": "usage", "at": at, "purpose": purpose, **usage})
    doc = build_session_audit(store, session.id)
    rows = doc["tokens_and_cost"]
    assert rows["by_model"][model]["cost"]["total_cost"] == pytest.approx(0.0004)
    assert rows["aux_by_model"][model]["cost"]["total_cost"] == pytest.approx(0.0004)
    assert rows["by_model"]["unknown-test"]["cost"] is None
    rsi = build_rsi_report(store, since_days=None)
    item = rsi["cost_leaderboard"]["items"][0]
    assert item["known_cost_usd"] == pytest.approx(0.0008)
    assert item["priced_requests"] == 2 and item["unpriced_requests"] == 1

    hub = Hub(settings=settings, root=tmp_path, store=store)
    with TestClient(create_app(hub, "token"), headers={"Origin": "http://testserver"}) as client:
        assert client.get(f"/?ticket={create_pairing_ticket('token')}").status_code == 200
        url = f"/api/audit/data?session_id={session.id}"
        first = client.get(url)
        assert first.status_code == 200, first.text
        assert first.json()["tokens_and_cost"]["by_model"][model]["cost"][
            "total_cost"
        ] == pytest.approx(0.0004)
        # Change runtime settings without touching session files: cache key must change.
        hub.settings = hub.settings.model_copy(
            update={
                "pricing": (ModelPrice(model=model, input_per_million=4, output_per_million=8),)
            }
        )
        second = client.get(url)
        assert second.status_code == 200, second.text
        assert second.json()["tokens_and_cost"]["by_model"][model]["cost"][
            "total_cost"
        ] == pytest.approx(0.0008)
        preview = client.post("/api/audit/export/preview", json={}).json()
        for include_cost in (False, True):
            dry = client.post(
                "/api/audit/export/dry-run",
                json={
                    "previewId": preview["previewId"],
                    "session_ids": [session.id],
                    "include_cost": include_cost,
                },
            )
            assert dry.status_code == 200, dry.text
            download = client.post(
                "/api/audit/export/bundle", json={"planId": dry.json()["planId"]}
            )
            assert download.status_code == 200, download.text
            with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
                joined = b"".join(archive.read(name) for name in archive.namelist())
                assert model.encode() not in joined and b"input_per_million" not in joined
                summary = json.loads(archive.read("summary/audit-multi.json"))
                rsi = json.loads(archive.read("summary/rsi.json"))["cost_leaderboard"][0]
                if include_cost:
                    assert summary["cost"]["known_cost_usd_partial"] == pytest.approx(0.0016)
                    assert rsi["known_cost_usd"] == pytest.approx(0.0016)
                else:
                    assert "cost" not in summary and "known_cost_usd" not in rsi

    output = tmp_path / "cli.zip"
    result = CliRunner().invoke(
        main, ["audit", "bundle", "--session", session.id, "--include-cost", "--out", str(output)]
    )
    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(output) as archive:
        summary = json.loads(archive.read("summary/audit-multi.json"))
        assert summary["cost"]["known_cost_usd_partial"] == pytest.approx(0.0008)

def test_cost_leaderboard_preserves_unknown_incomplete_usage() -> None:
    """总量或不完整缓存字段不能推导折扣费；完整显式零命中仍可定价。"""
    from xsgent.app.audit.root_cause import build_cost_leaderboard

    priced = ModelPrice(
        model="synthetic", input_per_million=2, output_per_million=4,
        cached_input_per_million=0.25,
    )
    requests = [
        {"total_tokens": 150},
        {"prompt_tokens": 100, "completion_tokens": 50},
        {"prompt_tokens": 100, "completion_tokens": 50, "cached_tokens": 0,
         "cache_observed_prompt_tokens": 0},
        {"prompt_tokens": 100, "completion_tokens": 50, "cached_tokens": 0,
         "cache_observed_prompt_tokens": 100},
        {"prompt_tokens": 100, "completion_tokens": 50, "cached_tokens": 40},
        {"prompt_tokens": 100, "completion_tokens": 50, "cached_tokens": 101},
    ]
    board = build_cost_leaderboard(
        [],
        logical_requests=[
            {
                "request_id": f"r{i}", "session_id": "s", "task_id": "task",
                "model": "synthetic", "usage": usage, "primary_cause": "unattributed",
            }
            for i, usage in enumerate(requests)
        ],
        prices={"synthetic": priced},
    )
    item = board["items"][0]
    assert item["priced_requests"] == 2
    assert item["unpriced_requests"] == 4
    assert item["known_cost_usd"] == pytest.approx(0.0004 + 0.00033)
