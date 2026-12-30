"""D1 极简离线只读诊断（context / calls）与 CLI 契约测试。"""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from xsgent.agent.session import Session, SessionStore
from xsgent.app.audit.diagnostics import inspect_calls, inspect_context
from xsgent.cli import main as cli_main
from xsgent.config import ModelPrice
from xsgent.llm import TokenUsage


def _seed_diagnostic_session(store: SessionStore, workspace: Path) -> Session:
    session = store.create(workspace)
    session.set_model("claude-sonnet-4-5")
    session.record_usage(
        TokenUsage(
            prompt_tokens=2000,
            completion_tokens=150,
            total_tokens=2150,
            cached_tokens=600,
            cache_reported=True,
            cache_write_tokens=400,
        ),
        model="claude-sonnet-4-5",
        purpose="main",
        duration_ms=900,
        ttft_ms=140,
    )
    session.record_telemetry(
        "llm/call",
        {
            "step": 1,
            "turn_id": "t1",
            "purpose": "main",
            "model": "claude-sonnet-4-5",
            "protocol": "anthropic",
            "status": "ok",
            "duration_ms": 900,
            "ttft_ms": 140,
            "finish_reason": "tool_calls",
            "context_calibration_ratio": 1.05,
            "context_trimmed": {
                "rolling_tool_call_ids": ["call_0"],
                "newly_folded_tool_call_ids": ["call_0"],
            },
            "prefix_changed": False,
            "prefix_break_reason": "rolling_tool_fold",
            "usage": {
                "prompt_tokens": 2000,
                "completion_tokens": 150,
                "total_tokens": 2150,
                "cached_tokens": 600,
                "cache_write_tokens": 400,
            },
        },
    )
    return session


def test_offline_diagnostics_zero_agent_or_branch_engine_activation(
    tmp_path: Path, monkeypatch: object
) -> None:
    import xsgent.agent.branch.engine as branch_engine_mod
    import xsgent.agent.loop as loop_mod

    def _forbid(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Offline diagnostics must never instantiate Agent or BranchEngine")

    assert hasattr(monkeypatch, "setattr")
    mp = monkeypatch
    mp.setattr(branch_engine_mod.BranchEngine, "__init__", _forbid)  # type: ignore[attr-defined]
    mp.setattr(loop_mod.Agent, "__init__", _forbid)  # type: ignore[attr-defined]

    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    session = _seed_diagnostic_session(store, ws)

    ctx = inspect_context(store, session.id)
    assert ctx["kind"] == "context_diagnostics"
    assert ctx["quality"] == "high"
    assert ctx["coverage"]["main_calls_ok"] == 1
    assert ctx["prefix_break_reasons"] == {"rolling_tool_fold": 1}
    assert ctx["metrics"]["cache_hit_rate"]["unknown"] is False
    assert ctx["metrics"]["cache_hit_rate"]["value"] == 0.3
    assert ctx["metrics"]["prefix_break_rate"]["value"] == 1.0
    assert ctx["metrics"]["calibration_ratio_p50"]["value"] == 1.05

    prices = {
        "claude-sonnet-4-5": ModelPrice(
            model="claude-sonnet-4-5",
            input_per_million=3.0,
            cached_input_per_million=0.3,
            cache_write_per_million=3.75,
            output_per_million=15.0,
        )
    }
    calls = inspect_calls(store, session.id, prices=prices)
    assert calls["kind"] == "calls_diagnostics"
    assert calls["quality"] == "high"
    assert calls["totals"]["cache_write_tokens"] == 400
    assert calls["metrics"]["cache_write_cost"]["unknown"] is False
    assert calls["metrics"]["known_total_cost_usd"]["unknown"] is False
    assert len(calls["calls"]) == 1
    assert calls["calls"][0]["prefix_break_reason"] == "rolling_tool_fold"


def test_cli_audit_inspect_context_and_calls_json_and_text(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir)
    ws = tmp_path / "ws"
    ws.mkdir()
    session = _seed_diagnostic_session(store, ws)

    runner = CliRunner()

    res_ctx = runner.invoke(
        cli_main,
        [
            "audit",
            "inspect",
            "context",
            "--session",
            session.id,
            "--format",
            "json",
            "--sessions-dir",
            str(sessions_dir),
        ],
    )
    assert res_ctx.exit_code == 0, res_ctx.output
    ctx_payload = json.loads(res_ctx.output)
    assert ctx_payload["session_id"] == session.id
    assert ctx_payload["prefix_break_reasons"] == {"rolling_tool_fold": 1}

    res_calls = runner.invoke(
        cli_main,
        [
            "audit",
            "inspect",
            "calls",
            "--session",
            session.id,
            "--format",
            "json",
            "--sessions-dir",
            str(sessions_dir),
        ],
    )
    assert res_calls.exit_code == 0, res_calls.output
    calls_payload = json.loads(res_calls.output)
    assert calls_payload["session_id"] == session.id
    assert calls_payload["totals"]["cache_write_tokens"] == 400

    res_text = runner.invoke(
        cli_main,
        [
            "audit",
            "inspect",
            "context",
            "--session",
            session.id,
            "--sessions-dir",
            str(sessions_dir),
        ],
    )
    assert res_text.exit_code == 0, res_text.output
    assert "Context Diagnostics" in res_text.output


def test_partial_cache_coverage_is_not_global_hit_rate(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    for covered, cached in ((1000, 800), (0, 0)):
        session.record_telemetry(
            "llm/call",
            {
                "purpose": "main",
                "status": "ok",
                "model": "test",
                "usage": {
                    "prompt_tokens": 1000,
                    "cached_tokens": cached,
                    "cache_observed_prompt_tokens": covered,
                },
            },
        )
    doc = inspect_context(store, session.id)
    metric = doc["metrics"]["cache_hit_rate"]
    assert metric["value"] == 0.8
    assert metric["coverage"] == 0.5
    assert metric["full_rate_unknown"] is True
    assert doc["context"]["last_prompt_tokens"] == 1000
    assert doc["context"]["cumulative_prompt_tokens"] == 2000
